"""
Monitor de depósitos: verifica várias contas de e-mail por IMAP e avisa no Telegram
quando chega um aviso de dinheiro ENTRANDO (depósito, Zelle, ACH, wire, Pix...).
Também responde a comandos simples enviados ao bot no Telegram.

Configuração (variáveis de ambiente / GitHub Secrets):
  ACCOUNTS           JSON: [{"email": "...", "password": "...", "host": "imap.titan.email"}, ...]
                     "host" é opcional: gmail.com -> imap.gmail.com; o resto -> imap.titan.email
  TELEGRAM_TOKEN     token do bot (do @BotFather)
  TELEGRAM_CHAT_ID   seu chat id (o bot só responde a este chat)
  STATE_FILE         arquivo onde guarda o que já foi avisado (padrão: state/seen.json)
  LOOKBACK_DAYS      quantos dias olhar para trás nos avisos automáticos (padrão: 2)

Comandos no Telegram: ajuda, hoje, ontem, semana, mes, buscar <palavra>

Não altera nada nas caixas de e-mail: só lê (BODY.PEEK, abre em modo somente leitura).
"""
import email
import hashlib
import html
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
MAX_MSGS_PER_ACCOUNT = 800       # quantos e-mails recentes olhar por conta em cada busca
COMMAND_MAX_AGE_MIN = 30         # ignora comandos mais antigos que isso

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

AMOUNT_RE = re.compile(r"(?:US\$|R\$|\$)\s?(?:\d{1,3}(?:[.,]\d{3})+|\d+)(?:[.,]\d{2})?")

# Tipo da transferência (o primeiro que aparecer no assunto/texto)
TYPES = [
    (r"\bzelle\b", "Zelle"), (r"\bwire\b|\bswift\b", "Wire"), (r"\bach\b|direct deposit", "ACH"),
    (r"\bpix\b", "Pix"), (r"\bted\b", "TED"), (r"\bdoc\b", "DOC"),
    (r"mobile deposit|\bcheck\b|\bcheque\b", "Cheque"), (r"\bboleto\b", "Boleto"),
    (r"paypal", "PayPal"), (r"\bwise\b", "Wise"),
]
# Como achar quem enviou o dinheiro (assunto primeiro, depois o texto)
SENDER_PATTERNS = [
    r"(?:notification\s*-\s*)?(.+?)\s+(?:has\s+)?sent you\s+(?:US\$|\$|money|a payment)",
    r"received\s+(?:US)?\$\s?[\d,.]+\s+from\s+(.+?)(?:\s+via\b|\s+in\s?to\b|\s+on\b|[.;]|$)",
    r"(?:payment|deposit|transfer|wire|money)\s+from\s+(.+?)(?:\s+via\b|\s+in\s?to\b|\s+on\b|\s+for\b|[.;]|$)",
    r"(?:originator|sender|remitter|ordering customer|from)\s*(?:name)?\s*:\s*(.+?)(?:\s{2,}|\s+[A-Z][a-z]+\s*:|$)",
    r"\b(?:sender|originator|from)\s*:?\s+((?-i:[A-Z][A-Za-z0-9&.,'/ -]{2,60}?))(?=\s+(?:Amount|Memo|Date|Sent|Deposited|Account|Reference|Transaction|Status|Valor)\b|\s+\$|\s{2,}|$)",
    r"(?:recebeu|recebido)[^.]{0,40}?\bde\s+(.+?)(?:\s+via\b|\s+no\b|\s+em\b|[.;]|$)",
]

HELP = (
    "🤖 Comandos (respondo em até ~5 min):\n"
    "• hoje — depósitos de hoje\n"
    "• ontem — depósitos de ontem\n"
    "• semana — últimos 7 dias\n"
    "• mes — últimos 30 dias\n"
    "• buscar <palavra> — e-mails dos últimos 30 dias com essa palavra no remetente ou assunto\n"
    "   ex.: buscar Mercury  |  buscar EASY PDR"
)


