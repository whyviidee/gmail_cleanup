"""
Gmail Cleanup Script — CHIMOCO Edition v3
O canivete suíço do Gmail. Organiza, prioriza, responde, limpa.
Skip inteligente + Sender Rules + Subject Patterns + Learning Mode.
"""

import os
import sys
import base64
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

# Fix encoding no Windows (emojis no terminal)
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from openai import OpenAI

# ─── CONFIG ──────────────────────────────────────────────────────────
SCOPES = ["https://mail.google.com/"]
CREDENTIALS_FILE = Path(__file__).parent / "credentials.json"
TOKEN_FILE = Path(__file__).parent / "token.json"

DRY_RUN = False

# Workers paralelos — Gmail API é I/O bound, threads dão 5-8x speedup
PARALLEL_FETCH = 12  # Fetch simultâneo de emails (Gmail API)
PARALLEL_AI    = 8   # Chamadas OpenAI em paralelo

# ─── SENDER RULES & SUBJECT PATTERNS — Regras determinísticas ─────────
import json as _json

SENDER_RULES_FILE = Path(__file__).parent / "sender_rules.json"
SUBJECT_PATTERNS_FILE = Path(__file__).parent / "subject_patterns.json"

_sender_rules = None  # lazy loaded
_subject_patterns = None  # lazy loaded


def load_sender_rules():
    """Carrega sender_rules.json — regras determinísticas por domínio/email."""
    global _sender_rules
    if _sender_rules is not None:
        return _sender_rules
    if SENDER_RULES_FILE.exists():
        try:
            raw = _json.loads(SENDER_RULES_FILE.read_text(encoding="utf-8"))
            _sender_rules = {
                "domains": {k: v for k, v in raw.get("domains", {}).items()
                           if isinstance(v, dict)},
                "emails": {k.lower(): v for k, v in raw.get("emails", {}).items()
                          if isinstance(v, dict)},
            }
        except Exception as e:
            print(f"  ⚠️  Erro ao carregar sender_rules.json: {e}")
            _sender_rules = {"domains": {}, "emails": {}}
    else:
        _sender_rules = {"domains": {}, "emails": {}}
    return _sender_rules


def load_subject_patterns():
    """Carrega subject_patterns.json — regras por padrão de subject."""
    global _subject_patterns
    if _subject_patterns is not None:
        return _subject_patterns
    if SUBJECT_PATTERNS_FILE.exists():
        try:
            raw = _json.loads(SUBJECT_PATTERNS_FILE.read_text(encoding="utf-8"))
            _subject_patterns = []
            for p in raw.get("patterns", []):
                try:
                    _subject_patterns.append({
                        **p,
                        "_compiled": re.compile(p["pattern"], re.IGNORECASE),
                    })
                except re.error as re_err:
                    print(f"  ⚠️  Regex inválido em pattern '{p.get('id')}': {re_err}")
        except Exception as e:
            print(f"  ⚠️  Erro ao carregar subject_patterns.json: {e}")
            _subject_patterns = []
    else:
        _subject_patterns = []
    return _subject_patterns


def match_sender_rule(sender):
    """Procura regra determinística para um remetente. Email > Domain."""
    rules = load_sender_rules()
    email = extract_sender_email(sender)
    domain = email.split("@")[1] if "@" in email else ""

    # 1. Match exacto por email completo
    if email in rules["emails"]:
        return rules["emails"][email]

    # 2. Match por domínio (exacto)
    if domain in rules["domains"]:
        return rules["domains"][domain]

    # 3. Match por subdomínio (ex: mail.anthropic.com → anthropic.com)
    parts = domain.split(".")
    for i in range(1, len(parts)):
        parent = ".".join(parts[i:])
        if parent in rules["domains"]:
            return rules["domains"][parent]

    return None


def match_subject_patterns(subject, email_age_hours=0):
    """Procura subject patterns que fazem match. Retorna lista de matches."""
    patterns = load_subject_patterns()
    matches = []
    for p in patterns:
        if p["_compiled"].search(subject):
            match_info = {k: v for k, v in p.items() if not k.startswith("_")}
            # Check auto-archive temporal
            auto_hours = p.get("auto_archive_after_hours", 0)
            if auto_hours > 0 and email_age_hours > auto_hours:
                match_info["_should_auto_archive"] = True
            matches.append(match_info)
    return matches


def deterministic_classify(sender, subject, email_age_hours=0):
    """Tenta classificar sem IA. Retorna (category, priority, action) ou None."""
    result = {"category": None, "priority": None, "action": None, "source": None}

    # 1. Sender rules (mais específico)
    sender_rule = match_sender_rule(sender)
    if sender_rule:
        result["category"] = sender_rule.get("category")
        result["priority"] = sender_rule.get("priority")
        result["action"] = sender_rule.get("action")
        result["source"] = "sender_rule"

    # 2. Subject patterns (podem override/enriquecer)
    subject_matches = match_subject_patterns(subject, email_age_hours)
    for sm in subject_matches:
        # Subject pattern category só faz override se sender_rule não definiu
        if sm.get("category") and not result["category"]:
            result["category"] = sm["category"]
        # Subject pattern priority faz override sempre (mais específico)
        if sm.get("priority"):
            result["priority"] = sm["priority"]
        # Action: archive/spam do pattern
        if sm.get("action"):
            result["action"] = sm["action"]
        # Auto-archive temporal
        if sm.get("_should_auto_archive"):
            result["action"] = "archive"
        if not result["source"]:
            result["source"] = f"pattern:{sm.get('id', '?')}"

    # Spam do sender_rule → bypass total
    if result["category"] == "🚫 Spam":
        return result

    # Se não temos categoria, não é determinístico → IA decide
    if not result["category"]:
        return None

    return result


