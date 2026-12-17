"""
Monitor de depósitos: verifica várias contas de e-mail por IMAP e avisa no Telegram
quando chega um aviso de dinheiro ENTRANDO (depósito, Zelle, ACH, wire, Pix...).

Configuração (variáveis de ambiente / GitHub Secrets):
  ACCOUNTS           JSON: [{"email": "...", "password": "...", "host": "imap.titan.email"}, ...]
                     "host" é opcional: gmail.com -> imap.gmail.com; o resto -> imap.titan.email
  TELEGRAM_TOKEN     token do bot (do @BotFather)
  TELEGRAM_CHAT_ID   seu chat id
  STATE_FILE         arquivo onde guarda o que já foi avisado (padrão: state/seen.json)
  LOOKBACK_DAYS      quantos dias olhar para trás (padrão: 2)

Não altera nada nas caixas de e-mail: só lê (BODY.PEEK, abre em modo somente leitura).
"""
import email
import hashlib
import imaplib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

STATE_FILE = os.getenv("STATE_FILE", "state/seen.json")
LOOKBACK_DAYS = int(os.getenv("LOOKBACK_DAYS", "2"))
KEEP_DAYS = 10
BRT = timezone(timedelta(hours=-3))

HOST_BY_DOMAIN = {
    "gmail.com": "imap.gmail.com",
    "googlemail.com": "imap.gmail.com",
    "hotmail.com": "outlook.office365.com",
    "outlook.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
}
DEFAULT_HOST = "imap.titan.email"

# Sinais de dinheiro ENTRANDO (assunto + remetente + começo do texto)
INCOMING = [
    r"sent you \$", r"\breceived \$", r"\bhas sent you\b", r"you(?:'ve| have)? received",
    r"\bdeposit(?:ed)?\b", r"incoming (?:wire|transfer|ach|payment)", r"wire (?:transfer )?received",
    r"credit(?:ed)? to your account", r"funds (?:are )?available", r"payment received",
    r"pix recebido", r"voc[eê] recebeu", r"dep[oó]sito", r"transfer[eê]ncia recebida",
    r"cr[eé]dito (?:em|na) conta", r"ted recebida", r"recebimento",
]
# Sinais de que NÃO é entrada (pagamentos enviados, cobranças, marketing etc.)
OUTGOING = [
    r"\byou sent\b", r"\bwas sent\b", r"payment sent", r"\bwithdrawal\b", r"\bdebit(?:ed)?\b",
    r"voc[eê] enviou", r"pagamento (?:realizado|efetuado|enviado)", r"\bstatement\b", r"extrato",
    r"\bfatura\b", r"\binvoice\b", r"return(?:ed)? (?:wire|transfer)", r"transfer[eê]ncia retornada",
    r"deposit insurance", r"mobile deposit is available", r"\bpromo", r"\boffer\b",
]
# Remetentes que precisam parecer banco/fintech (evita newsletters genéricas)
BANKISH = [
    r"bank", r"banco", r"mercury", r"zelle", r"chase", r"wells", r"citi", r"bbamericas", r"cnb",
    r"paypal", r"wise", r"payoneer", r"stripe", r"relay", r"novo", r"brex", r"nubank", r"itau",
    r"ita[uú]", r"bradesco", r"santander", r"caixa", r"inter", r"c6", r"sicoob", r"sicredi",
    r"btg", r"xp", r"mercadopago", r"pagbank", r"pagseguro", r"stone", r"alerts?@", r"notif",
]

AMOUNT_RE = re.compile(r"(?:US\$|R\$|\$)\s?\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{2})?")


def dec(value):
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:
        return str(value).strip()


def any_match(patterns, text):
    return any(re.search(p, text, re.I) for p in patterns)


def body_text(msg, limit=4000):
    parts = msg.walk() if msg.is_multipart() else [msg]
    html = ""
    for part in parts:
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        if ctype == "text/plain" and text.strip():
            return re.sub(r"\s+", " ", text)[:limit]
        html = html or text
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = re.sub(r"&#39;", "'", text)
    return re.sub(r"\s+", " ", text)[:limit]


def is_deposit(sender, subject, body):
    head = f"{subject} {sender}"
    if any_match(OUTGOING, subject):
        return False
    if not any_match(BANKISH, sender):
        return False
    if any_match(INCOMING, head):
        return True
    # Só olha o corpo se o assunto for neutro (ex.: "Notification")
    return any_match(INCOMING, body[:600]) and not any_match(OUTGOING, body[:600])


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f), True
    except (FileNotFoundError, json.JSONDecodeError):
        return {}, False