# ---------------------------------------------------------------- utilidades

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
    html_txt = ""
    for part in parts:
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html") or part.get_filename():
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        if ctype == "text/plain" and text.strip():
            return text[:limit]
        html_txt = html_txt or text
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_txt, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>|</td>|</h\d>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    for a, b in (("&nbsp;", " "), ("&#160;", " "), ("&#39;", "'"), ("&quot;", '"'), ("&amp;", "&"), ("&reg;", "®")):
        text = text.replace(a, b)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text[:limit]


def is_deposit(sender, subject, body):
    head = f"{subject} {sender}"
    if any_match(OUTGOING, subject):
        return False
    if not any_match(BANKISH, sender):
        return False
    if any_match(INCOMING, head):
        return True
    # Só olha o corpo se o assunto for neutro (ex.: "Notification")
    b = re.sub(r"\s+", " ", body)[:600]
    return any_match(INCOMING, b) and not any_match(OUTGOING, b)


def parse_date(value):
    try:
        return parsedate_to_datetime(value).astimezone(BRT)
    except Exception:
        return None


def amount_value(txt):
    """'$5,000.00' -> ('US$', 5000.0); 'R$ 1.234,56' -> ('R$', 1234.56)"""
    if not txt or txt.startswith("acima"):
        return None, None
    cur = "R$" if txt.startswith("R$") else "US$"
    num = re.sub(r"[^\d.,]", "", txt)
    if cur == "R$":
        num = num.replace(".", "").replace(",", ".")
    else:
        num = num.replace(",", "")
    try:
        return cur, float(num)
    except ValueError:
        return None, None


def fmt_money(cur, value):
    if cur == "R$":
        s = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"R$ {s}"
    return f"${value:,.2f}"


def detect_type(subject, body):
    text = f"{subject} {re.sub(chr(92)+'s+', ' ', body)[:800]}"  # só o começo: rodapés falam de outros serviços
    # 1º: frase explícita, ex.: "via ACH", "via domestic wire"
    m = re.search(r"\bvia\s+(?:domestic\s+|international\s+|incoming\s+)?(zelle|wire|ach|pix|ted)\b", text, re.I)
    if m:
        return {"zelle": "Zelle", "wire": "Wire", "ach": "ACH", "pix": "Pix", "ted": "TED"}[m.group(1).lower()]
    for pat, name in TYPES:
        if re.search(pat, text, re.I):
            return name
    return "Depósito"


def detect_sender(subject, body):
    # 1º o assunto, depois cada linha do e-mail (nomes ficam em linhas curtas), por fim o texto corrido
    lines = [l.strip() for l in (body or "").splitlines() if l.strip()][:80]
    for source in [subject] + lines + [re.sub(r"\s+", " ", body or "")[:1500]]:
        for pat in SENDER_PATTERNS:
            m = re.search(pat, source, re.I)
            if not m:
                continue
            name = re.sub(r"\s+", " ", m.group(1))
            name = re.sub(r"\S*_\S*|®|™", " ", name)
            name = re.sub(r"\b(?:zelle|payment|pagamento|from|de)\b", " ", name, flags=re.I)
            name = re.sub(r"\s+", " ", name).strip(" -:,.")
            name = re.sub(r"^(?:you|voc[eê])\b.*", "", name, flags=re.I)
            if 2 <= len(name) <= 70 and not re.search(r"https?://|@", name):
                return name
    return ""


def short_account(address):
    return address[:-len("@gmail.com")] if address.lower().endswith("@gmail.com") else address


def clean_bank(name):
    name = re.sub(r"\s*(alerts?|notifications?|no-?reply|online banking)\s*$", "", name, flags=re.I)
    return name.strip() or "Banco"