def save_learned_rule(sender, category):
    """Learning mode: guarda domínio→categoria quando a IA classifica."""
    rules = load_sender_rules()
    email = extract_sender_email(sender)
    domain = email.split("@")[1] if "@" in email else ""

    if not domain:
        return

    # Só aprende se o domínio não tem regra ainda
    if email in rules["emails"] or domain in rules["domains"]:
        return

    # Não aprender Spam (precisa de confirmação humana)
    if "Spam" in (category or ""):
        return

    # Adicionar ao ficheiro
    rules["domains"][domain] = {"category": category, "note": "auto-learned"}

    try:
        raw = _json.loads(SENDER_RULES_FILE.read_text(encoding="utf-8"))
        raw["domains"][domain] = {"category": category, "note": "auto-learned"}
        SENDER_RULES_FILE.write_text(
            _json.dumps(raw, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass  # falha silenciosa no learning


# ─── ACTION LOG — Histórico de acções para Undo ──────────────────────
ACTION_LOG_FILE = Path(__file__).parent / "action_log.json"
_action_log = []      # lista de sessões [{id, ts, name, actions:[...]}]
_current_session = None
_log_lock = threading.Lock()
_thread_local = threading.local()

def load_action_log():
    global _action_log
    if ACTION_LOG_FILE.exists():
        try:
            _action_log = _json.loads(ACTION_LOG_FILE.read_text(encoding="utf-8"))
        except Exception as _fb_err:
            print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
            _action_log = []

def save_action_log():
    try:
        ACTION_LOG_FILE.write_text(
            _json.dumps(_action_log[-30:], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as _fb_err:
        print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")

def start_session(name):
    global _current_session
    _current_session = {
        "id": datetime.now().strftime("%Y%m%d_%H%M%S"),
        "ts": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "name": name,
        "actions": [],
    }

def end_session():
    global _current_session, _action_log
    if _current_session and _current_session["actions"]:
        _action_log.append(_current_session)
        save_action_log()
    _current_session = None

def log_action(action_type, msg_id, sender="", subject="", label_id=None):
    with _log_lock:
        if _current_session is not None:
            _current_session["actions"].append({
                "action": action_type,
                "msg_id": msg_id,
                "sender": sender[:60],
                "subject": subject[:60],
                "label_id": label_id,
            })

# ─── USER CONFIG — Perfil do utilizador ──────────────────────────────
USER_CONFIG_FILE = Path(__file__).parent / "user_config.json"

_user_config = None

def load_user_config():
    global _user_config
    if _user_config is not None:
        return _user_config
    if USER_CONFIG_FILE.exists():
        try:
            _user_config = _json.loads(USER_CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            _user_config = {}
    else:
        _user_config = {}
    return _user_config

def save_user_config(config):
    global _user_config
    _user_config = config
    USER_CONFIG_FILE.write_text(_json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

def get_user_identity():
    """Retorna string de identidade para usar nos prompts de IA."""
    cfg = load_user_config()
    name = cfg.get("name", "o utilizador")
    aliases = cfg.get("aliases", "")
    profession = cfg.get("profession", "")
    identity = name
    if aliases:
        identity += f" (também conhecido como {aliases})"
    if profession:
        identity += f", {profession}"
    return identity

def get_user_work_context():
    """Retorna contexto profissional para Work Tracker."""
    cfg = load_user_config()
    return {
        "name": cfg.get("name", "o utilizador"),
        "profession": cfg.get("profession", "profissional"),
        "work_types": cfg.get("work_types", "projectos, serviços, colaborações"),
    }

# ─── CATEGORIAS — Labels coloridos ───────────────────────────────────
CATEGORIES = {
    "📰 Newsletters": {
        "bg": "#16a765",
        "text": "#ffffff",
    },
    "🛒 Promos & Ofertas": {
        "bg": "#fb4c2f",
        "text": "#ffffff",
    },
    "💼 Trabalho": {
        "bg": "#285bac",
        "text": "#ffffff",
    },
    "🏦 Finanças & Bancos": {
        "bg": "#f2c960",
        "text": "#000000",
    },
    "🔔 Notificações & Alertas": {
        "bg": "#a479e2",
        "text": "#ffffff",
    },
    "👤 Pessoal": {
        "bg": "#4986e7",
        "text": "#ffffff",
    },
    "🛠️ Dev & Tech": {
        "bg": "#2da2bb",
        "text": "#ffffff",
    },
    "📋 Contas & Serviços": {
        "bg": "#b99aff",
        "text": "#000000",
    },
    "✈️ Viagens & Booking": {
        "bg": "#ff7537",
        "text": "#ffffff",
    },
}

# Labels de prioridade
PRIORITY_LABELS = ["⚡ Needs Reply", "📌 Needs Action", "ℹ️ FYI Only"]

PRIORITY_COLORS = {
    "⚡ Needs Reply": {"bg": "#fb4c2f", "text": "#ffffff"},
    "📌 Needs Action": {"bg": "#ffad47", "text": "#000000"},
    "ℹ️ FYI Only": {"bg": "#b3efd3", "text": "#000000"},
}

# Labels que indicam email já processado
ALL_OUR_LABELS = list(CATEGORIES.keys()) + PRIORITY_LABELS

# Categorias arquivadas automaticamente (saem da inbox, ficam no label)
ARCHIVE_CATEGORIES = ["📰 Newsletters", "🛒 Promos & Ofertas", "🔔 Notificações & Alertas"]

# Domínios de viagens — emails destes domínios com reserva = ✈️ Viagens (nunca apagar)
TRAVEL_DOMAINS = [
    "booking.com", "airbnb.com", "ryanair.com", "easyjet.com",
    "tap.pt", "flytap.com", "wizz.com", "vueling.com",
    "edreams.com", "skyscanner.com", "kayak.com", "expedia.com",
    "hotels.com", "hostelworld.com", "tripadvisor.com",
    "kiwi.com", "momondo.com", "lastminute.com", "trainline.com",
    "omio.com", "flixbus.com", "rentalcars.com", "europcar.com",
    "hertz.com", "avis.com", "uber.com", "bolt.eu", "freebird.com",
]

# Domínios confiáveis — NUNCA podem ser Spam (serviços legítimos conhecidos)
TRUSTED_DOMAINS = [
    # Google
    "google.com", "gmail.com", "googlemail.com", "googleapis.com",
    "google.pt", "google.co.uk",
    # Microsoft
    "microsoft.com", "outlook.com", "hotmail.com", "live.com",
    "office.com", "sharepoint.com", "teams.microsoft.com",
    # Apple
    "apple.com", "icloud.com",
    # Dev / cloud
    "github.com", "gitlab.com", "bitbucket.org",
    "vercel.com", "netlify.com", "render.com", "heroku.com",
    "aws.amazon.com", "amazonses.com", "stripe.com", "twilio.com",
    "sendgrid.net", "mailchimp.com",
    "expo.dev", "cloudflare.com", "supabase.com", "supabase.io",
    "hetzner.com", "openai.com", "openrouter.ai", "anthropic.com",
    "firecrawl.dev", "pencil.dev", "n8n.io", "beehiiv.com",
    # Finanças PT
    "millenniumbcp.pt", "cgd.pt", "novobanco.pt", "bancosantander.pt",
    "mbway.pt", "ifthenpay.com", "easypay.pt",
    "activobank.pt", "santander.pt", "oney.pt", "revolut.com",
    "viaverde.pt", "at.gov.pt", "321credito.pt", "moloni.pt",
    # Telecoms / Serviços PT
    "vodafone.pt", "nos.pt",
    # DJ / Música
    "beatport.com", "beatsource.com", "formula1.com",
    # Outros serviços comuns
    "linkedin.com", "facebook.com", "instagram.com", "twitter.com",
    "spotify.com", "netflix.com", "dropbox.com", "notion.so",
    "slack.com", "zoom.us", "loom.com",
    "paypal.com", "wise.com", "uber.com",
    "amen.pt", "dashlane.com", "brave.com", "exitlag.com",
]

# Contactos VIP (adiciona os teus aqui)
VIP_CONTACTS = [
    # "cliente@empresa.com",
    # "chefe@trabalho.com",
]


# ─── PARALLEL HELPERS ────────────────────────────────────────────────
def _thread_service():
    """Service Gmail por thread — criado uma vez por worker, reutilizado."""
    if not hasattr(_thread_local, 'svc'):
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
        _thread_local.svc = build("gmail", "v1", credentials=creds)
    return _thread_local.svc


def _fetch_message(msg_id, our_label_ids):
    """Fetch completo de 1 email — corre em paralelo nos workers."""
    svc = _thread_service()
    msg = svc.users().messages().get(userId="me", id=msg_id, format="full").execute()
    if has_our_labels(msg.get("labelIds", []), our_label_ids):
        return msg_id, None, None, None, None, 0, True  # skipped
    headers = msg.get("payload", {}).get("headers", [])
    subject = get_header(headers, "Subject") or "(sem assunto)"
    sender  = get_header(headers, "From")    or "(desconhecido)"
    body    = get_body_text(msg.get("payload", {}))
    travel  = is_travel_domain(sender)
    # Calcular idade do email em horas (para auto-archive temporal)
    ts_ms = int(msg.get("internalDate", 0))
    age_hours = (datetime.now().timestamp() - ts_ms / 1000) / 3600 if ts_ms else 0
    return msg_id, sender, subject, body, travel, age_hours, False


def _classify_email(client, msg_id, sender, subject, body, travel):
    """Classifica 1 email com IA — corre em paralelo nos workers."""
    category = ai_categorize(client, sender, subject, body, travel)
    # Learning mode: guarda a classificação da IA para próxima vez
    if category and category != "🚫 Spam":
        save_learned_rule(sender, category)
    return msg_id, sender, subject, category


def _classify_priority(client, msg_id, sender, subject, body):
    """Classifica prioridade de 1 email — corre em paralelo nos workers."""
    category = ai_classify_priority(client, sender, subject, body)
    return msg_id, sender, subject, category


def _fetch_message_meta(msg_id, filter_label_id):
    """Fetch metadata de 1 email com filtro por label — paralelo."""
    svc = _thread_service()
    msg = svc.users().messages().get(userId="me", id=msg_id, format="full").execute()
    labels = msg.get("labelIds", [])
    if filter_label_id and filter_label_id in labels:
        return None  # já tem label de prioridade
    headers = msg.get("payload", {}).get("headers", [])
    subject = get_header(headers, "Subject") or "(sem assunto)"
    sender  = get_header(headers, "From")    or "(desconhecido)"
    body    = get_body_text(msg.get("payload", {}))
    return msg_id, sender, subject, body


def _fetch_reply_candidate(msg_id, my_email):
    """Fetch completo + thread check para cmd_auto_reply — paralelo."""
    import datetime
    svc = _thread_service()
    msg = svc.users().messages().get(userId="me", id=msg_id, format="full").execute()

    headers = msg.get("payload", {}).get("headers", [])
    subject = get_header(headers, "Subject") or "(sem assunto)"
    sender  = get_header(headers, "From")    or "(desconhecido)"
    msg_id_header = get_header(headers, "Message-ID") or ""
    body    = get_body_text(msg.get("payload", {}))

    ts_ms    = int(msg.get("internalDate", 0))
    msg_date = datetime.datetime.fromtimestamp(ts_ms / 1000)
    age_days = (datetime.datetime.now() - msg_date).days

    thread_id = msg.get("threadId")
    already_replied = False
    if thread_id:
        thread = svc.users().threads().get(userId="me", id=thread_id, format="metadata").execute()
        for t_msg in thread.get("messages", []):
            t_labels  = t_msg.get("labelIds", [])
            t_headers = t_msg.get("payload", {}).get("headers", [])
            t_from    = get_header(t_headers, "From") or ""
            t_date_ms = int(t_msg.get("internalDate", 0))
            is_mine   = "SENT" in t_labels or my_email in t_from.lower()
            # Só conta como respondido se a mensagem enviada é POSTERIOR ao email analisado
            if is_mine and t_date_ms > ts_ms:
                already_replied = True
                break

    return msg_id, sender, subject, body, msg_id_header, msg_date, age_days, already_replied, msg.get("threadId")


def _generate_draft(client, msg_id, sender, subject, body):
    """Gera rascunho de resposta com IA — paralelo."""
    reply_text = ai_draft_reply(client, sender, subject, body)
    return msg_id, reply_text


# ─── AUTH ─────────────────────────────────────────────────────────────
def authenticate():
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDENTIALS_FILE.exists():
                print(f"ERRO: Ficheiro de credenciais não encontrado: {CREDENTIALS_FILE}")
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
            creds = flow.run_local_server(port=0)

        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())

    return build("gmail", "v1", credentials=creds)


# ─── HELPERS ──────────────────────────────────────────────────────────
def get_header(headers, name):
    for h in headers:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def get_body_text(payload):
    body = ""
    if "parts" in payload:
        for part in payload["parts"]:
            mime = part.get("mimeType", "")
            if mime == "text/plain" and "data" in part.get("body", {}):
                body += base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace")
            elif "parts" in part:
                body += get_body_text(part)
    elif "body" in payload and "data" in payload["body"]:
        body = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
    return body[:3000]


def get_body_html(payload):
    """Extrai HTML do body para encontrar links."""
    html = ""
    if "parts" in payload:
        for part in payload["parts"]:
            mime = part.get("mimeType", "")
            if mime == "text/html" and "data" in part.get("body", {}):
                html += base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace")
            elif "parts" in part:
                html += get_body_html(part)
    elif "body" in payload and "data" in payload["body"]:
        mime = payload.get("mimeType", "")
        if mime == "text/html":
            html = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
    return html


def extract_sender_email(from_header):
    """Extrai só o email de 'Nome <email@domain.com>'."""
    match = re.search(r'<(.+?)>', from_header)
    return match.group(1).lower() if match else from_header.lower().strip()


def extract_sender_domain(from_header):
    email = extract_sender_email(from_header)
    parts = email.split("@")
    return parts[1] if len(parts) == 2 else ""


def is_travel_domain(from_header):
    domain = extract_sender_domain(from_header)
    return any(td in domain for td in TRAVEL_DOMAINS)


def is_trusted_domain(from_header):
    domain = extract_sender_domain(from_header)
    return any(td in domain for td in TRUSTED_DOMAINS)


def get_all_label_names(service):
    results = service.users().labels().list(userId="me").execute()
    return {l["id"]: l["name"] for l in results.get("labels", [])}


def get_label_name_to_id(service):
    results = service.users().labels().list(userId="me").execute()
    return {l["name"]: l["id"] for l in results.get("labels", [])}


def get_or_create_label_with_color(service, label_name, bg_color=None, text_color=None):
    results = service.users().labels().list(userId="me").execute()
    for label in results.get("labels", []):
        if label["name"] == label_name:
            if bg_color and text_color:
                try:
                    service.users().labels().update(
                        userId="me", id=label["id"],
                        body={"name": label_name, "color": {"backgroundColor": bg_color, "textColor": text_color}},
                    ).execute()
                except Exception as _fb_err:
                    print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
            return label["id"]

    body = {"name": label_name, "labelListVisibility": "labelShow", "messageListVisibility": "show"}
    if bg_color and text_color:
        body["color"] = {"backgroundColor": bg_color, "textColor": text_color}

    created = service.users().labels().create(userId="me", body=body).execute()
    return created["id"]


def apply_label(service, msg_id, label_id, sender="", subject=""):
    service.users().messages().modify(
        userId="me", id=msg_id, body={"addLabelIds": [label_id]},
    ).execute()
    log_action("label", msg_id, sender, subject, label_id=label_id)


def archive_message(service, msg_id, sender="", subject=""):
    service.users().messages().modify(
        userId="me", id=msg_id, body={"removeLabelIds": ["INBOX"]},
    ).execute()
    log_action("archive", msg_id, sender, subject)


def move_to_spam(service, msg_id, sender="", subject=""):
    service.users().messages().modify(
        userId="me", id=msg_id, body={"addLabelIds": ["SPAM"], "removeLabelIds": ["INBOX"]},
    ).execute()
    log_action("spam", msg_id, sender, subject)


def star_message(service, msg_id, sender="", subject=""):
    service.users().messages().modify(
        userId="me", id=msg_id, body={"addLabelIds": ["STARRED"]},
    ).execute()
    log_action("star", msg_id, sender, subject)


def trash_message(service, msg_id, sender="", subject=""):
    service.users().messages().trash(userId="me", id=msg_id).execute()
    log_action("trash", msg_id, sender, subject)


def fetch_messages(service, query, max_results=500, label_ids=None):
    """Busca mensagens por query e/ou label_ids (label_ids é mais fiável para labels com emojis)."""
    messages = []
    kwargs = {"userId": "me", "maxResults": min(max_results, 500)}
    if query:
        kwargs["q"] = query
    if label_ids:
        kwargs["labelIds"] = label_ids

    result = service.users().messages().list(**kwargs).execute()
    messages.extend(result.get("messages", []))

    while "nextPageToken" in result and len(messages) < max_results:
        kwargs["maxResults"] = min(max_results - len(messages), 500)
        kwargs["pageToken"] = result["nextPageToken"]
        result = service.users().messages().list(**kwargs).execute()
        messages.extend(result.get("messages", []))

    return messages


def has_our_labels(msg_label_ids, our_label_ids_set):
    return bool(set(msg_label_ids or []) & our_label_ids_set)


def progress_bar(current, total, skipped=0, width=30):
    """Barra de progresso visual."""
    pct = current / total if total > 0 else 0
    filled = int(width * pct)
    bar = "█" * filled + "░" * (width - filled)
    skip_text = f" | {skipped} skipped" if skipped > 0 else ""
    sys.stdout.write(f"\r  [{bar}] {current}/{total} ({pct*100:.0f}%){skip_text}  ")
    sys.stdout.flush()
    if current == total:
        print()  # nova linha no fim


def get_openai_client():
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("\nERRO: OPENAI_API_KEY não definida.")
        print("Define com: set OPENAI_API_KEY=sk-...")
        return None
    return OpenAI(api_key=api_key)


def prepare_category_labels(service):
    label_ids = {}
    print("\nA preparar labels coloridos...")
    for cat_name, colors in CATEGORIES.items():
        label_ids[cat_name] = get_or_create_label_with_color(service, cat_name, colors["bg"], colors["text"])
        print(f"  ✓ {cat_name}")
    return label_ids


def prepare_priority_labels(service):
    label_ids = {}
    for label_name in PRIORITY_LABELS:
        colors = PRIORITY_COLORS[label_name]
        label_ids[label_name] = get_or_create_label_with_color(service, label_name, colors["bg"], colors["text"])
        print(f"  ✓ {label_name}")
    return label_ids


# ─── IA HELPERS ───────────────────────────────────────────────────────
def ai_categorize(client, sender, subject, body_snippet, is_travel):
    category_list = "\n".join(f'- "{cat}"' for cat in CATEGORIES.keys())

    trusted = is_trusted_domain(sender)

    travel_rule = ""
    if is_travel:
        travel_rule = """
REGRA ESPECIAL VIAGENS: Este email vem de um domínio de viagens/booking.
- Se contém uma RESERVA ESPECÍFICA (número de reserva, datas, nome de hotel, código de voo, confirmação, check-in, itinerário) → SEMPRE "✈️ Viagens & Booking", mesmo que tenha promos misturadas.
- Só classifica como "🛒 Promos & Ofertas" se for 100% promocional sem nenhuma reserva associada."""

    prompt = f"""Categoriza este email numa ÚNICA categoria:
{category_list}
- "🚫 Spam" (email lixo, scam, phishing)
{travel_rule}

Regras:
- Newsletters, digests, weekly updates → "📰 Newsletters"
- Promoções, descontos, ofertas, marketing → "🛒 Promos & Ofertas"
- Email de trabalho, reuniões, projectos, colegas → "💼 Trabalho"
- Bancos, pagamentos, facturas, transferências → "🏦 Finanças & Bancos"
- Notificações automáticas (GitHub, Render, Vercel, apps) → "🔔 Notificações & Alertas"
- Emails pessoais, família, amigos → "👤 Pessoal"
- Dev tools, APIs, documentação técnica, deploys → "🛠️ Dev & Tech"
- Confirmações de conta, passwords, verificações → "📋 Contas & Serviços"
- Viagens, voos, hotéis, reservas, booking → "✈️ Viagens & Booking"
- Spam, lixo, scam, phishing → "🚫 Spam"

Responde APENAS com o nome exacto da categoria.

De: {sender}
Assunto: {subject}
Conteúdo: {body_snippet[:1000]}"""

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=30, temperature=0,
        )
        result = response.choices[0].message.content.strip().strip('"')

        if "spam" in result.lower():
            # Domínio confiável nunca pode ser Spam
            if trusted:
                pass  # continua para categorizar normalmente
            else:
                return "🚫 Spam"
        for cat in CATEGORIES.keys():
            if cat.lower() in result.lower() or cat[2:].lower() in result.lower():
                return cat
        return "📋 Contas & Serviços"
    except Exception as e:
        print(f"  ERRO IA: {e}")
        return None


def ai_classify_priority(client, sender, subject, body_snippet):
    prompt = f"""Classifica este email numa ÚNICA categoria:

"⚡ Needs Reply" — APENAS se:
  - Uma pessoa real (não sistema/bot) está à espera de resposta directa
  - Fazem uma pergunta explícita ou pedem opinião/decisão
  - É uma conversa ou troca de mensagens humana
  NÃO usar para: newsletters, notificações, confirmações automáticas, recibos, alertas de sistema, marketing

"📌 Needs Action" — APENAS se:
  - Convite de reunião ou evento de calendário (Google Calendar, Outlook, etc.) que precisa de resposta (Sim/Não/Talvez)
  - Requer uma acção concreta da tua parte (aprovar, pagar, submeter, preencher, assinar)
  - Tem prazo ou consequência se ignorado
  NÃO usar para: FYI, updates informativos, newsletters

"ℹ️ FYI Only" — para tudo o resto:
  - Notificações automáticas, newsletters, recibos, confirmações
  - Emails informativos sem acção necessária
  - Emails de marketing ou promoções
  - Qualquer dúvida → usar FYI Only

Responde APENAS com uma das três categorias exactas acima.

De: {sender}
Assunto: {subject}
Conteúdo: {body_snippet[:1500]}"""

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=20, temperature=0,
        )
        result = response.choices[0].message.content.strip()
        for label in PRIORITY_LABELS:
            if label.lower() in result.lower() or label[2:].strip().lower() in result.lower():
                return label
        return "ℹ️ FYI Only"
    except Exception as e:
        print(f"  ERRO IA: {e}")
        return None


def ai_analyze_writing_style(client, email_text):
    """Analisa um email do utilizador e extrai notas de estilo de escrita."""
    prompt = f"""Analisa este email escrito por uma pessoa e extrai o seu estilo de escrita.

Email:
{email_text[:3000]}

Responde APENAS em JSON sem markdown:
{{
  "tom": "formal|descontraido|neutro",
  "comprimento": "curto|medio|longo",
  "caracteristicas": ["lista", "de", "traços", "do", "estilo"],
  "expressoes_tipicas": ["expressões", "ou", "frases", "características"],
  "notas": "resumo em 2-3 frases do estilo geral desta pessoa ao escrever emails"
}}"""
    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=400, temperature=0,
        )
        return _json.loads(response.choices[0].message.content.strip())
    except Exception as _fb_err:
        print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
        return None


def ai_draft_reply(client, sender, subject, body_snippet):
    identity = get_user_identity()
    cfg = load_user_config()
    profession = cfg.get("profession", "profissional")
    style_notes = cfg.get("writing_style_notes", "")
    style_tags = cfg.get("writing_style_tags", [])

    # Construir instrução de estilo
    style_instruction = "escreve em português (Portugal), curto, directo, natural"
    if style_tags:
        style_instruction += f" — estilo: {', '.join(style_tags)}"
    if style_notes:
        style_instruction += f"\n\nINSTRUÇÕES DE ESTILO (segue à risca):\n{style_notes}"

    prompt = f"""Decides se este email merece uma RESPOSTA POR EMAIL e, se sim, escreves essa resposta.
O destinatário é {identity}.

RESPONDE "SEM_RESPOSTA" se o email for qualquer destes casos:
- Convite de calendário / reunião (Google Calendar, Outlook) — a resposta é feita no calendário, não por email
- Welcome email, onboarding, "getting started", registo numa plataforma
- Bot, sistema automático, noreply, support@, hello@, team@, info@
- Newsletter, digest, update de produto, marketing
- Notificação automática (GitHub, Stripe, Google, Twilio, etc.)
- Resultado de sorteio, questionário, pesquisa automática
- Confirmação de pagamento, recibo, factura
- Qualquer email onde o remetente é claramente um serviço ou sistema
- Qualquer dúvida → "SEM_RESPOSTA"

Só escreves resposta se o email for claramente um destes casos:
- Uma pessoa real a falar directamente com o destinatário pelo nome
- Pedido de serviço, proposta de trabalho ou colaboração relacionada com {profession}
- Proposta de serviços ou colaboração endereçada a ele/ela
- Pergunta ou conversa pessoal de alguém que espera resposta

Se merece resposta: {style_instruction}
Se não merece: responde apenas "SEM_RESPOSTA".

De: {sender}
Assunto: {subject}
Conteúdo: {body_snippet[:2000]}

Resposta:"""

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=300, temperature=0.7,
        )
        result = response.choices[0].message.content.strip()
        if "SEM_RESPOSTA" in result:
            return None
        return result
    except Exception as e:
        print(f"  ERRO IA: {e}")
        return None


def ai_check_phishing(client, sender, subject, body_snippet, links):
    prompt = f"""Analisa este email e determina se é phishing, scam, ou suspeito.
Verifica:
- O remetente parece legítimo?
- O assunto usa táticas de urgência/medo?
- Os links parecem suspeitos?
- O conteúdo pede dados pessoais, passwords, pagamentos urgentes?

Responde com:
- "SEGURO" — email legítimo
- "SUSPEITO" — possivelmente phishing/scam (explica porquê em 1 frase)
- "PERIGOSO" — quase certamente phishing/scam (explica porquê em 1 frase)

De: {sender}
Assunto: {subject}
Links encontrados: {', '.join(links[:10]) if links else 'nenhum'}
Conteúdo: {body_snippet[:1500]}"""

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=100, temperature=0,
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        print(f"  ERRO IA: {e}")
        return None


def ai_summarize_newsletters(client, newsletters_text):
    prompt = f"""Resume estas newsletters/updates num digest conciso em português.
Agrupa por tema. Para cada item, dá o essencial em 1-2 frases.
Formato: bullet points organizados por tema.

Newsletters:
{newsletters_text[:6000]}"""

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1000, temperature=0.3,
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        print(f"  ERRO IA: {e}")
        return None


# ══════════════════════════════════════════════════════════════════════
# COMANDO 1: ORGANIZAR EMAILS EM CATEGORIAS COLORIDAS
# ══════════════════════════════════════════════════════════════════════
def cmd_organizar(service, limit=500):
    print("\n" + "=" * 60)
    print("  1 — ORGANIZAR EMAILS EM CATEGORIAS COLORIDAS")
    print("  Sender Rules → Subject Patterns → IA (fallback)")
    print("=" * 60)

    # Pré-carregar regras determinísticas
    sr = load_sender_rules()
    sp = load_subject_patterns()
    sr_count = len(sr["domains"]) + len(sr["emails"])
    sp_count = len(sp)
    print(f"\n  Regras carregadas: {sr_count} sender rules, {sp_count} subject patterns")

    start_session("1 — Organizar")
    label_ids = prepare_category_labels(service)

    # Preparar label de prioridade (para aplicar junto quando determinístico)
    priority_label_ids = {}
    for pl in PRIORITY_LABELS:
        colors = PRIORITY_COLORS[pl]
        priority_label_ids[pl] = get_or_create_label_with_color(service, pl, colors["bg"], colors["text"])

    all_labels_map = get_all_label_names(service)
    our_label_ids = {lid for lid, name in all_labels_map.items() if name in ALL_OUR_LABELS}

    print(f"\nA buscar emails em todo o correio (limite: {limit})...")
    messages = fetch_messages(service, "-in:spam -in:trash -in:sent -in:drafts", max_results=limit)
    total = len(messages)
    print(f"Encontrados: {total} emails na inbox")

    stats = {cat: 0 for cat in CATEGORIES.keys()}
    stats["🚫 Spam (pendente)"] = 0
    stats["🚫 Spam (auto)"] = 0
    stats["📦 Arquivado"] = 0
    stats["⏭️ Já processado"] = 0
    stats["🎯 Regras (sem IA)"] = 0
    stats["🤖 IA"] = 0
    stats["Erro"] = 0

    # ── FASE 1: Fetch paralelo ───────────────────────────────────────
    print(f"\n[Fase 1/4] A fazer fetch de {total} emails em paralelo ({PARALLEL_FETCH} workers)...")
    fetched = {}   # msg_id → (sender, subject, body, travel, age_hours)
    skipped = 0

    msg_ids = [m["id"] for m in messages]
    futures_map = {}

    with ThreadPoolExecutor(max_workers=PARALLEL_FETCH) as pool:
        for msg_id in msg_ids:
            fut = pool.submit(_fetch_message, msg_id, our_label_ids)
            futures_map[fut] = msg_id

        done_count = 0
        for fut in as_completed(futures_map):
            done_count += 1
            progress_bar(done_count, total, skipped)
            try:
                result = fut.result()
                m_id, sender, subject, body, travel, age_hours, was_skipped = result
                if was_skipped:
                    stats["⏭️ Já processado"] += 1
                    skipped += 1
                else:
                    fetched[m_id] = (sender, subject, body, travel, age_hours)
            except Exception as e:
                stats["Erro"] += 1

    print(f"\n  Fetch completo: {len(fetched)} para classificar, {skipped} já processados")

    # ── FASE 2: Regras determinísticas (sem IA, instantâneo) ──────
    print(f"\n[Fase 2/4] A aplicar regras determinísticas...")
    determined = {}   # msg_id → (sender, subject, category, priority, action)
    needs_ai = []     # [(msg_id, sender, subject, body, travel)]
    spam_auto = []    # Spam de sender_rules (sem confirmação)

    for m_id, (sender, subject, body, travel, age_hours) in fetched.items():
        det = deterministic_classify(sender, subject, age_hours)
        if det and det["category"]:
            determined[m_id] = (sender, subject, det["category"], det.get("priority"), det.get("action"))
        else:
            needs_ai.append((m_id, sender, subject, body, travel))

    print(f"  🎯 Regras: {len(determined)} emails classificados sem IA")
    print(f"  🤖 IA: {len(needs_ai)} emails precisam de IA")
    stats["🎯 Regras (sem IA)"] = len(determined)

    # Aplicar regras determinísticas
    det_processed = 0
    for m_id, (sender, subject, category, priority, action) in determined.items():
        det_processed += 1

        # Spam auto (de sender_rules blacklist) → directo
        if category == "🚫 Spam":
            if action == "spam" and not DRY_RUN:
                move_to_spam(service, m_id, sender, subject)
                print(f"  [{det_processed}/{len(determined)}] 🚫→SPAM  {sender[:40]} | {subject[:40]}")
                stats["🚫 Spam (auto)"] += 1
            else:
                spam_auto.append({"id": m_id, "sender": sender, "subject": subject})
                stats["🚫 Spam (pendente)"] += 1
            continue

        if DRY_RUN:
            print(f"  [{det_processed}/{len(determined)}] 🎯 {category[:20]:20s} {sender[:30]} [DRY RUN]")
            stats[category] = stats.get(category, 0) + 1
            continue

        # Aplicar categoria
        apply_label(service, m_id, label_ids[category], sender, subject)
        stats[category] = stats.get(category, 0) + 1

        # Aplicar prioridade se definida
        if priority and priority in priority_label_ids:
            apply_label(service, m_id, priority_label_ids[priority], sender, subject)

        # Archive (da regra ou da categoria)
        should_archive = action == "archive" or category in ARCHIVE_CATEGORIES
        if should_archive:
            archive_message(service, m_id, sender, subject)
            stats["📦 Arquivado"] += 1
            print(f"  [{det_processed}/{len(determined)}] 🎯 {category[:20]:20s} + Arquivo  {subject[:35]}")
        else:
            prio_tag = f" + {priority}" if priority else ""
            print(f"  [{det_processed}/{len(determined)}] 🎯 {category[:20]:20s}{prio_tag}  {subject[:35]}")

    # ── FASE 3: Classificação IA paralela (só para emails sem regra) ─
    classified = {}
    if needs_ai:
        client = get_openai_client()
        if not client:
            print("  ⚠️  Sem OpenAI API key — emails sem regra ficam por classificar")
        else:
            print(f"\n[Fase 3/4] A classificar {len(needs_ai)} emails com IA ({PARALLEL_AI} workers)...")

            ai_futures = {}
            with ThreadPoolExecutor(max_workers=PARALLEL_AI) as pool:
                for m_id, sender, subject, body, travel in needs_ai:
                    fut = pool.submit(_classify_email, client, m_id, sender, subject, body, travel)
                    ai_futures[fut] = m_id

                done_count = 0
                ai_total = len(needs_ai)
                for fut in as_completed(ai_futures):
                    done_count += 1
                    progress_bar(done_count, ai_total, 0)
                    try:
                        m_id, sender, subject, category = fut.result()
                        classified[m_id] = (sender, subject, category)
                    except Exception as _fb_err:
                        print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
                        stats["Erro"] += 1

            print(f"\n  IA classificou: {len(classified)} emails")
            stats["🤖 IA"] = len(classified)
    else:
        print(f"\n[Fase 3/4] Não precisa de IA — todas as regras foram suficientes! 🎉")

    # ── FASE 4: Aplicar labels da IA (sequencial) ────────────────────
    spam_pending = list(spam_auto)  # juntar spam auto não-confirmado
    processed = 0

    if classified:
        print(f"\n[Fase 4/4] A aplicar labels da IA...")
    for m_id, (sender, subject, category) in classified.items():
        processed += 1
        print(f"\n  [{processed}/{len(classified)}] {sender[:50]}")
        print(f"    {subject[:60]}")

        if not category:
            print(f"    → ERRO (ignorado)")
            stats["Erro"] += 1
            continue

        if DRY_RUN:
            print(f"    → {category} [DRY RUN]")
            stats[category] = stats.get(category, 0) + 1
            continue

        if category == "🚫 Spam":
            spam_pending.append({"id": m_id, "sender": sender, "subject": subject})
            print(f"    → 🚫 Spam detectado (aguarda confirmação)")
            stats["🚫 Spam (pendente)"] += 1
            continue

        apply_label(service, m_id, label_ids[category], sender, subject)
        stats[category] = stats.get(category, 0) + 1

        if category in ARCHIVE_CATEGORIES:
            archive_message(service, m_id, sender, subject)
            print(f"    → {category} + Arquivado ✓")
            stats["📦 Arquivado"] += 1
        else:
            print(f"    → {category} ✓")

    print(f"\n\n--- Organização completa ---")
    print(f"  Processados: {len(determined) + len(classified)} | Skipped: {skipped}")
    for k, v in stats.items():
        if v > 0:
            print(f"  {k}: {v}")

    # ── Confirmação de Spam ──────────────────────────────────────────
    if spam_pending and not DRY_RUN:
        print(f"\n{'='*60}")
        print(f"  ⚠️  A IA detectou {len(spam_pending)} emails suspeitos de Spam.")
        print(f"  Revê e selecciona quais mover!\n")
        for idx, s in enumerate(spam_pending):
            print(f"  [{idx+1:2d}] {s['sender'][:50]}")
            print(f"        {s['subject'][:50]}")
        print(f"\n{'='*60}")
        print(f"  A  — Mover TODOS para Spam")
        print(f"  Números separados por vírgula (ex: 1,3,5) — mover seleccionados")
        print(f"  Q  — Ignorar (não mover nenhum)")

        spam_action = input("\n  Escolha: ").strip().upper()

        if spam_action == "Q":
            print(f"  Nenhum email movido para Spam.")
        else:
            if spam_action == "A":
                to_spam = spam_pending
            else:
                indices = [int(x.strip()) - 1 for x in spam_action.split(",") if x.strip().isdigit()]
                to_spam = [spam_pending[i] for i in indices if 0 <= i < len(spam_pending)]

            for s in to_spam:
                move_to_spam(service, s["id"], s["sender"], s["subject"])
            print(f"  {len(to_spam)} emails movidos para Spam ✓")

    end_session()


# ══════════════════════════════════════════════════════════════════════
# COMANDO 2: CLASSIFICAR PRIORIDADE (REPLY / ACTION / FYI)
# ══════════════════════════════════════════════════════════════════════
def cmd_prioridade(service, limit=500):
    print("\n" + "=" * 60)
    print("  2 — CLASSIFICAR PRIORIDADE (REPLY / ACTION / FYI)")
    print("  Sender Rules → Subject Patterns → IA (fallback)")
    print("=" * 60)

    start_session("2 — Prioridade")
    label_ids = prepare_priority_labels(service)

    all_labels_map = get_all_label_names(service)
    priority_ids = {lid for lid, name in all_labels_map.items() if name in PRIORITY_LABELS}
    # Qualquer label de prioridade serve para skip
    any_priority_id = next(iter(priority_ids), None)

    print(f"\nA buscar emails em todo o correio (limite: {limit})...")
    messages = fetch_messages(service, "-in:spam -in:trash -in:sent -in:drafts", max_results=limit)
    total = len(messages)
    print(f"Encontrados: {total} emails")

    stats = {l: 0 for l in PRIORITY_LABELS}
    stats["⏭️ Já processado"] = 0
    stats["🎯 Regras (sem IA)"] = 0
    stats["🤖 IA"] = 0
    stats["Erro"] = 0

    # ── FASE 1: Fetch paralelo ───────────────────────────────────────
    print(f"\n[Fase 1/3] A fazer fetch de {total} emails ({PARALLEL_FETCH} workers)...")
    fetched = {}   # msg_id → (sender, subject, body)
    skipped = 0
    msg_ids = [m["id"] for m in messages]
    fetch_futures = {}

    with ThreadPoolExecutor(max_workers=PARALLEL_FETCH) as pool:
        for msg_id in msg_ids:
            fut = pool.submit(_fetch_message_meta, msg_id, any_priority_id)
            fetch_futures[fut] = msg_id

        done_count = 0
        for fut in as_completed(fetch_futures):
            done_count += 1
            progress_bar(done_count, total, skipped)
            try:
                result = fut.result()
                if result is None:
                    stats["⏭️ Já processado"] += 1
                    skipped += 1
                else:
                    m_id, sender, subject, body = result
                    fetched[m_id] = (sender, subject, body)
            except Exception as _fb_err:
                print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
                stats["Erro"] += 1

    to_classify = [(m_id, *v) for m_id, v in fetched.items()]
    print(f"\n  Fetch completo: {len(to_classify)} para classificar, {skipped} já processados")

    # ── FASE 2: Regras determinísticas para prioridade ───────────────
    print(f"\n[Fase 2/3] A aplicar regras determinísticas de prioridade...")
    determined = {}   # msg_id → (sender, subject, priority)
    needs_ai = []     # [(msg_id, sender, subject, body)]

    for m_id, sender, subject, body in to_classify:
        det = deterministic_classify(sender, subject)
        if det and det.get("priority"):
            determined[m_id] = (sender, subject, det["priority"])
        else:
            needs_ai.append((m_id, sender, subject, body))

    print(f"  🎯 Regras: {len(determined)} com prioridade determinística")
    print(f"  🤖 IA: {len(needs_ai)} precisam de IA")

    # Aplicar prioridades determinísticas
    for m_id, (sender, subject, priority) in determined.items():
        if not DRY_RUN:
            apply_label(service, m_id, label_ids[priority], sender, subject)
        print(f"  🎯 {priority}  {subject[:50]}")
        stats[priority] = stats.get(priority, 0) + 1
        stats["🎯 Regras (sem IA)"] += 1

    # ── FASE 3: Classificação IA (só para emails sem regra) ──────────
    classified = {}
    if needs_ai:
        client = get_openai_client()
        if not client:
            print("  ⚠️  Sem OpenAI API key — emails sem regra ficam por classificar")
        else:
            print(f"\n[Fase 3/3] A classificar {len(needs_ai)} com IA ({PARALLEL_AI} workers)...")

            ai_futures = {}
            with ThreadPoolExecutor(max_workers=PARALLEL_AI) as pool:
                for m_id, sender, subject, body in needs_ai:
                    fut = pool.submit(_classify_priority, client, m_id, sender, subject, body)
                    ai_futures[fut] = m_id

                done_count = 0
                ai_total = len(needs_ai)
                for fut in as_completed(ai_futures):
                    done_count += 1
                    progress_bar(done_count, ai_total, 0)
                    try:
                        m_id, sender, subject, category = fut.result()
                        classified[m_id] = (sender, subject, category)
                    except Exception as _fb_err:
                        print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
                        stats["Erro"] += 1

            print(f"\n  IA classificou: {len(classified)} emails")
            stats["🤖 IA"] = len(classified)
    else:
        print(f"\n[Fase 3/3] Não precisa de IA — regras foram suficientes! 🎉")

    # Aplicar labels da IA (sequencial)
    processed = 0
    for m_id, (sender, subject, category) in classified.items():
        processed += 1
        print(f"\n  [{processed}/{len(classified)}] {sender[:50]}")
        print(f"    {subject[:60]}")

        if category:
            print(f"    → {category}" + (" ✓" if not DRY_RUN else " [DRY RUN]"))
            stats[category] = stats.get(category, 0) + 1
            if not DRY_RUN:
                apply_label(service, m_id, label_ids[category], sender, subject)
        else:
            stats["Erro"] += 1

    end_session()
    print(f"\n\n--- Prioridade completa ---")
    print(f"  Processados: {len(determined) + len(classified)} | Skipped: {skipped}")
    for k, v in stats.items():
        if v > 0:
            print(f"  {k}: {v}")


# ══════════════════════════════════════════════════════════════════════
# COMANDO 3: GERAR RASCUNHOS DE RESPOSTA AUTOMÁTICA
# ══════════════════════════════════════════════════════════════════════
def cmd_auto_reply(service, limit=50):
    print("\n" + "=" * 60)
    print("  3 — GERAR RASCUNHOS DE RESPOSTA AUTOMÁTICA")
    print("  Cria rascunhos para emails marcados 'Needs Reply'")
    print("=" * 60)

    client = get_openai_client()
    if not client:
        return

    # Buscar emails com Needs Reply OU Needs Action — IA decide qual merece resposta por email
    all_labels = get_label_name_to_id(service)
    needs_reply_id  = all_labels.get("⚡ Needs Reply")
    needs_action_id = all_labels.get("📌 Needs Action")

    candidate_ids = [lid for lid in [needs_reply_id, needs_action_id] if lid]
    if not candidate_ids:
        print("\nNenhum email com label de prioridade encontrado.")
        print("Corre primeiro o comando 2 (Prioridade).")
        return

    print(f"\nA buscar emails (Needs Reply + Needs Action) (limite: {limit})...")
    # API não faz OR entre labels — buscar separado e juntar sem duplicados
    seen = {}
    for lid in candidate_ids:
        for m in fetch_messages(service, None, max_results=limit, label_ids=[lid]):
            seen[m["id"]] = m
    messages = list(seen.values())[:limit]
    print(f"Encontrados: {len(messages)} emails candidatos")

    import datetime

    # Email do utilizador (para detectar respostas já dadas)
    profile = service.users().getProfile(userId="me").execute()
    my_email = profile.get("emailAddress", "").lower()

    total = len(messages)
    msg_ids = [m["id"] for m in messages]

    # ── FASE 1: Fetch paralelo + thread check ───────────────────────
    print(f"\n[Fase 1/3] A fazer fetch + verificar threads ({PARALLEL_FETCH} workers)...")
    fetched = {}  # msg_id → (sender, subject, body, msg_id_header, msg_date, age_days, already_replied, thread_id)

    with ThreadPoolExecutor(max_workers=PARALLEL_FETCH) as pool:
        futs = {pool.submit(_fetch_reply_candidate, mid, my_email): mid for mid in msg_ids}
        done = 0
        for fut in as_completed(futs):
            done += 1
            progress_bar(done, total)
            try:
                mid, sender, subject, body, mid_hdr, msg_date, age_days, replied, tid = fut.result()
                fetched[mid] = (sender, subject, body, mid_hdr, msg_date, age_days, replied, tid)
            except Exception as _fb_err:
                print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")

    to_draft = [(mid, *v) for mid, v in fetched.items() if not v[6]]  # excluir já respondidos
    skipped_replied = len(fetched) - len(to_draft)
    # Mostrar quais foram ignorados por já terem resposta
    for mid, (sender, subject, body, mid_hdr, msg_date, age_days, replied, tid) in fetched.items():
        if replied:
            print(f"\n  ↩️  Já respondido: {subject[:60]} | {sender[:40]}")
    print(f"\n  {len(to_draft)} para analisar, {skipped_replied} já respondidos (skip)")

    # ── FASE 2: Gerar rascunhos com IA em paralelo ──────────────────
    print(f"\n[Fase 2/3] A gerar rascunhos com IA ({PARALLEL_AI} workers)...")
    drafts = {}  # msg_id → reply_text (None = não responder)

    with ThreadPoolExecutor(max_workers=PARALLEL_AI) as pool:
        futs = {pool.submit(_generate_draft, client, mid, sender, subject, body): mid
                for mid, sender, subject, body, *_ in to_draft}
        done = 0
        for fut in as_completed(futs):
            done += 1
            progress_bar(done, len(to_draft))
            try:
                mid, reply_text = fut.result()
                drafts[mid] = reply_text
            except Exception as _fb_err:
                print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
                drafts[futs[fut]] = None

    has_reply = [(mid, drafts[mid]) for mid, *_ in to_draft if drafts.get(mid)]
    print(f"\n  {len(has_reply)} com rascunho proposto, {len(to_draft) - len(has_reply)} ignorados pela IA")

    # ── FASE 3: Confirmação 1 a 1 (sequencial) ──────────────────────
    print(f"\n[Fase 3/3] A confirmar rascunhos...\n")
    drafts_created = 0

    # Reindexar fetched por msg_id para acesso rápido
    for i, (mid, reply_text) in enumerate(has_reply):
        sender, subject, body, mid_hdr, msg_date, age_days, _, tid = fetched[mid]

        if age_days == 0:   age_str, urgency = "hoje",               "🔴 URGENTE"
        elif age_days == 1: age_str, urgency = "ontem",              "🔴 URGENTE"
        elif age_days <= 3: age_str, urgency = f"há {age_days} dias","🟠 RECENTE"
        elif age_days <= 7: age_str, urgency = f"há {age_days} dias","🟡 ESTA SEMANA"
        elif age_days <= 30:age_str, urgency = f"há {age_days} dias","⚪ ANTIGO"
        else:               age_str, urgency = f"há {age_days} dias","🪦 MUITO ANTIGO"

        print(f"  {'═'*56}")
        print(f"  [{i+1}/{len(has_reply)}] {sender[:52]}")
        print(f"  Assunto : {subject[:52]}")
        print(f"  Data    : {msg_date.strftime('%d/%m/%Y %H:%M')}  ({age_str})  {urgency}")
        print(f"\n  Rascunho proposto:")
        print(f"  {'─'*56}")
        for line in reply_text.split("\n"):
            print(f"    {line}")
        print(f"  {'─'*56}")

        if DRY_RUN:
            print(f"    → [DRY RUN] Rascunho não criado")
            continue

        confirm = input("  Criar este rascunho? (s / N / q para sair): ").strip().lower()
        if confirm == "q":
            print("  A parar.")
            break
        if confirm != "s":
            print(f"    → Skip")
            continue

        import email.mime.text
        sender_email  = extract_sender_email(sender)
        reply_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        mime_msg = email.mime.text.MIMEText(reply_text)
        mime_msg["to"]      = sender_email
        mime_msg["subject"] = reply_subject
        if mid_hdr:
            mime_msg["In-Reply-To"] = mid_hdr
            mime_msg["References"]  = mid_hdr

        raw = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode()
        service.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw, "threadId": tid}},
        ).execute()
        print(f"    → Rascunho criado ✓")
        drafts_created += 1

    print(f"\n\n--- Auto-Reply completo ---")
    print(f"  Rascunhos criados : {drafts_created}")
    print(f"  Já respondidos    : {skipped_replied} (ignorados)")
    print(f"  Abre o Gmail → Rascunhos para rever e enviar!")