def save_state(state):
    cutoff = time.time() - KEEP_DAYS * 86400
    state = {k: v for k, v in state.items() if v >= cutoff}
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def key_for(account, msg):
    raw = msg.get("Message-ID") or f"{msg.get('Date')}|{msg.get('Subject')}|{msg.get('From')}"
    return hashlib.sha256(f"{account}|{raw}".encode()).hexdigest()[:24]


def check_account(acc, since):
    address = acc["email"]
    host = acc.get("host") or HOST_BY_DOMAIN.get(address.split("@")[-1].lower(), DEFAULT_HOST)
    found = []
    conn = imaplib.IMAP4_SSL(host, 993, timeout=60)
    try:
        password = acc["password"]
        if host == "imap.gmail.com":
            password = password.replace(" ", "")  # senha de app vem como "abcd efgh ijkl mnop"
        conn.login(address, password)
        conn.select("INBOX", readonly=True)
        typ, data = conn.search(None, "SINCE", since.strftime("%d-%b-%Y"))
        ids = (data[0] or b"").split() if typ == "OK" else []
        for mid in ids[-200:]:
            typ, hdr = conn.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
            if typ != "OK" or not hdr or not isinstance(hdr[0], tuple):
                continue
            h = email.message_from_bytes(hdr[0][1])
            sender, subject = dec(h.get("From")), dec(h.get("Subject"))
            if any_match(OUTGOING, subject) or not any_match(BANKISH, sender):
                continue
            typ, full = conn.fetch(mid, "(BODY.PEEK[])")
            if typ != "OK" or not full or not isinstance(full[0], tuple):
                continue
            msg = email.message_from_bytes(full[0][1])
            body = body_text(msg)
            if not is_deposit(sender, subject, body):
                continue
            try:
                when = parsedate_to_datetime(h.get("Date")).astimezone(BRT)
            except Exception:
                when = None
            amount = AMOUNT_RE.search(subject) or AMOUNT_RE.search(body)
            amount_txt = amount.group(0) if amount else ""
            if amount_txt and re.search(r"(larger|greater|more|over|acima|maior)\s+(than|de|que)?\s*"
                                        + re.escape(amount_txt), f"{subject} {body}", re.I):
                amount_txt = "acima de " + amount_txt  # ex.: "large deposit" sem valor exato
            name, addr = parseaddr(sender)
            found.append({
                "key": key_for(address, h),
                "account": address,
                "bank": name or addr,
                "subject": subject,
                "amount": amount_txt,
                "when": when.strftime("%d/%m %H:%M") if when else "",
            })
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return found


def telegram(text):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(text)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30).read()


def main():
    accounts = json.loads(os.environ["ACCOUNTS"])
    state, had_state = load_state()
    since = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)
    new, errors = [], []

    for acc in accounts:
        try:
            for item in check_account(acc, since):
                if item["key"] not in state:
                    state[item["key"]] = time.time()
                    new.append(item)
        except Exception as exc:  # uma conta com erro não derruba as outras
            errors.append(f"{acc.get('email')}: {exc}")
            print(f"ERRO {acc.get('email')}: {exc}", file=sys.stderr)

    if not had_state:
        # Primeira execução: só memoriza o que já existe, sem avisar coisa antiga.
        save_state(state)
        telegram(f"✅ Monitor de depósitos ligado em {len(accounts)} contas. "
                 f"A partir de agora aviso cada depósito novo."
                 + (f"\n⚠️ Contas com erro:\n" + "\n".join(errors) if errors else ""))
        return

    for item in new:
        lines = [f"💰 {item['amount'] or 'Depósito'} — {item['bank']}",
                 item["subject"],
                 f"📧 {item['account']}" + (f"  🕒 {item['when']}" if item["when"] else "")]
        telegram("\n".join(lines))

    if errors and os.getenv("NOTIFY_ERRORS", "1") == "1":
        # Avisa erro de login no máximo 1x por dia por conta
        today = datetime.now(BRT).strftime("%Y%m%d")
        fresh = [e for e in errors if f"err|{today}|{e.split(':')[0]}" not in state]
        for e in fresh:
            state[f"err|{today}|{e.split(':')[0]}"] = time.time()
        if fresh:
            telegram("⚠️ Não consegui entrar nestas contas:\n" + "\n".join(fresh))

    save_state(state)
    print(f"{len(accounts)} contas verificadas, {len(new)} depósitos novos, {len(errors)} erros.")


if __name__ == "__main__":
    main()