def fmt_deposit(d, with_date=True):
    """Formato: data/hora | tipo | valor  /  remetente  /  banco · conta"""
    e = html.escape
    head = " | ".join(x for x in [d["when"] if with_date else "", d["type"], f"<b>{e(d['amount_fmt'])}</b>"] if x)
    lines = [head, f"👤 {e(d['sender'] or '—')}", f"🏦 {e(d['bank'])} · {e(short_account(d['account']))}"]
    return "\n".join(lines)


def load_accounts():
    raw = os.environ["ACCOUNTS"]
    raw = re.sub(r",\s*\]\s*$", "]", raw.strip())  # tolera vírgula sobrando no fim da lista
    return json.loads(raw)


# ---------------------------------------------------------------- estado

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f), True
    except (FileNotFoundError, json.JSONDecodeError):
        return {}, False


def save_state(state):
    cutoff = time.time() - KEEP_DAYS * 86400
    # chaves que começam com "_" são configurações (ex.: posição no Telegram) e não expiram
    state = {k: v for k, v in state.items() if k.startswith("_") or v >= cutoff}
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def key_for(account, msg):
    raw = msg.get("Message-ID") or f"{msg.get('Date')}|{msg.get('Subject')}|{msg.get('From')}"
    return hashlib.sha256(f"{account}|{raw}".encode()).hexdigest()[:24]


# ---------------------------------------------------------------- IMAP

def connect(acc):
    address = acc["email"]
    host = acc.get("host") or HOST_BY_DOMAIN.get(address.split("@")[-1].lower(), DEFAULT_HOST)
    conn = imaplib.IMAP4_SSL(host, 993, timeout=60)
    password = acc["password"]
    if host == "imap.gmail.com":
        password = password.replace(" ", "")  # senha de app vem como "abcd efgh ijkl mnop"
    conn.login(address, password)
    conn.select("INBOX", readonly=True)
    return conn


def headers_since(conn, since):
    """Lista (id, From, Subject, Date, Message-ID) dos e-mails desde a data, mais novos primeiro."""
    typ, data = conn.search(None, "SINCE", since.strftime("%d-%b-%Y"))
    ids = (data[0] or b"").split() if typ == "OK" else []
    ids = ids[-MAX_MSGS_PER_ACCOUNT:]
    out = []
    for i in range(0, len(ids), 100):  # busca os cabeçalhos em lotes
        chunk = b",".join(ids[i:i + 100]).decode()
        typ, resp = conn.fetch(chunk, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
        if typ != "OK":
            continue
        for item in resp:
            if not isinstance(item, tuple):
                continue
            mid = item[0].split()[0]
            h = email.message_from_bytes(item[1])
            out.append((mid, h))
    out.reverse()
    return out


def find_deposits(conn, address, since):
    found = []
    for mid, h in headers_since(conn, since):
        sender, subject = dec(h.get("From")), dec(h.get("Subject"))
        if any_match(OUTGOING, subject) or not any_match(BANKISH, sender):
            continue
        when = parse_date(h.get("Date"))
        if when and when < since.astimezone(BRT):
            continue
        typ, full = conn.fetch(mid, "(BODY.PEEK[])")
        if typ != "OK" or not full or not isinstance(full[0], tuple):
            continue
        msg = email.message_from_bytes(full[0][1])
        body = body_text(msg)
        if not is_deposit(sender, subject, body):
            continue
        amount = AMOUNT_RE.search(subject) or AMOUNT_RE.search(body)
        amount_txt = amount.group(0) if amount else ""
        if amount_txt and re.search(r"(larger|greater|more|over|acima|maior)\s+(than|de|que)?\s*"
                                    + re.escape(amount_txt), f"{subject} {body}", re.I):
            amount_txt = "acima de " + amount_txt  # ex.: "large deposit" sem valor exato
        name, addr = parseaddr(sender)
        cur, val = amount_value(amount_txt)
        found.append({
            "key": key_for(address, h),
            "account": address,
            "bank": clean_bank(name or addr.split("@")[-1]),
            "subject": subject,
            "amount": amount_txt,
            "amount_fmt": fmt_money(cur, val) if cur else (amount_txt or "valor ?"),
            "type": detect_type(subject, body),
            "sender": detect_sender(subject, body),
            "dt": when,
            "when": when.strftime("%d/%m %H:%M") if when else "",
        })
    return found


def search_term(conn, address, term, since):
    term_l = term.lower()
    hits = []
    for _mid, h in headers_since(conn, since):
        sender, subject = dec(h.get("From")), dec(h.get("Subject"))
        if term_l in sender.lower() or term_l in subject.lower():
            when = parse_date(h.get("Date"))
            name, addr = parseaddr(sender)
            hits.append({"account": address, "from": name or addr, "subject": subject, "dt": when})
    return hits


def run_on_accounts(accounts, fn):
    """Roda fn(conn, address) em cada conta; devolve (resultados, erros)."""
    results, errors = [], []
    for acc in accounts:
        conn = None
        try:
            conn = connect(acc)
            results.extend(fn(conn, acc["email"]))
        except Exception as exc:  # uma conta com erro não derruba as outras
            errors.append(f"{acc.get('email')}: {exc}")
            print(f"ERRO {acc.get('email')}: {exc}", file=sys.stderr)
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass
    return results, errors


# ---------------------------------------------------------------- Telegram

def tg_api(method, params):
    token = os.getenv("TELEGRAM_TOKEN")
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data, timeout=30) as r:
        return json.loads(r.read().decode())