# ══════════════════════════════════════════════════════════════════════
# COMANDO 4: ENCONTRAR NEWSLETTERS PARA CANCELAR SUBSCRIÇÃO
# ══════════════════════════════════════════════════════════════════════
def cmd_unsubscribe(service, limit=500):
    print("\n" + "=" * 60)
    print("  4 — ENCONTRAR NEWSLETTERS PARA CANCELAR SUBSCRIÇÃO")
    print("  Lista newsletters com links de unsubscribe")
    print("=" * 60)

    print("\nA buscar newsletters e promos...")
    # Excluir emails enviados pelo próprio utilizador
    messages = fetch_messages(service, "unsubscribe -from:me -in:sent -in:drafts", max_results=limit)
    print(f"A analisar {len(messages)} emails com 'unsubscribe'...")

    # Agrupar por remetente
    sender_count = Counter()
    sender_unsub = {}

    total = len(messages)
    for i, msg_info in enumerate(messages):
        msg = service.users().messages().get(userId="me", id=msg_info["id"], format="full").execute()
        headers = msg.get("payload", {}).get("headers", [])
        sender = get_header(headers, "From")
        sender_email = extract_sender_email(sender)
        sender_count[sender_email] += 1

        if sender_email not in sender_unsub:
            list_unsub = get_header(headers, "List-Unsubscribe")
            if list_unsub:
                url_match = re.search(r'<(https?://[^>]+)>', list_unsub)
                if url_match:
                    sender_unsub[sender_email] = url_match.group(1)

            if sender_email not in sender_unsub:
                html = get_body_html(msg.get("payload", {}))
                unsub_match = re.search(r'href=["\']?(https?://[^"\'>\s]*unsub[^"\'>\s]*)', html, re.IGNORECASE)
                if unsub_match:
                    sender_unsub[sender_email] = unsub_match.group(1)

        progress_bar(i + 1, total)

    # Ordenar por frequência
    print(f"\n{'='*60}")
    print(f"  TOP REMETENTES COM UNSUBSCRIBE")
    print(f"  (ordenado por quantidade de emails recebidos)")
    print(f"{'='*60}\n")

    for sender_email, count in sender_count.most_common(30):
        unsub_link = sender_unsub.get(sender_email, "")
        link_text = f"\n    Unsubscribe: {unsub_link}" if unsub_link else "\n    (link não encontrado — abre um email e procura)"
        print(f"  [{count:3d} emails] {sender_email}{link_text}\n")

    print(f"\nTotal: {len(sender_count)} remetentes com opção de unsubscribe")
    print(f"Abre os links no browser para cancelar as subscrições que não queres.")