def telegram(text, html_mode=False):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(text)
        return
    # divide em blocos (limite do Telegram ~4096), cortando entre parágrafos
    chunks, cur = [], ""
    for part in text.split("\n\n"):
        if cur and len(cur) + len(part) + 2 > 3800:
            chunks.append(cur)
            cur = part
        else:
            cur = f"{cur}\n\n{part}" if cur else part
    chunks.append(cur)
    for c in chunks:
        params = {"chat_id": chat, "text": c, "disable_web_page_preview": "true"}
        if html_mode:
            params["parse_mode"] = "HTML"
        tg_api("sendMessage", params)


def pending_commands(state):
    """Lê mensagens novas enviadas ao bot (só do seu chat) e devolve os textos."""
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return []
    params = {"timeout": 0, "allowed_updates": '["message"]'}
    if "_tg_offset" in state:
        params["offset"] = state["_tg_offset"]
    try:
        updates = tg_api("getUpdates", params).get("result", [])
    except Exception as exc:
        print(f"ERRO Telegram getUpdates: {exc}", file=sys.stderr)
        return []
    cmds = []
    now = time.time()
    for up in updates:
        state["_tg_offset"] = up["update_id"] + 1
        msg = up.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(chat):
            continue  # ignora qualquer outra pessoa
        if now - msg.get("date", 0) > COMMAND_MAX_AGE_MIN * 60:
            continue
        text = (msg.get("text") or "").strip()
        if text:
            cmds.append(text)
    if updates:
        # confirma no próprio Telegram que já lemos, para nunca responder a mesma mensagem 2x
        try:
            tg_api("getUpdates", {"offset": state["_tg_offset"], "timeout": 0})
        except Exception:
            pass
    return cmds


# ---------------------------------------------------------------- comandos

def deposits_report(accounts, title, start, end=None):
    deps, errors = run_on_accounts(accounts, lambda c, a: find_deposits(c, a, start))
    if end:
        deps = [d for d in deps if not d["dt"] or d["dt"] < end]
    deps.sort(key=lambda d: d["dt"] or datetime.min.replace(tzinfo=BRT))
    e = html.escape
    if not deps:
        text = f"📊 <b>{e(title)}</b>: nenhum depósito encontrado."
    else:
        totals = {}
        blocks = [f"📊 <b>{e(title)}</b> — {len(deps)} depósito(s)"]
        for d in deps:
            blocks.append(fmt_deposit(d))
            cur, val = amount_value(d["amount"])
            if cur:
                totals[cur] = totals.get(cur, 0) + val
        if totals:
            blocks.append("💰 <b>Total: " + "  |  ".join(fmt_money(c, v) for c, v in totals.items()) + "</b>")
        text = "\n\n".join(blocks)
    if errors:
        text += "\n\n⚠️ Não consegui ler: " + e(", ".join(x.split(":")[0] for x in errors))
    return text