# ══════════════════════════════════════════════════════════════════════
# COMANDO 5: RESUMO SEMANAL DE NEWSLETTERS (DIGEST)
# ══════════════════════════════════════════════════════════════════════
def cmd_digest(service):
    print("\n" + "=" * 60)
    print("  5 — RESUMO SEMANAL DE NEWSLETTERS (DIGEST)")
    print("  Resume todas as newsletters dos últimos 7 dias")
    print("=" * 60)

    client = get_openai_client()
    if not client:
        return

    # Buscar newsletters da última semana
    week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y/%m/%d")

    all_labels = get_label_name_to_id(service)
    newsletter_id = all_labels.get("📰 Newsletters")

    if newsletter_id:
        # Buscar pelo label
        print(f"\nA buscar newsletters desde {week_ago}...")
        messages = fetch_messages(service, f"after:{week_ago}", max_results=100)
        # Filtrar por label
        filtered = []
        for msg_info in messages:
            msg_meta = service.users().messages().get(userId="me", id=msg_info["id"], format="metadata").execute()
            if newsletter_id in (msg_meta.get("labelIds") or []):
                filtered.append(msg_info)
        messages = filtered
    else:
        print(f"\nLabel '📰 Newsletters' não encontrado. A procurar por keywords...")
        messages = fetch_messages(service, f"after:{week_ago} (newsletter OR digest OR weekly)", max_results=50)

    print(f"Encontradas: {len(messages)} newsletters")

    if not messages:
        print("Nenhuma newsletter encontrada neste período.")
        return

    # Recolher conteúdo
    newsletters_text = ""
    for msg_info in messages[:20]:  # Limitar a 20 para não explodir tokens
        msg = service.users().messages().get(userId="me", id=msg_info["id"], format="full").execute()
        headers = msg.get("payload", {}).get("headers", [])
        subject = get_header(headers, "Subject") or "(sem assunto)"
        sender = get_header(headers, "From") or "(desconhecido)"
        body_text = get_body_text(msg.get("payload", {}))

        newsletters_text += f"\n---\nDe: {sender}\nAssunto: {subject}\n{body_text[:500]}\n"

    print("\nA gerar digest com IA...")
    digest = ai_summarize_newsletters(client, newsletters_text)

    if digest:
        print(f"\n{'='*60}")
        print(f"  📰 DIGEST SEMANAL — {datetime.now().strftime('%d/%m/%Y')}")
        print(f"{'='*60}\n")
        print(digest)
        print(f"\n{'='*60}")
    else:
        print("Erro ao gerar digest.")