def search_report(accounts, term):
    since = datetime.now(BRT) - timedelta(days=30)
    hits, errors = run_on_accounts(accounts, lambda c, a: search_term(c, a, term, since))
    hits.sort(key=lambda h: h["dt"] or datetime.min.replace(tzinfo=BRT), reverse=True)
    e = html.escape
    if not hits:
        text = f"🔎 Nada com \"{e(term)}\" nos últimos 30 dias."
    else:
        extra = " — mostrando os 15 mais recentes" if len(hits) > 15 else ""
        blocks = [f"🔎 <b>{e(term)}</b> — {len(hits)} e-mail(s) em 30 dias{extra}"]
        for h in hits[:15]:
            when = h["dt"].strftime("%d/%m %H:%M") if h["dt"] else ""
            blocks.append(f"{when} | {e(h['from'])}\n{e(h['subject'])}\n📧 {e(short_account(h['account']))}")
        text = "\n\n".join(blocks)
    if errors:
        text += "\n\n⚠️ Não consegui ler: " + e(", ".join(x.split(":")[0] for x in errors))
    return text


def handle_command(text, accounts):
    t = text.strip().lstrip("/")
    low = t.lower()
    word = low.split()[0] if low.split() else ""
    today = datetime.now(BRT).replace(hour=0, minute=0, second=0, microsecond=0)
    if word in ("hoje", "today"):
        return deposits_report(accounts, "Hoje", today)
    if word in ("ontem", "yesterday"):
        return deposits_report(accounts, "Ontem", today - timedelta(days=1), today)
    if word in ("semana", "week"):
        return deposits_report(accounts, "Últimos 7 dias", today - timedelta(days=6))
    if word in ("mes", "mês", "month"):
        return deposits_report(accounts, "Últimos 30 dias", today - timedelta(days=29))
    if word in ("buscar", "busca", "procurar", "search"):
        term = t.split(None, 1)[1].strip() if len(t.split(None, 1)) > 1 else ""
        if len(term) < 2:
            return "Escreva o que buscar, ex.: buscar Mercury"
        return search_report(accounts, term)
    return html.escape(HELP)


# ---------------------------------------------------------------- principal

def main():
    accounts = load_accounts()
    state, had_state = load_state()
    since = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)

    # 1) Responde comandos enviados ao bot
    for cmd in pending_commands(state):
        try:
            telegram(handle_command(cmd, accounts), html_mode=True)
        except Exception as exc:
            print(f"ERRO comando {cmd!r}: {exc}", file=sys.stderr)
            telegram(f"⚠️ Não consegui responder \"{cmd}\". Tente de novo em alguns minutos.")

    # 2) Avisos automáticos de depósitos novos
    found, errors = run_on_accounts(accounts, lambda c, a: find_deposits(c, a, since))
    new = []
    for item in found:
        if item["key"] not in state:
            state[item["key"]] = time.time()
            new.append(item)

    if not had_state:
        # Primeira execução: só memoriza o que já existe, sem avisar coisa antiga.
        save_state(state)
        telegram(f"✅ Monitor de depósitos ligado em {len(accounts)} contas. "
                 f"A partir de agora aviso cada depósito novo."
                 + (f"\n⚠️ Contas com erro:\n" + "\n".join(errors) if errors else ""))
        return

    new.sort(key=lambda d: d["dt"] or datetime.min.replace(tzinfo=BRT))
    for item in new:
        telegram("💰 <b>Novo depósito</b>\n" + fmt_deposit(item), html_mode=True)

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