# ══════════════════════════════════════════════════════════════════════
# COMANDO 6: MARCAR CONTACTOS VIP COM ESTRELA AUTOMÁTICA
# ══════════════════════════════════════════════════════════════════════
def cmd_vip_stars(service, limit=500):
    print("\n" + "=" * 60)
    print("  6 — MARCAR CONTACTOS VIP COM ESTRELA AUTOMÁTICA")
    print("  Emails de contactos importantes ficam com ⭐")
    print("=" * 60)

    if not VIP_CONTACTS:
        print("\nNenhum contacto VIP definido!")
        print("Edita o ficheiro gmail_cleanup.py e adiciona emails à lista VIP_CONTACTS:")
        print('  VIP_CONTACTS = ["cliente@empresa.com", "chefe@trabalho.com"]')

        resp = input("\nQueres adicionar contactos VIP agora? (s/n): ").strip().lower()
        if resp == "s":
            print("Escreve os emails separados por vírgula:")
            emails_input = input("> ").strip()
            vip_list = [e.strip().lower() for e in emails_input.split(",") if "@" in e]
            if not vip_list:
                print("Nenhum email válido.")
                return
        else:
            return
    else:
        vip_list = VIP_CONTACTS

    print(f"\nContactos VIP: {', '.join(vip_list)}")
    print("A buscar emails na inbox...")

    messages = fetch_messages(service, "-in:spam -in:trash -in:sent -in:drafts", max_results=limit)
    starred = 0

    total = len(messages)
    for i, msg_info in enumerate(messages):
        msg = service.users().messages().get(userId="me", id=msg_info["id"], format="metadata").execute()

        if "STARRED" in (msg.get("labelIds") or []):
            progress_bar(i + 1, total)
            continue

        headers = msg.get("payload", {}).get("headers", [])
        sender = get_header(headers, "From")
        sender_email = extract_sender_email(sender)

        if sender_email in vip_list:
            subject = get_header(headers, "Subject") or "(sem assunto)"
            print(f"\n  ⭐ {sender_email} — {subject[:60]}")

            if not DRY_RUN:
                star_message(service, msg_info["id"])

            starred += 1

        progress_bar(i + 1, total)

    print(f"\n\n--- VIP Stars completo ---")
    print(f"  Emails com estrela: {starred}")


# ══════════════════════════════════════════════════════════════════════
# COMANDO 7: ARQUIVAR EMAILS INFORMATIVOS ANTIGOS (+3 MESES)
# ══════════════════════════════════════════════════════════════════════
def cmd_expirar(service, limit=500):
    print("\n" + "=" * 60)
    print("  7 — ARQUIVAR EMAILS INFORMATIVOS ANTIGOS (+3 MESES)")
    print("  Move emails 'FYI Only' antigos para fora da inbox")
    print("=" * 60)

    cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y/%m/%d")

    all_labels = get_label_name_to_id(service)
    fyi_id = all_labels.get("ℹ️ FYI Only")

    if not fyi_id:
        print("\nLabel 'ℹ️ FYI Only' não encontrado. Corre primeiro o comando 2.")
        return

    start_session("7 — Expirar antigos")
    print(f"\nA buscar emails FYI anteriores a {cutoff}...")
    messages = fetch_messages(service, f"-in:spam -in:trash -in:sent -in:drafts before:{cutoff}", max_results=limit)

    archived = 0
    total = len(messages)
    for i, msg_info in enumerate(messages):
        msg = service.users().messages().get(userId="me", id=msg_info["id"], format="metadata").execute()

        if fyi_id not in (msg.get("labelIds") or []):
            progress_bar(i + 1, total)
            continue

        headers = msg.get("payload", {}).get("headers", [])
        subject = get_header(headers, "Subject") or "(sem assunto)"
        sender = get_header(headers, "From") or "(desconhecido)"

        print(f"\n  📦 {sender[:50]} — {subject[:50]}")

        if not DRY_RUN:
            archive_message(service, msg_info["id"], sender, subject)

        archived += 1
        progress_bar(i + 1, total)

    end_session()
    print(f"\n\n--- Expiração completa ---")
    print(f"  Arquivados: {archived}")


# ══════════════════════════════════════════════════════════════════════
# COMANDO 8: DETECTAR E LIMPAR EMAILS DUPLICADOS
# ══════════════════════════════════════════════════════════════════════
def cmd_duplicados(service, limit=500):
    print("\n" + "=" * 60)
    print("  8 — DETECTAR E LIMPAR EMAILS DUPLICADOS")
    print("  Encontra emails repetidos e mantém só o mais recente")
    print("=" * 60)

    print("\nA buscar emails na inbox...")
    messages = fetch_messages(service, "-in:spam -in:trash -in:sent -in:drafts", max_results=limit)
    print(f"A analisar {len(messages)} emails...")

    # Agrupar por assunto + remetente
    seen = {}
    total = len(messages)
    for i, msg_info in enumerate(messages):
        msg = service.users().messages().get(userId="me", id=msg_info["id"], format="metadata").execute()
        progress_bar(i + 1, total)
        headers = msg.get("payload", {}).get("headers", [])
        subject = get_header(headers, "Subject") or ""
        sender = extract_sender_email(get_header(headers, "From") or "")
        internal_date = int(msg.get("internalDate", 0))

        # Limpar subject (remover Re:, Fwd:, etc.)
        clean_subject = re.sub(r'^(Re:|Fwd?:|Fw:)\s*', '', subject, flags=re.IGNORECASE).strip().lower()
        key = (sender, clean_subject)

        if key not in seen:
            seen[key] = []
        seen[key].append((msg_info["id"], internal_date))

    # Encontrar duplicados
    duplicates_to_remove = []
    for key, msg_list in seen.items():
        if len(msg_list) <= 1:
            continue
        # Ordenar por data (mais recente primeiro), manter o primeiro
        msg_list.sort(key=lambda x: x[1], reverse=True)
        for msg_id, _ in msg_list[1:]:
            duplicates_to_remove.append((key, msg_id))

    print(f"\nDuplicados encontrados: {len(duplicates_to_remove)}")

    if not duplicates_to_remove:
        print("Inbox limpa, sem duplicados!")
        return

    for (sender, subject), msg_id in duplicates_to_remove:
        print(f"  🗑️ {sender[:40]} — {subject[:50]}")

    if DRY_RUN:
        print(f"\n[DRY RUN] Nenhum email removido.")
        return

    resp = input(f"\nArquivar {len(duplicates_to_remove)} duplicados? (s/n): ").strip().lower()
    if resp != "s":
        print("Cancelado.")
        return

    start_session("8 — Duplicados")
    for (sender, subject), msg_id in duplicates_to_remove:
        archive_message(service, msg_id, sender, subject)
    end_session()

    print(f"\n--- Duplicados completo ---")
    print(f"  Arquivados: {len(duplicates_to_remove)}")


# ══════════════════════════════════════════════════════════════════════
# COMANDO 9: VERIFICAR EMAILS SUSPEITOS (PHISHING / SCAM)
# ══════════════════════════════════════════════════════════════════════
def cmd_phishing(service, limit=200):
    print("\n" + "=" * 60)
    print("  9 — VERIFICAR EMAILS SUSPEITOS (PHISHING / SCAM)")
    print("  IA analisa links e conteúdo para detectar ameaças")
    print("=" * 60)

    client = get_openai_client()
    if not client:
        return

    print("\nA buscar emails na inbox...")
    messages = fetch_messages(service, "-in:spam -in:trash -in:sent -in:drafts", max_results=limit)
    print(f"A analisar {len(messages)} emails...")

    threats = []
    total = len(messages)

    for i, msg_info in enumerate(messages):
        msg = service.users().messages().get(userId="me", id=msg_info["id"], format="full").execute()

        headers = msg.get("payload", {}).get("headers", [])
        subject = get_header(headers, "Subject") or "(sem assunto)"
        sender = get_header(headers, "From") or "(desconhecido)"
        body_text = get_body_text(msg.get("payload", {}))

        html = get_body_html(msg.get("payload", {}))
        links = re.findall(r'href=["\']?(https?://[^"\'>\s]+)', html)

        result = ai_check_phishing(client, sender, subject, body_text, links)

        if result and ("SUSPEITO" in result or "PERIGOSO" in result):
            print(f"\n  ⚠️  [{i+1}] {sender[:60]}")
            print(f"     {subject[:60]}")
            print(f"     → {result}")
            threats.append({"id": msg_info["id"], "sender": sender, "subject": subject, "result": result})

        progress_bar(i + 1, total)

    print(f"\n\n--- Verificação completa ---")
    print(f"  Emails analisados: {len(messages)}")
    print(f"  Ameaças detectadas: {len(threats)}")

    if not threats:
        print("  Inbox limpa — nenhuma ameaça detectada!")
        return

    if DRY_RUN:
        return

    # Menu de acção
    print(f"\n{'='*60}")
    print(f"  O QUE QUERES FAZER COM OS {len(threats)} EMAILS SUSPEITOS?")
    print(f"{'='*60}")
    print(f"  1 — Mover TODOS para Spam")
    print(f"  2 — Apagar TODOS permanentemente")
    print(f"  3 — Rever 1 a 1 e decidir email por email")
    print(f"  Q — Ignorar e voltar ao menu")

    action = input("\n  Escolha: ").strip().upper()

    if action == "Q":
        print("Ignorado — os emails ficam na inbox.")
        return

    elif action == "1":
        print(f"\nA mover {len(threats)} emails para Spam...")
        for t in threats:
            move_to_spam(service, t["id"])
            print(f"  🚫 {t['sender'][:50]} → Spam ✓")
        print(f"\n  Feito! {len(threats)} emails movidos para Spam.")

    elif action == "2":
        resp = input(f"\n  ⚠️  Apagar {len(threats)} emails permanentemente? Não é reversível. (sim/n): ").strip().lower()
        if resp != "sim":
            print("Cancelado.")
            return
        print(f"\nA apagar {len(threats)} emails...")
        for t in threats:
            trash_message(service, t["id"])
            print(f"  🗑️  {t['sender'][:50]} → Apagado ✓")
        print(f"\n  Feito! {len(threats)} emails apagados.")

    elif action == "3":
        print(f"\nA rever {len(threats)} emails um a um...\n")
        spam_count = 0
        deleted_count = 0
        kept_count = 0

        for idx, t in enumerate(threats):
            print(f"{'─'*60}")
            print(f"  [{idx+1}/{len(threats)}]")
            print(f"  De:      {t['sender']}")
            print(f"  Assunto: {t['subject']}")
            print(f"  IA diz:  {t['result']}")
            print(f"{'─'*60}")
            print(f"  1 — Mover para Spam")
            print(f"  2 — Apagar")
            print(f"  3 — Manter na inbox (é legítimo)")
            print(f"  Q — Parar aqui")

            choice = input("\n  Decisão: ").strip().upper()

            if choice == "1":
                move_to_spam(service, t["id"])
                print(f"  → Movido para Spam ✓")
                spam_count += 1
            elif choice == "2":
                trash_message(service, t["id"])
                print(f"  → Apagado ✓")
                deleted_count += 1
            elif choice == "3":
                print(f"  → Mantido na inbox")
                kept_count += 1
            elif choice == "Q":
                print("  A parar revisão.")
                break

        print(f"\n--- Revisão completa ---")
        print(f"  Spam: {spam_count} | Apagados: {deleted_count} | Mantidos: {kept_count}")

    else:
        print("Opção inválida — a voltar ao menu.")


# ══════════════════════════════════════════════════════════════════════
# COMANDO 10: RELATÓRIO MENSAL DO EMAIL
# ══════════════════════════════════════════════════════════════════════
def cmd_relatorio(service):
    print("\n" + "=" * 60)
    print("  10 — RELATÓRIO MENSAL DO EMAIL")
    print("  Estatísticas dos últimos 30 dias")
    print("=" * 60)

    month_ago = (datetime.now() - timedelta(days=30)).strftime("%Y/%m/%d")

    print(f"\nA analisar emails desde {month_ago}...")
    messages = fetch_messages(service, f"after:{month_ago}", max_results=1000)
    print(f"Total de emails: {len(messages)}")

    sender_count = Counter()
    label_count = Counter()
    all_labels_map = get_all_label_names(service)

    total = len(messages)
    for i, msg_info in enumerate(messages):
        msg = service.users().messages().get(userId="me", id=msg_info["id"], format="metadata").execute()

        headers = msg.get("payload", {}).get("headers", [])
        sender = extract_sender_email(get_header(headers, "From") or "")
        sender_count[sender] += 1

        for lid in (msg.get("labelIds") or []):
            label_name = all_labels_map.get(lid, lid)
            if label_name in ALL_OUR_LABELS:
                label_count[label_name] += 1

        progress_bar(i + 1, total)

    print(f"\n\n{'='*60}")
    print(f"  📊 RELATÓRIO — últimos 30 dias")
    print(f"{'='*60}")

    print(f"\n  Total de emails: {len(messages)}")
    print(f"  Remetentes únicos: {len(sender_count)}")

    print(f"\n  📬 TOP 15 REMETENTES:")
    for sender, count in sender_count.most_common(15):
        bar = "█" * min(count, 30)
        print(f"    {count:4d} │ {bar} {sender[:50]}")

    if label_count:
        print(f"\n  🏷️ DISTRIBUIÇÃO POR CATEGORIA:")
        for label, count in label_count.most_common():
            bar = "█" * min(count // 2, 30)
            print(f"    {count:4d} │ {bar} {label}")

    # Calcular "tempo poupado" estimado
    spam_count = label_count.get("🚫 Spam", 0)
    promo_count = label_count.get("🛒 Promos & Ofertas", 0)
    newsletter_count = label_count.get("📰 Newsletters", 0)
    cleaned = spam_count + promo_count + newsletter_count
    minutes_saved = cleaned * 0.5  # ~30 segundos por email que não precisaste ler

    print(f"\n  ⏱️ EFICIÊNCIA:")
    print(f"    Emails filtrados automaticamente: {cleaned}")
    print(f"    Tempo estimado poupado: ~{int(minutes_saved)} minutos")

    print(f"\n{'='*60}")


# ══════════════════════════════════════════════════════════════════════
# COMANDO C: LIMPAR LABELS ANTIGOS QUE NÃO USAMOS
# ══════════════════════════════════════════════════════════════════════
def cmd_cleanup_labels(service):
    print("\n" + "=" * 60)
    print("  C — LIMPAR LABELS ANTIGOS QUE NÃO USAMOS")
    print("  Remove labels que não foram criados por nós")
    print("=" * 60)

    # Buscar labels com tipo — "system" = do Google, não se podem apagar
    results = service.users().labels().list(userId="me").execute()
    all_labels_raw = results.get("labels", [])

    # Labels nossos (não apagar)
    protected = set(ALL_OUR_LABELS)

    # Labels que podem ser apagados: só tipo "user" e que não são nossos
    removable = {}
    for lbl in all_labels_raw:
        lid = lbl["id"]
        name = lbl["name"]
        ltype = lbl.get("type", "user")
        if ltype == "system":
            continue
        if name in protected:
            continue
        removable[lid] = name

    if not removable:
        print("\nNenhum label para limpar — tudo organizado!")
        return

    print(f"\nLabels encontrados que NÃO são nossos:\n")
    removable_list = list(removable.items())
    for idx, (lid, name) in enumerate(removable_list):
        print(f"  [{idx+1}] {name}")

    print(f"\n  [A] Apagar TODOS")
    print(f"  [Q] Cancelar")

    choice = input(f"\nQuais apagar? (números separados por vírgula, A para todos, Q para sair): ").strip().upper()

    if choice == "Q":
        print("Cancelado.")
        return

    if choice == "A":
        to_delete = removable_list
    else:
        indices = [int(x.strip()) - 1 for x in choice.split(",") if x.strip().isdigit()]
        to_delete = [removable_list[i] for i in indices if 0 <= i < len(removable_list)]

    if not to_delete:
        print("Nenhum label selecionado.")
        return

    print(f"\nA apagar {len(to_delete)} labels...")
    for lid, name in to_delete:
        try:
            service.users().labels().delete(userId="me", id=lid).execute()
            print(f"  🗑️ {name} — apagado ✓")
        except Exception as e:
            print(f"  ❌ {name} — erro: {e}")

    print(f"\n--- Cleanup completo ---")


# ══════════════════════════════════════════════════════════════════════
# COMANDO R: RESET LABELS — LIMPAR TAGS PARA REANALISAR
# ══════════════════════════════════════════════════════════════════════
def cmd_reset_labels(service, limit=500):
    print("\n" + "=" * 60)
    print("  R — RESET LABELS — LIMPAR TAGS PARA REANALISAR")
    print("  Remove todos os nossos labels dos emails escolhidos")
    print("=" * 60)

    # Todos os labels de utilizador (type=user) — excluir apenas INBOX/STARRED/IMPORTANT que fazem sentido manter
    results = service.users().labels().list(userId="me").execute()
    all_user_label_ids = [
        lbl["id"] for lbl in results.get("labels", [])
        if lbl.get("type") == "user"
    ]

    if not all_user_label_ids:
        print("\nNenhum label de utilizador encontrado. Nada a fazer.")
        return

    all_labels_map = get_all_label_names(service)
    print(f"\nVão ser removidos todos os labels de utilizador ({len(all_user_label_ids)}):")
    for lid in all_user_label_ids:
        print(f"  - {all_labels_map.get(lid, lid)}")

    print(f"\nA buscar emails com labels (limite: {limit})...")
    messages = fetch_messages(service, "has:userlabels -in:spam -in:trash -in:sent -in:drafts", max_results=limit)

    if not messages:
        print("Nenhum email encontrado com labels.")
        return

    # Verificar quais têm mesmo labels de utilizador — paralelo
    all_user_ids_set = set(all_user_label_ids)
    to_reset = []

    def _check_labels(msg_id):
        svc = _thread_service()
        meta = svc.users().messages().get(userId="me", id=msg_id, format="metadata").execute()
        lids = set(meta.get("labelIds") or [])
        remove = list(lids & all_user_ids_set)
        return msg_id, remove

    print(f"A verificar {len(messages)} emails ({PARALLEL_FETCH} workers)...")
    msg_ids_r = [m["id"] for m in messages]
    with ThreadPoolExecutor(max_workers=PARALLEL_FETCH) as pool:
        futs = {pool.submit(_check_labels, mid): mid for mid in msg_ids_r}
        done = 0
        for fut in as_completed(futs):
            done += 1
            progress_bar(done, len(messages))
            try:
                mid, remove = fut.result()
                if remove:
                    to_reset.append((mid, remove))
            except Exception as _fb_err:
                print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")

    if not to_reset:
        print("\nNenhum email com labels de utilizador encontrado.")
        return

    print(f"\nEncontrados {len(to_reset)} emails com labels.")
    confirm = input(f"  Remover todos os labels de {len(to_reset)} emails? (s/N): ").strip().lower()
    if confirm != "s":
        print("Cancelado.")
        return

    if DRY_RUN:
        print(f"  [DRY RUN] {len(to_reset)} emails seriam resetados.")
        return

    done = 0
    errors = 0
    for i, (msg_id, labels_to_remove) in enumerate(to_reset):
        try:
            service.users().messages().modify(
                userId="me", id=msg_id,
                body={"removeLabelIds": labels_to_remove},
            ).execute()
            done += 1
        except Exception as _fb_err:
            print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
            errors += 1
        progress_bar(i + 1, len(to_reset))

    print(f"\n\n--- Reset completo ---")
    print(f"  Labels removidos: {done} emails")
    if errors:
        print(f"  Erros: {errors}")
    print(f"  Podes agora correr os comandos 1 e 2 para reanalisar.")


# ══════════════════════════════════════════════════════════════════════
# HELPER: PEDIR LIMITE DE EMAILS
# ══════════════════════════════════════════════════════════════════════
def ask_limit(default=500):
    """Pergunta quantos emails analisar. Enter = usa o default."""
    print(f"\n  Quantos emails analisar? (Enter = {default}, ou escreve um número)")
    raw = input("  > ").strip()
    if not raw:
        print(f"  Usando: {default} emails")
        return default
    try:
        val = int(raw)
        if val <= 0:
            raise ValueError
        print(f"  Usando: {val} emails")
        return val
    except ValueError:
        print(f"  Valor inválido, usando: {default} emails")
        return default


# ══════════════════════════════════════════════════════════════════════
# COMANDO U: UNDO — REVERTER ACÇÕES
# ══════════════════════════════════════════════════════════════════════
def cmd_undo(service):
    print("\n" + "=" * 60)
    print("  U — UNDO — REVERTER ACÇÕES")
    print("  Reverte o que foi feito em sessões anteriores")
    print("=" * 60)

    load_action_log()

    if not _action_log:
        print("\nNenhuma acção registada para reverter.")
        return

    print(f"\nSessões recentes (mais recente primeiro):\n")
    sessions = list(reversed(_action_log))
    for idx, s in enumerate(sessions[:15]):
        n = len(s["actions"])
        print(f"  [{idx+1:2d}] {s['ts']}  {s['name']}  ({n} acções)")

    print(f"\n  Q — Cancelar")
    choice = input("\n  Qual sessão reverter? (número): ").strip().upper()

    if choice == "Q":
        print("Cancelado.")
        return

    if not choice.isdigit() or int(choice) < 1 or int(choice) > len(sessions[:15]):
        print("Opção inválida.")
        return

    session = sessions[int(choice) - 1]
    actions = session["actions"]

    print(f"\nSessão: {session['ts']} — {session['name']}")
    print(f"Acções a reverter: {len(actions)}\n")

    action_labels = {"spam": "🚫 Spam", "archive": "📦 Arquivo", "label": "🏷️ Label", "star": "⭐ Estrela", "trash": "🗑️ Apagado"}
    for a in actions:
        label = action_labels.get(a["action"], a["action"])
        print(f"  {label}  {a['sender'][:45]}  —  {a['subject'][:40]}")

    print(f"\n  S — Reverter TODAS as {len(actions)} acções")
    print(f"  Q — Cancelar")
    confirm = input("\n  Confirmar? ").strip().upper()

    if confirm != "S":
        print("Cancelado.")
        return

    reverted = 0
    errors = 0
    for a in actions:
        try:
            mid = a["msg_id"]
            act = a["action"]
            if act == "spam":
                # Tirar de spam, voltar para inbox
                service.users().messages().modify(
                    userId="me", id=mid,
                    body={"removeLabelIds": ["SPAM"], "addLabelIds": ["INBOX"]},
                ).execute()
            elif act == "archive":
                # Devolver à inbox
                service.users().messages().modify(
                    userId="me", id=mid,
                    body={"addLabelIds": ["INBOX"]},
                ).execute()
            elif act == "label":
                # Remover o label aplicado
                service.users().messages().modify(
                    userId="me", id=mid,
                    body={"removeLabelIds": [a["label_id"]]},
                ).execute()
            elif act == "star":
                service.users().messages().modify(
                    userId="me", id=mid,
                    body={"removeLabelIds": ["STARRED"]},
                ).execute()
            elif act == "trash":
                service.users().messages().untrash(userId="me", id=mid).execute()
            reverted += 1
        except Exception as e:
            errors += 1
            print(f"  ⚠️  Erro ao reverter {a['sender'][:40]}: {e}")

    # Remover sessão do log
    _action_log.remove(session)
    save_action_log()

    print(f"\n--- Undo completo ---")
    print(f"  Revertidas: {reverted} acções" + (f" | Erros: {errors}" if errors else ""))


# ══════════════════════════════════════════════════════════════════════
# COMANDO G: WORK TRACKER — AGRUPAR EMAILS DE TRABALHO POR CLIENTE
# ══════════════════════════════════════════════════════════════════════
import sqlite3

WORKS_DB_FILE = Path(__file__).parent / "works.db"

def init_works_db():
    conn = sqlite3.connect(WORKS_DB_FILE)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS works (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_name TEXT,
            client_email TEXT,
            title TEXT,
            status TEXT DEFAULT 'em curso',
            profession_context TEXT,
            created_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS work_emails (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            work_id INTEGER,
            msg_id TEXT,
            role TEXT,
            subject TEXT,
            date TEXT,
            FOREIGN KEY (work_id) REFERENCES works(id)
        )
    """)
    conn.commit()
    return conn

def ai_detect_work_emails(client, emails_by_contact, profession):
    """Dado um dict {email: [{subject, body, date, msg_id}]}, detecta grupos relacionados."""
    results = []
    for contact_email, msgs in emails_by_contact.items():
        if len(msgs) < 1:
            continue
        msgs_text = "\n".join([
            f"- [{m['date']}] Assunto: {m['subject']}\n  Conteúdo: {m['body'][:300]}"
            for m in msgs[:10]
        ])
        prompt = f"""Analisa estes emails do mesmo contacto ({contact_email}) e determina:
1. Estão relacionados com trabalho/serviço de {profession}?
2. Se sim, qual é o assunto geral do trabalho? (máx 8 palavras)
3. Qual o estado actual? (proposta / em negociação / confirmado / concluído / faturado / pago / cancelado)
4. Que papel tem cada email? (inquérito / proposta / confirmação / fatura / pagamento / follow-up / outro)

Emails:
{msgs_text}

Responde APENAS em JSON com este formato exacto (sem markdown):
{{"relacionado": true/false, "titulo": "...", "estado": "...", "emails": [{{"msg_id": "...", "role": "..."}}]}}
Se não está relacionado com trabalho, responde: {{"relacionado": false}}"""

        try:
            response = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=400, temperature=0,
            )
            raw = response.choices[0].message.content.strip()
            data = _json.loads(raw)
            if data.get("relacionado"):
                results.append({
                    "contact_email": contact_email,
                    "contact_name": msgs[0].get("sender_name", contact_email),
                    "titulo": data.get("titulo", "Trabalho"),
                    "estado": data.get("estado", "em curso"),
                    "emails": data.get("emails", []),
                    "all_msgs": {m["msg_id"]: m for m in msgs},
                })
        except Exception as _fb_err:
            print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")
    return results

def cmd_work_tracker(service):
    """Analisa emails com labels de prioridade e agrupa trabalhos por cliente."""
    print("\n╔═══════════════════════════════════════════════════════════╗")
    print("║  G — WORK TRACKER                                         ║")
    print("╚═══════════════════════════════════════════════════════════╝")

    cfg = load_user_config()
    if not cfg.get("name"):
        print("\n  ⚠️  Perfil não configurado. Corre o Setup (S) primeiro.")
        return

    client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY", ""))
    profession = cfg.get("profession", "profissional")
    conn = init_works_db()

    # ── Mostrar works existentes ──────────────────────────────────────
    existing = conn.execute("SELECT id, client_name, title, status, created_at FROM works ORDER BY created_at DESC").fetchall()
    if existing:
        print(f"\n  📋 Works registados ({len(existing)}):\n")
        for w in existing:
            print(f"  [{w[0]}] {w[1]} — {w[2]}")
            print(f"        Estado: {w[3]} | Criado: {w[4][:10]}")
        print()

    # ── Buscar emails com labels de prioridade ────────────────────────
    all_labels = {l["name"]: l["id"] for l in service.users().labels().list(userId="me").execute().get("labels", [])}
    candidate_label_ids = [lid for name, lid in all_labels.items()
                           if any(x in name for x in ["Needs Reply", "Needs Action", "FYI Only", "Trabalho", "Freelance"])]

    print(f"  A recolher emails de trabalho...")
    seen = {}
    for lid in candidate_label_ids:
        for m in fetch_messages(service, None, max_results=100, label_ids=[lid]):
            seen[m["id"]] = m
    msg_ids = list(seen.keys())[:200]

    if not msg_ids:
        print("  Nenhum email com labels encontrado. Corre os comandos 1 e 2 primeiro.")
        conn.close()
        return

    print(f"  {len(msg_ids)} emails encontrados. A fazer fetch...")

    # ── Fetch paralelo ────────────────────────────────────────────────
    emails_by_contact = {}
    done = 0

    def _fetch_work_email(mid):
        svc = _thread_service()
        msg = svc.users().messages().get(userId="me", id=mid, format="full").execute()
        headers = msg.get("payload", {}).get("headers", [])
        sender = get_header(headers, "From") or ""
        subject = get_header(headers, "Subject") or "(sem assunto)"
        body = get_body_text(msg.get("payload", {}))
        date = datetime.fromtimestamp(int(msg.get("internalDate", 0)) / 1000).strftime("%Y-%m-%d")
        domain = extract_sender_domain(sender)
        # Extrair nome do sender
        name_match = re.match(r'^"?([^"<]+)"?\s*<', sender)
        sender_name = name_match.group(1).strip() if name_match else sender
        email_match = re.search(r'<([^>]+)>', sender)
        sender_email = email_match.group(1).lower() if email_match else sender.lower()
        return sender_email, sender_name, domain, subject, body, date, mid

    with ThreadPoolExecutor(max_workers=PARALLEL_FETCH) as pool:
        futs = {pool.submit(_fetch_work_email, mid): mid for mid in msg_ids}
        for fut in as_completed(futs):
            done += 1
            progress_bar(done, len(msg_ids))
            try:
                sender_email, sender_name, domain, subject, body, date, mid = fut.result()
                if is_trusted_domain(sender_email):
                    continue  # Ignorar sistemas automáticos
                if sender_email not in emails_by_contact:
                    emails_by_contact[sender_email] = []
                emails_by_contact[sender_email].append({
                    "msg_id": mid, "sender_name": sender_name,
                    "subject": subject, "body": body, "date": date,
                })
            except Exception as _fb_err:
                print(f"  ⚠️  FALLBACK — PODE TER ACONTECIDO UM ERRO AQUI: {_fb_err}")

    # Filtrar contactos com pelo menos 1 email
    emails_by_contact = {k: v for k, v in emails_by_contact.items() if v}
    print(f"\n  {len(emails_by_contact)} contactos únicos. A analisar com IA...")

    # ── AI: detectar grupos de trabalho ──────────────────────────────
    work_groups = ai_detect_work_emails(client, emails_by_contact, profession)
    print(f"  {len(work_groups)} potenciais works detectados.\n")

    if not work_groups:
        print("  Nenhum work detectado nos emails actuais.")
        conn.close()
        return

    # ── Confirmação one-by-one ────────────────────────────────────────
    saved = 0
    for wg in work_groups:
        # Verificar se já existe
        existing_work = conn.execute(
            "SELECT id FROM works WHERE client_email=? AND title=?",
            (wg["contact_email"], wg["titulo"])
        ).fetchone()
        if existing_work:
            print(f"  ↩️  Já registado: {wg['titulo']} ({wg['contact_email']})")
            continue

        print(f"\n  ┌─────────────────────────────────────────────────")
        print(f"  │ Cliente : {wg['contact_name']} <{wg['contact_email']}>")
        print(f"  │ Trabalho: {wg['titulo']}")
        print(f"  │ Estado  : {wg['estado']}")
        print(f"  │ Emails  : {len(wg['emails'])} relacionados")
        for e in wg["emails"][:5]:
            msg_data = wg["all_msgs"].get(e.get("msg_id", ""), {})
            print(f"  │   [{e.get('role','?')}] {msg_data.get('subject', '')[:50]}")
        print(f"  └─────────────────────────────────────────────────")

        ans = input("  Guardar este work? [s/N/q]: ").strip().lower()
        if ans == "q":
            break
        if ans != "s":
            continue

        # Guardar no SQLite
        cur = conn.execute(
            "INSERT INTO works (client_name, client_email, title, status, profession_context, created_at) VALUES (?,?,?,?,?,?)",
            (wg["contact_name"], wg["contact_email"], wg["titulo"], wg["estado"], profession, datetime.now().strftime("%Y-%m-%d %H:%M"))
        )
        work_id = cur.lastrowid
        for e in wg["emails"]:
            msg_data = wg["all_msgs"].get(e.get("msg_id", ""), {})
            conn.execute(
                "INSERT INTO work_emails (work_id, msg_id, role, subject, date) VALUES (?,?,?,?,?)",
                (work_id, e.get("msg_id",""), e.get("role","outro"), msg_data.get("subject",""), msg_data.get("date",""))
            )
        conn.commit()
        saved += 1
        print(f"  ✅ Guardado!")

    conn.close()
    print(f"\n--- Work Tracker completo ---")
    print(f"  Works guardados: {saved}")


# ══════════════════════════════════════════════════════════════════════
# COMANDO S: SETUP & ONBOARDING — CONFIGURAÇÃO INICIAL
# ══════════════════════════════════════════════════════════════════════
def cmd_setup():
    """Guia o utilizador por toda a configuração inicial."""
    print("\n" + "=" * 60)
    print("  S — SETUP & ONBOARDING")
    print("  Configuração inicial — segue os passos abaixo")
    print("=" * 60)

    all_ok = True

    # ── PASSO 0: Perfil do utilizador ─────────────────────────────────
    print("\n  PASSO 0/3 — O teu perfil (para personalizar a IA)")
    print("  " + "─" * 50)

    cfg = load_user_config()
    current_name = cfg.get("name", "")
    current_profession = cfg.get("profession", "")

    if current_name:
        print(f"  Perfil actual: {current_name} | {current_profession}")
        change = input("  Actualizar perfil? [s/N]: ").strip().lower()
        if change != "s":
            print("  ✓ Perfil mantido.")
        else:
            current_name = ""  # forçar re-entrada

    if not current_name:
        name = input("  O teu nome completo (ex: João Silva): ").strip()
        aliases = input("  Como te chamam / alcunhas (ex: Joca, DJ João) — opcional: ").strip()
        profession = input("  A tua profissão / contexto (ex: DJ freelancer, Advogado, Designer): ").strip()
        if name:
            save_user_config({"name": name, "aliases": aliases, "profession": profession})
            print(f"  ✓ Perfil guardado: {name} | {profession}")
        else:
            print("  ⚠️  Nome em branco — perfil não guardado. A IA vai usar termos genéricos.")

    # ── PASSO 0b: Estilo de escrita ───────────────────────────────────
    print("\n  PASSO 0b/3 — O teu estilo de escrita por email")
    print("  " + "─" * 50)

    cfg = load_user_config()
    current_style = cfg.get("writing_style_tags", [])

    if current_style:
        print(f"  Estilo actual: {', '.join(current_style)}")
        change_style = input("  Actualizar estilo? [s/N]: ").strip().lower()
        if change_style != "s":
            print("  ✓ Estilo mantido.")
        else:
            current_style = []

    if not current_style:
        print("""
  Como costumas escrever emails? (podes escolher vários)

  1 — Formal e profissional  (Ex: "Exmo. Sr., venho por este meio...")
  2 — Descontraído e directo (Ex: "Olá! Claro, sem problema...")
  3 — Curto e objectivo      (Ex: "Sim. Amanhã às 18h serve?")
  4 — Com emojis ocasionais  (Ex: "Obrigado! Fico à espera 🙏")
""")
        choices_raw = input("  Escreve os números separados por vírgula (ex: 2,3): ").strip()
        style_map = {
            "1": "formal e profissional",
            "2": "descontraído e directo",
            "3": "curto e objectivo",
            "4": "com emojis ocasionais",
        }
        chosen_tags = [style_map[c.strip()] for c in choices_raw.split(",") if c.strip() in style_map]

        # Template de email para análise de estilo
        print("""
  Opcional: cola um email que tenhas enviado para o AI aprender o teu estilo.
  (Enter em branco para saltar — podes colar várias linhas, termina com uma linha só com "FIM")
""")
        template_lines = []
        while True:
            line = input()
            if line.strip().upper() == "FIM" or line.strip() == "":
                break
            template_lines.append(line)
        template_text = "\n".join(template_lines).strip()

        style_notes = ""
        if template_text and len(template_text) > 50:
            openai_key = os.environ.get("OPENAI_API_KEY", "")
            if openai_key:
                print("  A analisar o teu estilo de escrita com IA...")
                tmp_client = OpenAI(api_key=openai_key)
                style_data = ai_analyze_writing_style(tmp_client, template_text)
                if style_data:
                    style_notes = style_data.get("notas", "")
                    auto_tags = style_data.get("caracteristicas", [])
                    expressoes = style_data.get("expressoes_tipicas", [])
                    print(f"  ✓ Estilo detectado: {style_data.get('tom','?')} | {style_data.get('comprimento','?')}")
                    if expressoes:
                        print(f"  Expressões típicas: {', '.join(expressoes[:4])}")
                    # Fundir tags escolhidas + tags detectadas
                    chosen_tags = list(set(chosen_tags + auto_tags[:3]))
            else:
                print("  ⚠️  OpenAI não configurada — template não analisado agora. Corre Setup novamente depois.")

        # Guardar tudo no config
        updated_cfg = load_user_config()
        updated_cfg["writing_style_tags"] = chosen_tags
        if style_notes:
            updated_cfg["writing_style_notes"] = style_notes
        save_user_config(updated_cfg)
        print(f"  ✓ Estilo guardado: {', '.join(chosen_tags) if chosen_tags else 'genérico'}")

    # ── PASSO 1: Credenciais Google OAuth ────────────────────────────
    print("\n  PASSO 1/3 — Credenciais do Google (Gmail API)")
    print("  " + "─" * 50)

    if CREDENTIALS_FILE.exists():
        print(f"  ✓ Credenciais encontradas: {CREDENTIALS_FILE}")
    else:
        all_ok = False
        print("  ✗ Ficheiro credentials.json não encontrado!")
        print("""
  Como criar:
  1. Vai a https://console.cloud.google.com
  2. Cria um projecto novo (ex: "Gmail Cleanup")
  3. Menu: Google Auth Platform → Branding
     - Preenche Nome do app e email de suporte → Avançar até ao fim
  4. Menu: Google Auth Platform → Público-alvo
     - Adiciona o teu email como "Utilizador de teste"
  5. Menu: Google Auth Platform → Clientes
     - "+ Criar cliente" → "App para computador" → Criar
     - Faz Download do JSON
  6. Copia o JSON para esta pasta com o nome credentials.json:""")
        print(f"     {CREDENTIALS_FILE}\n")

        path_input = input("  Ou cola aqui o caminho do ficheiro JSON (Enter para saltar): ").strip().strip('"')
        if path_input and Path(path_input).exists():
            import shutil
            shutil.copy(path_input, CREDENTIALS_FILE)
            print(f"  ✓ Copiado para {CREDENTIALS_FILE}")
            all_ok = True
        else:
            print("  ⚠️  Continua sem credenciais — volta ao Setup quando tiveres o ficheiro.")

    # ── PASSO 2: OpenAI API Key ───────────────────────────────────────
    print("\n  PASSO 2/3 — OpenAI API Key (para análise inteligente)")
    print("  " + "─" * 50)

    openai_key = os.environ.get("OPENAI_API_KEY", "")
    if openai_key and openai_key.startswith("sk-"):
        print(f"  ✓ OPENAI_API_KEY encontrada: sk-...{openai_key[-6:]}")
    else:
        all_ok = False
        print("  ✗ OPENAI_API_KEY não encontrada nas variáveis de ambiente!")
        print("""
  Como obter:
  1. Vai a https://platform.openai.com/api-keys
  2. Cria uma nova key → copia
  3. Cola abaixo (começa com sk-)
""")
        key_input = input("  Cola a tua OpenAI API Key aqui (Enter para saltar): ").strip()
        if key_input.startswith("sk-"):
            # Guardar na variável de ambiente permanentemente (Windows)
            os.system(f'setx OPENAI_API_KEY "{key_input}"')
            os.environ["OPENAI_API_KEY"] = key_input
            print("  ✓ OPENAI_API_KEY guardada! (reinicia o terminal para activar em futuras sessões)")
            all_ok = True
        else:
            print("  ⚠️  Key inválida ou saltada — os comandos de IA não vão funcionar.")

    # ── PASSO 3: Autenticação Gmail ───────────────────────────────────
    print("\n  PASSO 3/3 — Autenticação com o Gmail")
    print("  " + "─" * 50)

    if TOKEN_FILE.exists():
        print(f"  ✓ Já autenticado (token encontrado)")
    elif CREDENTIALS_FILE.exists():
        print("  A abrir o browser para autorizar acesso ao Gmail...")
        print("  (Se aparecer 'Esta app não foi verificada', clica em Avançar)")
        try:
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
            creds = flow.run_local_server(port=0)
            with open(TOKEN_FILE, "w") as f:
                f.write(creds.to_json())
            print("  ✓ Autenticado com sucesso!")
        except Exception as e:
            print(f"  ✗ Erro na autenticação: {e}")
            all_ok = False
    else:
        print("  ✗ Sem credenciais para autenticar — completa o Passo 1 primeiro.")
        all_ok = False

    # ── RESULTADO ─────────────────────────────────────────────────────
    print("\n" + "=" * 60)
    if all_ok:
        print("  ✅ SETUP COMPLETO — tudo configurado!")
        print("  Podes agora usar todos os comandos do menu.")
    else:
        print("  ⚠️  Setup incompleto — alguns passos precisam de atenção.")
        print("  Corre o Setup novamente quando tiveres os dados em falta.")
    print("=" * 60)


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════
def main():
    print("╔═══════════════════════════════════════════════════════════╗")
    print("║          GMAIL CLEANUP — CHIMOCO Edition v2               ║")
    print("║     Organiza • Prioriza • Responde • Limpa                ║")
    print("╚═══════════════════════════════════════════════════════════╝")

    if DRY_RUN:
        print("\n⚠️  MODO DRY RUN — nenhum email será tocado!\n")

    # Verificar setup na primeira vez
    if not CREDENTIALS_FILE.exists() or not TOKEN_FILE.exists():
        print("\n⚠️  Parece que é a primeira vez que usas este script!")
        print("   Credenciais ou autenticação em falta.")
        resp = input("   Correr o Setup agora? (s/n): ").strip().lower()
        if resp == "s":
            cmd_setup()
        if not CREDENTIALS_FILE.exists():
            print("\nSem credenciais — não é possível continuar. Corre o Setup primeiro (S).")
            return

    if not DRY_RUN:
        print("\n🔴 MODO LIVE — emails serão organizados!")
        resp = input("   Continuar? (s/n): ").strip().lower()
        if resp != "s":
            print("Cancelado.")
            return

    print("\nA autenticar com Gmail...")
    service = authenticate()
    print("Autenticado ✓")

    while True:
        print("\n╔═══════════════════════════════════════════════════════════╗")
        print("║  O QUE QUERES FAZER?                                      ║")
        print("╠═══════════════════════════════════════════════════════════╣")
        print("║                                                            ║")
        print("║  ORGANIZAÇÃO BASE                                          ║")
        print("║  1  — Organizar emails em categorias coloridas             ║")
        print("║  2  — Classificar prioridade (Reply / Action / FYI)        ║")
        print("║                                                            ║")
        print("║  ACÇÕES INTELIGENTES                                       ║")
        print("║  3  — Gerar rascunhos de resposta automática               ║")
        print("║  4  — Encontrar newsletters para cancelar subscrição       ║")
        print("║  5  — Resumo semanal de newsletters (Digest)               ║")
        print("║  6  — Marcar contactos VIP com estrela automática          ║")
        print("║  G  — Work Tracker (agrupar emails de trabalho)            ║")
        print("║                                                            ║")
        print("║  LIMPEZA & MANUTENÇÃO                                      ║")
        print("║  7  — Arquivar emails informativos antigos (+3 meses)      ║")
        print("║  8  — Detectar e limpar emails duplicados                  ║")
        print("║  9  — Verificar emails suspeitos (Phishing / Scam)         ║")
        print("║  10 — Relatório mensal do email                            ║")
        print("║  C  — Limpar labels antigos que não usamos                 ║")
        print("║                                                            ║")
        print("║  COMBOS                                                    ║")
        print("║  A  — Correr tudo (Organizar → Prioridade → Respostas)     ║")
        print("║                                                            ║")
        print("║  CONFIGURAÇÃO                                              ║")
        print("║  R  — Reset labels (limpar tags para reanalisar)           ║")
        print("║  S  — Setup & Onboarding (configuração inicial)            ║")
        print("║  U  — Undo — Reverter acções de sessões anteriores         ║")
        print("║  Q  — Sair                                                 ║")
        print("║                                                            ║")
        print("╚═══════════════════════════════════════════════════════════╝")

        choice = input("\n  Escolha: ").strip().upper()

        if choice == "S":
            cmd_setup()
        elif choice == "U":
            cmd_undo(service)
        elif choice == "1":
            limit = ask_limit(500)
            cmd_organizar(service, limit)
        elif choice == "2":
            limit = ask_limit(500)
            cmd_prioridade(service, limit)
        elif choice == "3":
            limit = ask_limit(50)
            cmd_auto_reply(service, limit)
        elif choice == "4":
            limit = ask_limit(500)
            cmd_unsubscribe(service, limit)
        elif choice == "5":
            cmd_digest(service)
        elif choice == "6":
            limit = ask_limit(500)
            cmd_vip_stars(service, limit)
        elif choice == "7":
            limit = ask_limit(500)
            cmd_expirar(service, limit)
        elif choice == "8":
            limit = ask_limit(500)
            cmd_duplicados(service, limit)
        elif choice == "9":
            limit = ask_limit(200)
            cmd_phishing(service, limit)
        elif choice == "10":
            cmd_relatorio(service)
        elif choice == "C":
            cmd_cleanup_labels(service)
        elif choice == "G":
            cmd_work_tracker(service)
        elif choice == "R":
            limit = ask_limit(500)
            cmd_reset_labels(service, limit)
        elif choice == "A":
            limit = ask_limit(500)
            cmd_organizar(service, limit)
            cmd_prioridade(service, limit)
            cmd_auto_reply(service, 50)
        elif choice == "Q":
            print("\nAté à próxima, brada! ✨")
            break
        else:
            print("Opção inválida.")

        input("\n  ↩️  Enter para voltar ao menu...")


if __name__ == "__main__":
    main()
