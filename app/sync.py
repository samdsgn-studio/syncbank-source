#!/usr/bin/env python3
import os, json, time, logging, datetime, decimal, pathlib, re, requests, schedule, csv, calendar
import licence as _licence

# Actual Budget — optional dependency
try:
    from actual import Actual
    from actual.queries import create_transaction, get_accounts, get_or_create_account, get_transactions, reconcile_transaction
    ACTUAL_AVAILABLE = True
except ImportError:
    ACTUAL_AVAILABLE = False

# Google Sheets — optional dependency
try:
    from sheets_sync import sheets_enabled, sheets_upsert_transaction
    SHEETS_AVAILABLE = True
except ImportError:
    SHEETS_AVAILABLE = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

def _opt_env(env, name, default=""):
    return str(env.get(name, default)).strip()

def load_runtime_config(env=None):
    env = os.environ if env is None else env

    try:
        sync_hours = int(_opt_env(env, "SYNC_INTERVAL_HOURS", "6") or "6")
    except ValueError as exc:
        raise RuntimeError("SYNC_INTERVAL_HOURS must be a whole number.") from exc
    if sync_hours < 1:
        raise RuntimeError("SYNC_INTERVAL_HOURS must be at least 1.")

    try:
        initial_days = int(_opt_env(env, "INITIAL_SYNC_DAYS", "30") or "30")
    except ValueError:
        initial_days = 30

    sync_daily_time_raw = _opt_env(env, "SYNC_DAILY_TIME", "")
    sync_daily_time = ""
    if sync_daily_time_raw:
        time_match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", sync_daily_time_raw)
        if not time_match:
            raise RuntimeError("SYNC_DAILY_TIME must use HH:MM format.")
        daily_hour = int(time_match.group(1))
        daily_minute = int(time_match.group(2))
        if daily_hour < 0 or daily_hour > 23 or daily_minute < 0 or daily_minute > 59:
            raise RuntimeError("SYNC_DAILY_TIME must be a valid time between 00:00 and 23:59.")
        sync_daily_time = f"{daily_hour:02d}:{daily_minute:02d}"

    eb_app_id = _opt_env(env, "EB_APPLICATION_ID")
    if not eb_app_id:
        raise RuntimeError(
            "Missing required environment variable: EB_APPLICATION_ID. "
            "The running sync container does not have it yet. "
            "Apply configuration changes and restart sync."
        )

    # Actual Budget — all four must be set for it to be enabled
    actual_url = _opt_env(env, "ACTUAL_URL")
    actual_password = _opt_env(env, "ACTUAL_PASSWORD")
    actual_sync_id = _opt_env(env, "ACTUAL_SYNC_ID")
    actual_account = _opt_env(env, "ACTUAL_ACCOUNT")
    actual_enabled = bool(actual_url and actual_password and actual_sync_id and actual_account)

    return {
        "ACTUAL_URL": actual_url,
        "ACTUAL_PASSWORD": actual_password,
        "ACTUAL_SYNC_ID": actual_sync_id,
        "ACTUAL_ACCOUNT": actual_account,
        "ACTUAL_ENABLED": actual_enabled and ACTUAL_AVAILABLE,
        "EB_APPLICATION_ID": eb_app_id,
        "SYNC_HOURS": sync_hours,
        "SYNC_DAILY_TIME": sync_daily_time,
        "INITIAL_SYNC_DAYS": initial_days,
    }


RUNTIME_CONFIG  = load_runtime_config()
ACTUAL_URL      = RUNTIME_CONFIG["ACTUAL_URL"]
ACTUAL_PASSWORD = RUNTIME_CONFIG["ACTUAL_PASSWORD"]
ACTUAL_SYNC_ID  = RUNTIME_CONFIG["ACTUAL_SYNC_ID"]
ACTUAL_ACCOUNT  = RUNTIME_CONFIG["ACTUAL_ACCOUNT"]
ACTUAL_ENABLED  = RUNTIME_CONFIG["ACTUAL_ENABLED"]
EB_APP_ID       = RUNTIME_CONFIG["EB_APPLICATION_ID"]
SYNC_HOURS      = RUNTIME_CONFIG["SYNC_HOURS"]
SYNC_DAILY_TIME = RUNTIME_CONFIG["SYNC_DAILY_TIME"]
INITIAL_SYNC_DAYS = RUNTIME_CONFIG["INITIAL_SYNC_DAYS"]
CURRENT_ACTUAL_SYNC_ID = ACTUAL_SYNC_ID
STATE_FILE      = "/data/state.json"
EB_API          = "https://api.enablebanking.com"
NOTION_API      = "https://api.notion.com/v1"
NOTION_API_KEY  = os.environ.get("NOTION_API_KEY", "")
NOTION_DATABASE_ID = os.environ.get("NOTION_DATABASE_ID", "")
NOTION_VERSION  = os.environ.get("NOTION_VERSION", "2022-06-28")
NOTION_PROP_TITLE = os.environ.get("NOTION_PROP_TITLE", "Transaction")
NOTION_PROP_EXTERNAL_ID = os.environ.get("NOTION_PROP_EXTERNAL_ID", "")
NOTION_PROP_DATE = os.environ.get("NOTION_PROP_DATE", "Date")
NOTION_PROP_AMOUNT = os.environ.get("NOTION_PROP_AMOUNT", "Amount")
NOTION_PROP_PAYEE = os.environ.get("NOTION_PROP_PAYEE", "")
NOTION_PROP_NOTES = os.environ.get("NOTION_PROP_NOTES", "Notes")
NOTION_PROP_STATUS = os.environ.get("NOTION_PROP_STATUS", "")
NOTION_PROP_ACCOUNT = os.environ.get("NOTION_PROP_ACCOUNT", "Account")
NOTION_PROP_ACCOUNT_TYPE = os.environ.get("NOTION_PROP_ACCOUNT_TYPE", "select").lower()
NOTION_PROP_CLEARED = os.environ.get("NOTION_PROP_CLEARED", "")
NOTION_PROP_ENTRY_REF = os.environ.get("NOTION_PROP_ENTRY_REF", "Transaction-ID")
NOTION_PROP_CURRENCY = os.environ.get("NOTION_PROP_CURRENCY", "Currency")
NOTION_NOTES_FROM = os.environ.get("NOTION_NOTES_FROM", "notes").lower()
AIRTABLE_API     = "https://api.airtable.com/v0"
AIRTABLE_ACCESS_TOKEN = os.environ.get("AIRTABLE_ACCESS_TOKEN", "").strip()
AIRTABLE_BASE_ID = os.environ.get("AIRTABLE_BASE_ID", "").strip()
AIRTABLE_TABLE_ID = os.environ.get("AIRTABLE_TABLE_ID", "").strip()
AIRTABLE_FIELD_TITLE = os.environ.get("AIRTABLE_FIELD_TITLE", "").strip()
AIRTABLE_FIELD_AMOUNT = os.environ.get("AIRTABLE_FIELD_AMOUNT", "").strip()
AIRTABLE_FIELD_DATE = os.environ.get("AIRTABLE_FIELD_DATE", "").strip()
AIRTABLE_FIELD_ACCOUNT = os.environ.get("AIRTABLE_FIELD_ACCOUNT", "").strip()
AIRTABLE_FIELD_CURRENCY = os.environ.get("AIRTABLE_FIELD_CURRENCY", "").strip()
AIRTABLE_FIELD_PAYEE = os.environ.get("AIRTABLE_FIELD_PAYEE", "").strip()
AIRTABLE_FIELD_NOTES = os.environ.get("AIRTABLE_FIELD_NOTES", "").strip()
AIRTABLE_FIELD_STATUS = os.environ.get("AIRTABLE_FIELD_STATUS", "").strip()
AIRTABLE_FIELD_CLEARED = os.environ.get("AIRTABLE_FIELD_CLEARED", "").strip()
AIRTABLE_FIELD_ENTRY_REF = os.environ.get("AIRTABLE_FIELD_ENTRY_REF", "").strip()
try:
    NOTION_BANK_ACCOUNT_MAP = json.loads(os.environ.get("NOTION_BANK_ACCOUNT_MAP", "{}"))
except json.JSONDecodeError:
    log.warning("Invalid NOTION_BANK_ACCOUNT_MAP JSON; relation mapping disabled for this run")
    NOTION_BANK_ACCOUNT_MAP = {}
NOTIFY_EMAIL    = os.environ.get("NOTIFY_EMAIL", "")
SMTP_USER       = os.environ.get("SMTP_USER", "")
SMTP_PASS       = os.environ.get("SMTP_PASSWORD", os.environ.get("SMTP_PASS", ""))
SHEETS_ENABLED  = SHEETS_AVAILABLE and sheets_enabled() if SHEETS_AVAILABLE else False
CSV_FILE        = os.environ.get("CSV_FILE", "")
CSV_FORMAT      = os.environ.get("CSV_FORMAT", "standard").strip().lower() or "standard"
_AIRTABLE_SCHEMA_CACHE = None
_AIRTABLE_MAPPING_CACHE = None
_AIRTABLE_EXISTING_REFS = None
_AIRTABLE_OPTIONAL_WARNINGS = set()
_NOTION_SCHEMA_CACHE = None
SYNCBANK_CONFIG_DIR = pathlib.Path(os.environ.get("SYNCBANK_CONFIG_DIR", "/syncbank-config"))
SYNCBANK_CONFIG_FILE = SYNCBANK_CONFIG_DIR / "config.json"
SYNCBANK_DRAFT_FILE = SYNCBANK_CONFIG_DIR / ".setup-wizard.json"
SYNCBANK_UI_DRAFT_FILE = SYNCBANK_CONFIG_DIR / ".wizard-ui-draft.json"

# Account name for destinations (Notion account column, Sheets account column).
# Prefer explicit BANK_LABEL so destination-facing labels can differ from Actual account names.
BANK_LABEL      = os.environ.get("BANK_LABEL", "").strip()
ACCOUNT_NAME    = BANK_LABEL or ACTUAL_ACCOUNT or "Bank"
LEGACY_ACCOUNT_NAME = ACTUAL_ACCOUNT or BANK_LABEL or "Bank"

# Optional: comma-separated list of your own name(s) as they appear in bank transfers.
ACCOUNT_HOLDER_NAME = os.environ.get("ACCOUNT_HOLDER_NAME", "")
OWN_NAMES = {n.strip().lower() for n in ACCOUNT_HOLDER_NAME.split(",") if n.strip()}

def _notion_map_lookup_page_id(name: str) -> str:
    candidate = str(name or "").strip()
    if not candidate:
        return ""
    page_id = str(NOTION_BANK_ACCOUNT_MAP.get(candidate, "")).strip()
    if page_id:
        return page_id
    lowered = candidate.lower()
    for key, value in NOTION_BANK_ACCOUNT_MAP.items():
        if str(key or "").strip().lower() == lowered:
            resolved = str(value or "").strip()
            if resolved:
                return resolved
    return ""


def notion_bank_account_map_page_id(account_name: str | None = None) -> str:
    candidates = [str(account_name or "").strip(), ACCOUNT_NAME]
    if LEGACY_ACCOUNT_NAME and LEGACY_ACCOUNT_NAME != ACCOUNT_NAME:
        candidates.append(LEGACY_ACCOUNT_NAME)
    for name in candidates:
        page_id = _notion_map_lookup_page_id(name)
        if page_id:
            return page_id
    return ""


def _account_aliases() -> set[str]:
    aliases = {
        str(ACCOUNT_NAME or "").strip().lower(),
        str(LEGACY_ACCOUNT_NAME or "").strip().lower(),
    }
    return {a for a in aliases if a}


def _account_name_matches(raw_value: str) -> bool:
    value = str(raw_value or "").strip().lower()
    if not value:
        return False
    return value in _account_aliases()


def _current_actual_sync_id() -> str:
    return str(CURRENT_ACTUAL_SYNC_ID or "").strip()


def _set_current_actual_sync_id(sync_id: str) -> None:
    global CURRENT_ACTUAL_SYNC_ID
    CURRENT_ACTUAL_SYNC_ID = str(sync_id or "").strip()
    if CURRENT_ACTUAL_SYNC_ID:
        os.environ["ACTUAL_SYNC_ID"] = CURRENT_ACTUAL_SYNC_ID


def _is_missing_actual_file_error(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    return (
        "could not find a file id" in msg
        or "could not find file id" in msg
        or "unknown file id" in msg
        or "unknown file identifier" in msg
    )


def _extract_actual_files(items):
    raw_items = items
    if isinstance(raw_items, dict):
        raw_items = raw_items.get("data", [])
    if not isinstance(raw_items, list):
        raw_items = []
    files = []
    for item in raw_items:
        if isinstance(item, dict):
            file_id = str(item.get("file_id") or item.get("id") or "").strip()
            group_id = str(item.get("group_id") or "").strip()
            name = str(item.get("name") or "").strip()
            deleted = item.get("deleted", 0)
        else:
            file_id = str(getattr(item, "file_id", "") or getattr(item, "id", "")).strip()
            group_id = str(getattr(item, "group_id", "") or "").strip()
            name = str(getattr(item, "name", "") or "").strip()
            deleted = getattr(item, "deleted", 0)
        sync_id = group_id or file_id
        if not sync_id:
            continue
        try:
            if int(deleted or 0):
                continue
        except Exception:
            pass
        files.append({"sync_id": sync_id, "name": name or sync_id})
    return files


def _persist_actual_sync_id(sync_id: str) -> None:
    normalized = str(sync_id or "").strip()
    if not normalized:
        return
    for path in (SYNCBANK_CONFIG_FILE, SYNCBANK_DRAFT_FILE, SYNCBANK_UI_DRAFT_FILE):
        try:
            if not path.exists():
                continue
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                continue
            common = payload.get("common_config")
            if not isinstance(common, dict):
                continue
            if str(common.get("actual_sync_id", "")).strip() == normalized:
                continue
            common["actual_sync_id"] = normalized
            path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        except Exception:
            continue


def _recover_actual_sync_id() -> str:
    if not ACTUAL_URL or not ACTUAL_PASSWORD:
        return ""
    with Actual(
        base_url=ACTUAL_URL,
        password=ACTUAL_PASSWORD,
        data_dir="/data/actual-cache",
    ) as actual:
        listed = actual.list_user_files()
        files = _extract_actual_files(getattr(listed, "data", listed))
    if not files:
        return ""
    active_sync_id = _current_actual_sync_id()
    if active_sync_id and any(f.get("sync_id") == active_sync_id for f in files):
        return active_sync_id
    if len(files) == 1:
        return str(files[0].get("sync_id", "")).strip()
    return ""

def airtable_enabled():
    return bool(
        AIRTABLE_ACCESS_TOKEN
        and AIRTABLE_BASE_ID
        and AIRTABLE_TABLE_ID
        and AIRTABLE_FIELD_TITLE
        and AIRTABLE_FIELD_AMOUNT
        and AIRTABLE_FIELD_DATE
        and AIRTABLE_FIELD_ENTRY_REF
    )

# Log which destinations are active
_dests = []
if ACTUAL_ENABLED: _dests.append("Actual Budget")
if NOTION_API_KEY and NOTION_DATABASE_ID: _dests.append("Notion")
if airtable_enabled(): _dests.append("Airtable")
if SHEETS_ENABLED: _dests.append("Google Sheets")
if CSV_FILE: _dests.append("CSV")
log.info("Active destinations: %s", ", ".join(_dests) if _dests else "NONE — check configuration")
if NOTION_API_KEY and NOTION_DATABASE_ID and not NOTION_PROP_EXTERNAL_ID:
    log.warning("NOTION_PROP_EXTERNAL_ID is empty — dedup relies on Entry Ref + Account compound filter")
if (
    NOTION_API_KEY
    and NOTION_DATABASE_ID
    and NOTION_PROP_ACCOUNT
    and NOTION_PROP_ACCOUNT_TYPE == "relation"
):
    mapped_page_id = notion_bank_account_map_page_id()
    if not mapped_page_id:
        map_keys = sorted(str(k) for k in NOTION_BANK_ACCOUNT_MAP.keys() if str(k).strip())
        keys_preview = ", ".join(map_keys[:5]) if map_keys else "(none)"
        if len(map_keys) > 5:
            keys_preview += ", ..."
        legacy_hint = LEGACY_ACCOUNT_NAME if LEGACY_ACCOUNT_NAME != ACCOUNT_NAME else "(same as account name)"
        log.warning(
            "No NOTION_BANK_ACCOUNT_MAP entry for ACCOUNT_NAME='%s' (legacy key: '%s', map keys: %s). "
            "Notion relation '%s' will be left empty.",
            ACCOUNT_NAME,
            legacy_hint,
            keys_preview,
            NOTION_PROP_ACCOUNT,
        )

def _smtp_host_for(email: str) -> str:
    domain = email.split("@")[-1].lower() if "@" in email else ""
    mapping = {
        "gmail.com": "smtp.gmail.com",
        "googlemail.com": "smtp.gmail.com",
        "icloud.com": "smtp.mail.me.com",
        "me.com": "smtp.mail.me.com",
        "mac.com": "smtp.mail.me.com",
        "outlook.com": "smtp.office365.com",
        "hotmail.com": "smtp.office365.com",
        "live.com": "smtp.office365.com",
        "yahoo.com": "smtp.mail.yahoo.com",
    }
    return mapping.get(domain, os.environ.get("SMTP_HOST", "smtp.gmail.com"))


def send_email(subject, body):
    recipient = (NOTIFY_EMAIL or SMTP_USER).strip()
    if not recipient:
        return

    # Renewal notifications are handled by SMTP in the current setup flow.
    if SMTP_USER and SMTP_PASS:
        import smtplib
        from email.mime.text import MIMEText
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = SMTP_USER
        msg["To"] = recipient
        try:
            smtp_host = _smtp_host_for(SMTP_USER)
            smtp_port = int(os.environ.get("SMTP_PORT", "587"))
            with smtplib.SMTP(smtp_host, smtp_port) as s:
                s.starttls()
                s.login(SMTP_USER, SMTP_PASS)
                s.sendmail(SMTP_USER, recipient, msg.as_string())
            log.info("SMTP notification sent")
            return
        except Exception as e:
            log.warning("Failed to send SMTP notification: %s", e)

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {}

def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)

def make_headers():
    import jwt, uuid
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    key_data = open("/data/private.pem", "rb").read()
    key = load_pem_private_key(key_data, password=None)
    now = int(time.time())
    payload = {"iss": "enablebanking.com", "aud": "api.enablebanking.com", "iat": now, "exp": now + 3600, "jti": str(uuid.uuid4()), "sub": EB_APP_ID}
    token = jwt.encode(payload, key, algorithm="RS256", headers={"kid": EB_APP_ID})
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

def get_session(state):
    sid = state.get("eb_session_id")
    uid = state.get("eb_account_uid")
    exp = state.get("eb_session_expiry")
    if not sid or not uid:
        raise RuntimeError("No session found. Run setup_wizard.py or dosetup.py first.")
    expiry = datetime.datetime.fromisoformat(exp)
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=datetime.timezone.utc)
    days_left = (expiry - datetime.datetime.now(datetime.timezone.utc)).days
    if days_left < 7:
        log.warning(
            "Session expires in %d days. Renew it with app/setup_wizard.py or dosetup.py soon.",
            days_left,
        )
        send_email(
            f"SyncBank: session expires in {days_left} days",
            f"""Your Enable Banking session expires in {days_left} days.

To renew it, either run the setup wizard:

  python3 app/setup_wizard.py

or use the original terminal flow:

  python3 dosetup.py

Then complete the guided authorisation flow and save the renewed session.

Finally restart the container:

  docker compose restart

Done. Next renewal will be 180 days later.
"""
        )
    return sid, uid

def fetch_transactions(account_uid, date_from, allow_today_fallback=True):
    headers = make_headers()
    params = {"date_from": date_from.isoformat(), "date_to": datetime.date.today().isoformat()}
    txns = []
    raw_pages = []
    url = f"{EB_API}/accounts/{account_uid}/transactions"
    try:
        while url:
            for attempt in range(5):
                r = requests.get(url, headers=headers, params=params)
                if r.status_code == 429:
                    wait = min(60 * (2 ** attempt), 600)  # 60s, 120s, 240s, 480s, 600s
                    log.warning("Rate limited (429), retrying in %ds (attempt %d/5)", wait, attempt + 1)
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                break
            else:
                r.raise_for_status()  # raise after all retries exhausted
            data = r.json()
            raw_pages.append(data)
            txns.extend(data.get("transactions", []))
            ck = data.get("continuation_key")
            url = f"{EB_API}/accounts/{account_uid}/transactions" if ck else None
            params = {"continuation_key": ck} if ck else {}
    except requests.HTTPError as e:
        response = getattr(e, "response", None)
        status_code = int(getattr(response, "status_code", 0) or 0)
        if allow_today_fallback and status_code == 422 and date_from == datetime.date.today():
            fallback_from = date_from - datetime.timedelta(days=1)
            log.warning(
                "Enable Banking rejected date_from=%s with 422; retrying with date_from=%s",
                date_from.isoformat(),
                fallback_from.isoformat(),
            )
            return fetch_transactions(account_uid, fallback_from, allow_today_fallback=False)
        raise
    log.info("Fetched %d transactions from Enable Banking", len(txns))
    if not txns:
        log.debug("Raw API response (first page): %s", json.dumps(raw_pages[0] if raw_pages else {}, default=str))

    # Save raw fetch to cache file so each API response can be inspected
    try:
        import pathlib
        cache_dir = pathlib.Path("/data/fetch_cache")
        cache_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
        cache_file = cache_dir / f"{ts}_{ACCOUNT_NAME.replace(' ', '_')}.json"
        cache_file.write_text(
            json.dumps({"fetched_at": ts, "account": ACCOUNT_NAME, "count": len(txns), "raw_pages": raw_pages, "transactions": txns}, indent=2, default=str),
            encoding="utf-8",
        )
        log.info("Fetch cache saved: %s", cache_file.name)
    except Exception as e:
        log.debug("Fetch cache write failed: %s", e)

    return txns

def parse_date(t):
    raw = t.get("transaction_date") or t.get("booking_date") or t.get("value_date")
    if not raw: raise ValueError("No date")
    return datetime.date.fromisoformat(raw[:10])

def parse_amount(t):
    amt = decimal.Decimal(str((t.get("transaction_amount") or {}).get("amount", "0")))
    indic = t.get("credit_debit_indicator") or t.get("credit_debit_indic", "")
    if indic.upper() == "DBIT":
        amt = -abs(amt)
    else:
        amt = abs(amt)
    return amt

def parse_currency(t):
    return ((t.get("transaction_amount") or {}).get("currency", "")).upper()

def parse_payee(t):
    def first_non_empty(*vals):
        for v in vals:
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    indic = (t.get("credit_debit_indicator") or t.get("credit_debit_indic", "")).upper()
    if indic == "DBIT":
        # We are paying someone -- the payee is the creditor
        name = first_non_empty(
            (t.get("creditor") or {}).get("name"),
            t.get("creditor_name"),
            t.get("merchant_name"),
            t.get("counterparty_name"),
        )
    else:
        # We are receiving money -- the payee is the debtor (who sent it)
        name = first_non_empty(
            (t.get("debtor") or {}).get("name"),
            t.get("debtor_name"),
            t.get("counterparty_name"),
        )
        # If debtor is ourselves (e.g. card refund), fall back to remittance info
        if not name or (OWN_NAMES and name.lower() in OWN_NAMES):
            ri = t.get("remittance_information")
            if ri and isinstance(ri, list):
                name = ri[0]
            elif isinstance(ri, str):
                name = ri
    if not name:
        name = parse_notes(t)
    return name or "Unknown"

def parse_notes(t):
    ref = t.get("remittance_information_unstructured")
    if ref:
        return ref
    # remittance_information is a list in Enable Banking
    ri = t.get("remittance_information")
    if ri and isinstance(ri, list):
        return " ".join(ri)
    return ""

def get_entry_ref(t):
    return t.get("entry_reference") or t.get("transaction_id") or ""

def notion_enabled():
    return bool(NOTION_API_KEY and NOTION_DATABASE_ID)

def notion_headers():
    return {
        "Authorization": f"Bearer {NOTION_API_KEY}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

def notion_request(method, url, payload=None, timeout=20, max_attempts=6):
    """Call Notion API with retry/backoff on rate limits and transient errors."""
    backoff = 0.8
    for attempt in range(1, max_attempts + 1):
        r = requests.request(method, url, headers=notion_headers(), json=payload, timeout=timeout)
        if r.status_code not in (429, 500, 502, 503, 504):
            return r
        if attempt >= max_attempts:
            return r
        retry_after = (r.headers.get("Retry-After") or "").strip()
        try:
            wait_s = float(retry_after)
        except (TypeError, ValueError):
            wait_s = backoff
        wait_s = max(0.5, min(wait_s, 300.0))
        log.warning(
            "Notion API %s for %s; retry in %.1fs (%d/%d)",
            r.status_code,
            method.upper(),
            wait_s,
            attempt,
            max_attempts,
        )
        time.sleep(wait_s)
        backoff = min(backoff * 2, 60.0)
    return r


def _notion_load_schema():
    global _NOTION_SCHEMA_CACHE
    if _NOTION_SCHEMA_CACHE is not None:
        return _NOTION_SCHEMA_CACHE
    if not notion_enabled():
        _NOTION_SCHEMA_CACHE = {}
        return _NOTION_SCHEMA_CACHE
    try:
        resp = requests.get(
            f"{NOTION_API}/databases/{NOTION_DATABASE_ID}",
            headers=notion_headers(),
            timeout=20,
        )
        resp.raise_for_status()
        props = resp.json().get("properties", {}) or {}
        schema = {
            str(name): str(meta.get("type", "")).strip().lower()
            for name, meta in props.items()
            if str(name).strip()
        }
        _NOTION_SCHEMA_CACHE = schema
    except Exception:
        _NOTION_SCHEMA_CACHE = {}
    return _NOTION_SCHEMA_CACHE


def _notion_property_type(prop_name):
    if not prop_name:
        return ""
    schema = _notion_load_schema()
    return str(schema.get(str(prop_name), "")).strip().lower()


def _notion_resolve_prop_name(configured_name, fallbacks=None):
    configured = str(configured_name or "").strip()
    schema = _notion_load_schema()
    keys = [str(k) for k in schema.keys()]
    if configured and configured in schema:
        return configured
    by_lower = {k.lower(): k for k in keys}
    if configured:
        hit = by_lower.get(configured.lower())
        if hit:
            return hit
    for candidate in (fallbacks or []):
        name = str(candidate or "").strip()
        if not name:
            continue
        if name in schema:
            return name
        hit = by_lower.get(name.lower())
        if hit:
            return hit
    return configured


def _notion_encode_property_value(prop_name, value):
    ptype = _notion_property_type(prop_name)
    text_value = str(value or "").strip()
    if ptype == "title":
        return {"title": [{"type": "text", "text": {"content": text_value[:2000]}}]} if text_value else {"title": []}
    if ptype in {"select", "status"}:
        return {"select": {"name": text_value[:100]}} if text_value else {"select": None}
    if ptype == "number":
        try:
            return {"number": float(value)}
        except Exception:
            return {"number": None}
    if ptype == "checkbox":
        return {"checkbox": bool(value)}
    if ptype == "rich_text":
        return notion_text_property(text_value)
    return notion_text_property(text_value)


def _notion_equals_filter(prop_name, value):
    ptype = _notion_property_type(prop_name)
    text_value = str(value or "").strip()
    if ptype == "select":
        return {"property": prop_name, "select": {"equals": text_value}}
    if ptype == "status":
        return {"property": prop_name, "status": {"equals": text_value}}
    if ptype == "title":
        return {"property": prop_name, "title": {"equals": text_value}}
    if ptype == "number":
        try:
            return {"property": prop_name, "number": {"equals": float(value)}}
        except Exception:
            return {"property": prop_name, "rich_text": {"equals": text_value}}
    return {"property": prop_name, "rich_text": {"equals": text_value}}

def notion_text_property(value):
    if not value:
        return {"rich_text": []}
    return {"rich_text": [{"type": "text", "text": {"content": str(value)[:2000]}}]}

def notion_payload(ext_id, date, amount, payee, notes, status, cleared, entry_ref, currency="", account_name=None):
    amount_number = float(amount)
    name = _transaction_title(payee, notes)
    notes_value = notes
    if NOTION_NOTES_FROM == "payee":
        normalized_payee = (payee or "").strip()
        is_unknown_payee = normalized_payee.lower() == "unknown"
        notes_value = notes if is_unknown_payee else (payee or notes)
    title_prop = _notion_resolve_prop_name(NOTION_PROP_TITLE, ["Name Transactions", "Transaction", "Name"])
    external_id_prop = _notion_resolve_prop_name(NOTION_PROP_EXTERNAL_ID, ["External ID"])
    date_prop = _notion_resolve_prop_name(NOTION_PROP_DATE, ["Date"])
    amount_prop = _notion_resolve_prop_name(NOTION_PROP_AMOUNT, ["Transaction Amount", "Amount"])
    payee_prop = _notion_resolve_prop_name(NOTION_PROP_PAYEE, ["Payee"])
    notes_prop = _notion_resolve_prop_name(NOTION_PROP_NOTES, ["Notes"])
    status_prop = _notion_resolve_prop_name(NOTION_PROP_STATUS, ["Status"])
    account_prop = _notion_resolve_prop_name(NOTION_PROP_ACCOUNT, ["Account"])
    cleared_prop = _notion_resolve_prop_name(NOTION_PROP_CLEARED, ["Cleared"])
    entry_ref_prop = _notion_resolve_prop_name(NOTION_PROP_ENTRY_REF, ["Transaction ID", "Transaction-ID", "Entry Reference"])
    currency_prop = _notion_resolve_prop_name(NOTION_PROP_CURRENCY, ["Currency"])

    properties = {}
    if title_prop:
        properties[title_prop] = _notion_encode_property_value(title_prop, name)
    if external_id_prop:
        properties[external_id_prop] = _notion_encode_property_value(external_id_prop, ext_id[:2000])
    if date_prop:
        properties[date_prop] = {"date": {"start": date.isoformat()}}
    if amount_prop:
        properties[amount_prop] = {"number": amount_number}
    if payee_prop:
        properties[payee_prop] = notion_text_property(payee)
    if notes_prop:
        properties[notes_prop] = notion_text_property(notes_value)
    if status_prop:
        status_value = _notion_encode_property_value(status_prop, status)
        properties[status_prop] = status_value
    effective_account_name = str(account_name or ACCOUNT_NAME or "").strip() or ACCOUNT_NAME
    if account_prop:
        account_prop_type = _notion_property_type(account_prop) or NOTION_PROP_ACCOUNT_TYPE
        if account_prop_type == "relation":
            page_id = notion_bank_account_map_page_id(effective_account_name)
            if page_id:
                properties[account_prop] = {"relation": [{"id": page_id}]}
        elif account_prop_type == "select":
            properties[account_prop] = {"select": {"name": effective_account_name}}
        else:
            properties[account_prop] = notion_text_property(effective_account_name)
    if cleared_prop:
        properties[cleared_prop] = {"checkbox": bool(cleared)}
    if entry_ref_prop:
        properties[entry_ref_prop] = _notion_encode_property_value(entry_ref_prop, entry_ref)
    notion_payload_currency(properties, currency, currency_prop)
    return {"properties": properties}


def notion_payload_currency(properties: dict, currency: str, prop_name: str = "") -> None:
    """Inject currency into an existing properties dict if the prop is configured."""
    target_prop = str(prop_name or "").strip() or _notion_resolve_prop_name(NOTION_PROP_CURRENCY, ["Currency"])
    if target_prop and currency:
        properties[target_prop] = {"select": {"name": currency.upper()}}


def _transaction_title(payee, notes):
    normalized_payee = (payee or "").strip()
    is_unknown_payee = normalized_payee.lower() == "unknown"
    title_source = notes if is_unknown_payee else (payee or notes)
    return (title_source or "Transaction").strip()[:2000]


def airtable_headers():
    return {
        "Authorization": f"Bearer {AIRTABLE_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }


def airtable_request(method, url, params=None, payload=None, timeout=20, max_attempts=6):
    backoff = 0.8
    for attempt in range(1, max_attempts + 1):
        r = requests.request(
            method,
            url,
            headers=airtable_headers(),
            params=params,
            json=payload,
            timeout=timeout,
        )
        if r.status_code not in (429, 500, 502, 503, 504):
            return r
        if attempt >= max_attempts:
            return r
        retry_after = (r.headers.get("Retry-After") or "").strip()
        try:
            wait_s = float(retry_after)
        except (TypeError, ValueError):
            wait_s = backoff
        wait_s = max(0.5, min(wait_s, 300.0))
        log.warning(
            "Airtable API %s for %s; retry in %.1fs (%d/%d)",
            r.status_code,
            method.upper(),
            wait_s,
            attempt,
            max_attempts,
        )
        time.sleep(wait_s)
        backoff = min(backoff * 2, 60.0)
    return r


def _airtable_table_api_url():
    return f"{AIRTABLE_API}/{AIRTABLE_BASE_ID}/{AIRTABLE_TABLE_ID}"


def _airtable_has_value(value):
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _airtable_warn_optional_mapping(label, field_meta):
    field_name = str(field_meta.get("name") or label)
    field_type = str(field_meta.get("type") or "unknown")
    key = f"{label}:{field_name}:{field_type}"
    if key in _AIRTABLE_OPTIONAL_WARNINGS:
        return
    _AIRTABLE_OPTIONAL_WARNINGS.add(key)
    log.warning(
        "Airtable optional mapping '%s' targets read-only field '%s' (%s). It will be ignored.",
        label,
        field_name,
        field_type,
    )


def _airtable_load_schema():
    global _AIRTABLE_SCHEMA_CACHE
    if _AIRTABLE_SCHEMA_CACHE is not None:
        return _AIRTABLE_SCHEMA_CACHE

    if not AIRTABLE_ACCESS_TOKEN or not AIRTABLE_BASE_ID or not AIRTABLE_TABLE_ID:
        raise RuntimeError("Airtable is not configured for this container")

    r = airtable_request("GET", f"{AIRTABLE_API}/meta/bases/{AIRTABLE_BASE_ID}/tables", timeout=30)
    r.raise_for_status()
    tables = r.json().get("tables", []) or []
    table = next(
        (t for t in tables if str(t.get("id") or "").strip() == AIRTABLE_TABLE_ID or str(t.get("name") or "").strip() == AIRTABLE_TABLE_ID),
        None,
    )
    if not table:
        raise RuntimeError(f"Airtable table '{AIRTABLE_TABLE_ID}' not found in base '{AIRTABLE_BASE_ID}'")

    fields = table.get("fields", []) or []
    _AIRTABLE_SCHEMA_CACHE = {
        "table": table,
        "fields_by_id": {str(f.get("id")): f for f in fields if str(f.get("id") or "").strip()},
        "fields_by_name": {str(f.get("name")): f for f in fields if str(f.get("name") or "").strip()},
    }
    return _AIRTABLE_SCHEMA_CACHE


def _airtable_resolve_field(raw_value, label, required=False):
    value = str(raw_value or "").strip()
    if not value:
        if required:
            raise RuntimeError(f"Airtable mapping missing for {label}")
        return None

    schema = _airtable_load_schema()
    field = schema["fields_by_id"].get(value) or schema["fields_by_name"].get(value)
    if not field:
        raise RuntimeError(f"Airtable field not found for {label}: {value}")
    return field


def _airtable_mapping_fields():
    global _AIRTABLE_MAPPING_CACHE
    if _AIRTABLE_MAPPING_CACHE is not None:
        return _AIRTABLE_MAPPING_CACHE

    readonly_types = {
        "aiText",
        "autoNumber",
        "button",
        "count",
        "createdBy",
        "createdTime",
        "externalSyncSource",
        "formula",
        "lastModifiedBy",
        "lastModifiedTime",
        "lookup",
        "multipleLookupValues",
        "rollup",
    }
    mappings = {
        "title": (AIRTABLE_FIELD_TITLE, "Transaction name", True),
        "amount": (AIRTABLE_FIELD_AMOUNT, "Amount", True),
        "date": (AIRTABLE_FIELD_DATE, "Date", True),
        "account": (AIRTABLE_FIELD_ACCOUNT, "Account", False),
        "currency": (AIRTABLE_FIELD_CURRENCY, "Currency", False),
        "payee": (AIRTABLE_FIELD_PAYEE, "Payee", False),
        "notes": (AIRTABLE_FIELD_NOTES, "Notes", False),
        "status": (AIRTABLE_FIELD_STATUS, "Status", False),
        "cleared": (AIRTABLE_FIELD_CLEARED, "Cleared", False),
        "entry_ref": (AIRTABLE_FIELD_ENTRY_REF, "Entry Reference", True),
    }
    resolved = {}
    for key, (raw_value, label, required) in mappings.items():
        field_meta = _airtable_resolve_field(raw_value, label, required=required)
        if field_meta and str(field_meta.get("type") or "") in readonly_types:
            if required:
                raise RuntimeError(
                    f"Airtable {label} field '{field_meta.get('name')}' is read-only ({field_meta.get('type')})"
                )
            _airtable_warn_optional_mapping(label, field_meta)
            field_meta = None
        resolved[key] = field_meta
    _AIRTABLE_MAPPING_CACHE = resolved
    return resolved


def _airtable_record_value(fields, field_meta):
    if not field_meta:
        return None
    field_id = str(field_meta.get("id") or "")
    field_name = str(field_meta.get("name") or "")
    if field_id and field_id in fields:
        return fields.get(field_id)
    if field_name and field_name in fields:
        return fields.get(field_name)
    if str(field_meta.get("type") or "") == "checkbox":
        return False
    return None


def _airtable_stringify_value(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, decimal.Decimal)):
        return str(value)
    if isinstance(value, list):
        return ", ".join(part for part in (_airtable_stringify_value(item) for item in value) if part)
    if isinstance(value, dict):
        for key in ("name", "text", "id", "url"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()
    return str(value).strip()


def _airtable_decimal_value(value):
    if value is None or value == "":
        return None
    if isinstance(value, decimal.Decimal):
        return value
    if isinstance(value, (int, float)):
        return decimal.Decimal(str(value))
    text = _airtable_stringify_value(value)
    if not text:
        return None
    cleaned = text.replace(" ", "")
    if "," in cleaned and "." not in cleaned:
        cleaned = cleaned.replace(",", ".")
    else:
        cleaned = cleaned.replace(",", "")
    cleaned = re.sub(r"[^0-9.\-]", "", cleaned)
    if not cleaned or cleaned in {".", "-", "-."}:
        return None
    return decimal.Decimal(cleaned)


def _airtable_date_value(value):
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    text = _airtable_stringify_value(value)
    if not text:
        return None
    try:
        return datetime.date.fromisoformat(text[:10])
    except Exception:
        pass
    ddmmyyyy = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text[:10])
    if ddmmyyyy:
        return datetime.date(int(ddmmyyyy.group(3)), int(ddmmyyyy.group(2)), int(ddmmyyyy.group(1)))
    yyyymmdd = re.fullmatch(r"(\d{4})/(\d{1,2})/(\d{1,2})", text[:10])
    if yyyymmdd:
        return datetime.date(int(yyyymmdd.group(1)), int(yyyymmdd.group(2)), int(yyyymmdd.group(3)))
    return None


def _airtable_bool_value(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = _airtable_stringify_value(value).lower()
    return text in {"1", "true", "yes", "y", "checked", "cleared", "confirmed", "book", "booked"}


def _airtable_status_from_values(status_value=None, cleared_value=None):
    if _airtable_has_value(cleared_value):
        cleared = _airtable_bool_value(cleared_value)
        return ("CLRD" if cleared else "PDNG", cleared)

    if not _airtable_has_value(status_value):
        return ("CLRD", True)
    if isinstance(status_value, bool):
        return ("CLRD" if status_value else "PDNG", bool(status_value))

    text = _airtable_stringify_value(status_value).lower()
    if any(token in text for token in ("pend", "unclear", "open")) or text in {"pdng", "pending"}:
        return ("PDNG", False)
    return ("CLRD", True)


def _airtable_encode_write_value(field_meta, value):
    if not field_meta:
        return None
    field_type = str(field_meta.get("type") or "")
    if not _airtable_has_value(value) and field_type != "checkbox":
        return None
    if field_type == "checkbox":
        return bool(value)
    if field_type in {"currency", "number", "percent", "rating"}:
        parsed = _airtable_decimal_value(value)
        return float(parsed) if parsed is not None else None
    if field_type in {"date", "dateTime"}:
        parsed = _airtable_date_value(value)
        if parsed:
            return parsed.isoformat()
        text = _airtable_stringify_value(value)
        return text or None
    if field_type in {"multipleRecordLinks", "multipleSelects"}:
        text = _airtable_stringify_value(value)
        return [text] if text else None
    text = _airtable_stringify_value(value)
    return text or None


def _airtable_list_records(field_ids=None):
    url = _airtable_table_api_url()
    offset = None
    while True:
        params = [("pageSize", "100"), ("returnFieldsByFieldId", "true")]
        if offset:
            params.append(("offset", offset))
        r = airtable_request("GET", url, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        for record in data.get("records", []) or []:
            yield record
        offset = data.get("offset")
        if not offset:
            break


def _airtable_fetch_existing_refs():
    mappings = _airtable_mapping_fields()
    entry_ref_field = mappings["entry_ref"]
    refs = set()
    for record in _airtable_list_records(field_ids=[entry_ref_field.get("id")]):
        fields = record.get("fields", {}) or {}
        ref = _airtable_stringify_value(_airtable_record_value(fields, entry_ref_field))
        if ref:
            refs.add(ref)
    return refs


def _airtable_existing_refs():
    global _AIRTABLE_EXISTING_REFS
    if _AIRTABLE_EXISTING_REFS is None:
        _AIRTABLE_EXISTING_REFS = _airtable_fetch_existing_refs()
    return _AIRTABLE_EXISTING_REFS


def _airtable_reset_runtime_cache():
    global _AIRTABLE_EXISTING_REFS
    _AIRTABLE_EXISTING_REFS = None


def _airtable_build_fields(ext_id, date, amount, payee, notes, status, cleared, ref, currency, account_name=None):
    mappings = _airtable_mapping_fields()
    dedup_ref = ref or ext_id
    effective_account_name = str(account_name or ACCOUNT_NAME or "").strip() or ACCOUNT_NAME
    raw_values = {
        "title": _transaction_title(payee, notes),
        "amount": amount,
        "date": date,
        "account": effective_account_name,
        "currency": (currency or "").upper(),
        "payee": payee or "",
        "notes": notes or "",
        "status": "Pending" if status == "PDNG" else "Confirmed",
        "cleared": bool(cleared),
        "entry_ref": dedup_ref,
    }
    fields = {}
    for key, field_meta in mappings.items():
        if not field_meta:
            continue
        encoded = _airtable_encode_write_value(field_meta, raw_values[key])
        if encoded is None:
            if key in {"title", "amount", "date", "entry_ref"}:
                raise RuntimeError(f"Airtable required field '{field_meta.get('name')}' has no value")
            continue
        fields[str(field_meta.get("id") or field_meta.get("name"))] = encoded
    return fields

def _notion_query_by_prop(prop, filter_type, value):
    """Return the first matching Notion page id, or None."""
    url = f"{NOTION_API}/databases/{NOTION_DATABASE_ID}/query"
    filter_payload = _notion_equals_filter(prop, value) if filter_type == "equals" else {"property": prop, "rich_text": {filter_type: value}}
    r = notion_request("POST", url, {
        "filter": filter_payload,
        "page_size": 1,
    }, timeout=20)
    r.raise_for_status()
    results = r.json().get("results", [])
    return results[0].get("id") if results else None


def _notion_property_has_value(page_properties, prop_name):
    """Best-effort check whether a Notion property currently has any value."""
    prop = page_properties.get(prop_name, {})
    ptype = prop.get("type")
    if ptype == "relation":
        return bool(prop.get("relation"))
    if ptype == "select":
        return bool((prop.get("select") or {}).get("name"))
    if ptype == "rich_text":
        return bool(prop.get("rich_text"))
    return False


def _notion_query_legacy_by_entry_ref(entry_ref):
    """Legacy fallback for old rows created without Account relation.

    First searches by Entry Ref only. If multiple rows match, prefers the one
    where the Account property is still empty (legacy shape).
    """
    entry_ref_prop = _notion_resolve_prop_name(NOTION_PROP_ENTRY_REF, ["Transaction ID", "Transaction-ID", "Entry Reference"])
    if not entry_ref_prop or not entry_ref:
        return None
    url = f"{NOTION_API}/databases/{NOTION_DATABASE_ID}/query"
    entry_filter = _notion_equals_filter(entry_ref_prop, entry_ref)
    r = notion_request("POST", url, {
        "filter": entry_filter,
        "page_size": 10,
    }, timeout=20)
    r.raise_for_status()
    results = r.json().get("results", [])
    if not results:
        return None
    if len(results) == 1:
        return results[0].get("id")

    account_prop = _notion_resolve_prop_name(NOTION_PROP_ACCOUNT, ["Account"])
    if account_prop:
        candidates = [
            page for page in results
            if not _notion_property_has_value(page.get("properties", {}), account_prop)
        ]
        if len(candidates) == 1:
            return candidates[0].get("id")

    log.warning(
        "Legacy Entry Ref match ambiguous for ref '%s' (%d pages). Skipping legacy fallback.",
        entry_ref,
        len(results),
    )
    return None


def _notion_query_compound(entry_ref, account_name=None):
    """Find a Notion page by entry_ref AND account (compound filter).

    Uses 'equals' (not 'contains') for precision, and scopes to the
    current bank account so different containers can't cross-match.
    """
    entry_ref_prop = _notion_resolve_prop_name(NOTION_PROP_ENTRY_REF, ["Transaction ID", "Transaction-ID", "Entry Reference"])
    account_prop = _notion_resolve_prop_name(NOTION_PROP_ACCOUNT, ["Account"])
    if not entry_ref_prop or not entry_ref:
        return None

    filters = [
        _notion_equals_filter(entry_ref_prop, entry_ref),
    ]
    # Scope to current account when possible (prevents cross-bank matches)
    if account_name and account_prop:
        account_prop_type = _notion_property_type(account_prop) or NOTION_PROP_ACCOUNT_TYPE
        if account_prop_type == "relation":
            page_id = notion_bank_account_map_page_id(account_name)
            if page_id:
                filters.append(
                    {"property": account_prop, "relation": {"contains": page_id}}
                )
        elif account_prop_type == "select":
            filters.append(_notion_equals_filter(account_prop, account_name))
        elif account_prop_type == "status":
            filters.append(_notion_equals_filter(account_prop, account_name))
        elif account_prop_type == "title":
            filters.append(_notion_equals_filter(account_prop, account_name))
        else:
            filters.append(_notion_equals_filter(account_prop, account_name))

    url = f"{NOTION_API}/databases/{NOTION_DATABASE_ID}/query"
    body = {"page_size": 1}
    if len(filters) > 1:
        body["filter"] = {"and": filters}
    else:
        body["filter"] = filters[0]

    r = notion_request("POST", url, body, timeout=20)
    if r.status_code == 400 and len(filters) > 1:
        text = (r.text or "").lower()
        if "select option" in text or "valid select" in text or "failed validation" in text:
            # Account select option may not exist yet — retry dedup by Entry Ref only.
            fallback_body = {"page_size": 1, "filter": filters[0]}
            r = notion_request("POST", url, fallback_body, timeout=20)
    r.raise_for_status()
    results = r.json().get("results", [])
    return results[0].get("id") if results else None


def notion_find_page_id(ext_id, entry_ref, fallback_ext_id=None, account_name=None):
    """Find an existing Notion page using up to three lookup strategies.

    1. Primary:   External ID == ext_id
    2. Fallback:  External ID == fallback_ext_id  (pending→confirmed key change)
    3. Compound:  Entry Ref == entry_ref AND Account == current account
                  (precise match scoped to this bank — no cross-contamination)
    """
    external_id_prop = _notion_resolve_prop_name(NOTION_PROP_EXTERNAL_ID, ["External ID"])
    if external_id_prop:
        page_id = _notion_query_by_prop(external_id_prop, "equals", ext_id)
        if page_id:
            return page_id
        if fallback_ext_id and fallback_ext_id != ext_id:
            page_id = _notion_query_by_prop(external_id_prop, "equals", fallback_ext_id)
            if page_id:
                return page_id
    # Compound lookup: entry_ref + account (prevents cross-bank duplicates)
    page_id = _notion_query_compound(entry_ref, account_name or ACCOUNT_NAME)
    if page_id:
        return page_id

    # Final guard: dedup by entry ref only.
    # This prevents duplicate rows when account labels/mapping drift.
    entry_ref_prop = _notion_resolve_prop_name(
        NOTION_PROP_ENTRY_REF,
        ["Transaction ID", "Transaction-ID", "Entry Reference"],
    )
    if entry_ref_prop and entry_ref:
        page_id = _notion_query_by_prop(entry_ref_prop, "equals", entry_ref)
        if page_id:
            return page_id

    # Legacy fallback: before relation mapping was enabled, old rows may have
    # Entry Ref but empty Account relation. Match those once, then PATCH fixes them.
    if _notion_resolve_prop_name(NOTION_PROP_ACCOUNT, ["Account"]) and NOTION_PROP_ACCOUNT_TYPE == "relation":
        legacy_id = _notion_query_legacy_by_entry_ref(entry_ref)
        if legacy_id:
            return legacy_id
    return None

def notion_upsert_transaction(ext_id, date, amount, payee, notes, status, cleared, entry_ref, currency="", account_name=None):
    if not notion_enabled():
        return
    payload = notion_payload(ext_id, date, amount, payee, notes, status, cleared, entry_ref, currency, account_name=account_name)
    # Compute fallback ext_id so we can find entries stored under the old pending key
    fallback_ext_id = f"fallback:{date.isoformat()}|{amount}|{payee}|{notes}"
    page_id = notion_find_page_id(ext_id, entry_ref, fallback_ext_id, account_name=account_name)
    if page_id:
        r = notion_request("PATCH", f"{NOTION_API}/pages/{page_id}", payload, timeout=20)
    else:
        create_payload = {"parent": {"database_id": NOTION_DATABASE_ID}}
        create_payload.update(payload)
        create_payload["template"] = {"type": "default"}
        r = notion_request("POST", f"{NOTION_API}/pages", create_payload, timeout=20)
        # If the database has no default template, retry without it
        if r.status_code == 400 and "template" in r.text:
            create_payload.pop("template", None)
            r = notion_request("POST", f"{NOTION_API}/pages", create_payload, timeout=20)
    r.raise_for_status()

def make_external_id(date, amount, payee, notes, ref):
    """Build a stable external ID for dedup across all destinations.

    The bank reference (entry_reference / transaction_id) is the ONLY stable
    identifier.  When it's available we use it verbatim so every destination
    stores the exact same key.  The fallback (date|amount|payee) is only used
    when the bank provides no reference at all — it's intentionally short so
    that minor payee/notes edits don't create a new key.
    """
    if ref:
        return ref
    # Short fallback — only fields that never change for a given transaction
    return f"fallback:{date.isoformat()}|{amount}|{payee[:60]}"


# ── Destination wrappers (safe — never crash the sync loop) ──────────

def _write_notion(ext_id, date, amount, payee, notes, status, cleared, ref, currency, account_name=None):
    if not notion_enabled():
        return True
    try:
        notion_upsert_transaction(ext_id, date, amount, payee, notes, status, cleared, ref, currency, account_name=account_name)
        return True
    except Exception as e:
        log.warning("Notion upsert failed: %s", e)
        return False

def _write_sheets(ext_id, date, amount, payee, notes, currency, status, cleared, ref, account_name=None):
    """Return True if a new row was written, False on failure, None if skipped (duplicate)."""
    if not SHEETS_ENABLED:
        return False
    try:
        effective_account_name = str(account_name or ACCOUNT_NAME or "").strip() or ACCOUNT_NAME
        outcome = sheets_upsert_transaction(
            date=date,
            amount=float(amount),
            payee=payee,
            notes=notes,
            currency=currency,
            account=effective_account_name,
            status="Pending" if status == "PDNG" else "Confirmed",
            entry_ref=ref or ext_id,
        )
        if outcome == "appended":
            return True
        if outcome == "skipped":
            return None
        return False
    except Exception as e:
        log.warning("Google Sheets write failed: %s", e)
        return False


def _write_airtable(ext_id, date, amount, payee, notes, currency, status, cleared, ref, account_name=None):
    if not airtable_enabled():
        return True
    dedup_ref = ref or ext_id
    effective_account_name = str(account_name or ACCOUNT_NAME or "").strip() or ACCOUNT_NAME
    try:
        existing_refs = _airtable_existing_refs()
        if dedup_ref and dedup_ref in existing_refs:
            return True
        payload = {
            "records": [{
                "fields": _airtable_build_fields(ext_id, date, amount, payee, notes, status, cleared, ref, currency, account_name=effective_account_name),
            }],
            "typecast": True,
        }
        r = airtable_request("POST", _airtable_table_api_url(), payload=payload, timeout=30)
        r.raise_for_status()
        if dedup_ref:
            existing_refs.add(dedup_ref)
        return True
    except Exception as e:
        log.warning("Airtable write failed: %s", e)
        return False

CSV_HEADERS = ["Date", "Amount", "Currency", "Payee", "Notes", "Status", "Account", "Reference"]

def _csv_writer_settings():
    csv_format = CSV_FORMAT if CSV_FORMAT in {"excel_eu", "standard"} else "standard"
    delimiter = ";" if csv_format == "excel_eu" else ","
    return {
        "delimiter": delimiter,
        "quotechar": '"',
        "doublequote": True,
        "lineterminator": "\n",
        "quoting": csv.QUOTE_MINIMAL,
    }

def _write_csv(ext_id, date, amount, payee, notes, currency, status, cleared, ref, account_name=None):
    if not CSV_FILE:
        return True
    import csv, pathlib, fcntl
    # Use ext_id as fallback dedup key when bank ref is empty
    dedup_ref = ref or ext_id
    effective_account_name = str(account_name or ACCOUNT_NAME or "").strip() or ACCOUNT_NAME
    try:
        path = pathlib.Path(CSV_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        writer_settings = _csv_writer_settings()
        # Open for read+append; use flock so multiple containers don't collide
        with open(path, "a+", newline="", encoding="utf-8-sig") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                # Dedup: scan existing refs
                f.seek(0)
                reader = csv.DictReader(f, **writer_settings)
                existing_refs = {row.get("Reference", "").strip() for row in reader}
                if dedup_ref and dedup_ref in existing_refs:
                    return
                # Write header if file was empty
                at_start = f.tell() == 0 or path.stat().st_size == 0
                f.seek(0, 2)  # seek to end for append
                writer = csv.DictWriter(f, fieldnames=CSV_HEADERS, **writer_settings)
                if at_start or path.stat().st_size == 0:
                    writer.writeheader()
                writer.writerow({
                    "Date": date.strftime("%d/%m/%Y") if hasattr(date, "strftime") else str(date),
                    "Amount": str(amount),
                    "Currency": currency or "",
                    "Payee": payee or "",
                    "Notes": notes or "",
                    "Status": "Pending" if status == "PDNG" else "Confirmed",
                    "Account": effective_account_name,
                    "Reference": dedup_ref or "",
                })
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        return True
    except Exception as e:
        log.warning("CSV write failed: %s", e)
        return False

def _csv_backfill_needed() -> bool:
    """Return True when CSV destination is enabled but file is missing/empty.

    This keeps CSV healing independent from global written_dest_refs when CSV
    gets enabled after other destinations were already synced.
    """
    if not str(CSV_FILE or "").strip():
        return False
    try:
        path = pathlib.Path(CSV_FILE)
        if not path.exists():
            return True
        return path.stat().st_size == 0
    except Exception:
        return True

def _write_destinations(ext_id, date, amount, payee, notes, status, cleared, ref, currency):
    """Write a transaction to all non-Actual destinations.

    Returns:
      (ok, failed_destinations)
    """
    outcomes = {
        "notion": _write_notion(ext_id, date, amount, payee, notes, status, cleared, ref, currency),
        "airtable": _write_airtable(ext_id, date, amount, payee, notes, currency, status, cleared, ref),
        "sheets": _write_sheets(ext_id, date, amount, payee, notes, currency, status, cleared, ref),
        "csv": _write_csv(ext_id, date, amount, payee, notes, currency, status, cleared, ref),
    }
    failed = [name for name, ok in outcomes.items() if ok is False]
    return (len(failed) == 0, failed)


# ── Main sync loop ───────────────────────────────────────────────────

def run_sync():
    # ── Licence check ─────────────────────────────────────────────────────────
    _airtable_reset_runtime_cache()
    licence_state = _licence.get_runtime_state()
    if not licence_state.get("valid"):
        reason = str(licence_state.get("reason") or "invalid")
        error = licence_state.get("error", "Invalid or expired licence.")
        log.error("Sync blocked [%s]: %s", reason, error)
        return
    # ─────────────────────────────────────────────────────────────────────────
    log.info("Starting sync...")
    state = load_state()
    try:
        _, account_uid = get_session(state)
    except RuntimeError as e:
        log.error(str(e))
        return

    last = state.get("last_sync_date")
    if last:
        date_from = datetime.date.fromisoformat(last)
    else:
        date_from = datetime.date.today() - datetime.timedelta(days=INITIAL_SYNC_DAYS)
        log.info("First run: fetching last %d days", INITIAL_SYNC_DAYS)

    try:
        raw = fetch_transactions(account_uid, date_from)
    except requests.HTTPError as e:
        log.error("Enable Banking error: %s", e)
        return

    if not raw:
        log.info("No new transactions")
        state["last_sync_date"] = datetime.date.today().isoformat()
        save_state(state)
        return

    pending_map   = state.get("pending_map", {})
    imported_refs = set(state.get("imported_refs", []))
    # Track refs already written to non-Actual destinations (Notion/Airtable/Sheets/CSV)
    # to prevent re-sending even if per-destination dedup fails.
    written_dest_refs = set(state.get("written_dest_refs", []))

    # Open Actual Budget connection (only if enabled)
    actual_ctx = None
    actual = None
    actual_account = None
    existing = []
    already_matched = []

    if ACTUAL_ENABLED:
        try:
            actual_ctx = Actual(
                base_url=ACTUAL_URL, password=ACTUAL_PASSWORD,
                file=_current_actual_sync_id(), data_dir="/data/actual-cache",
            )
            actual = actual_ctx.__enter__()
            actual_account = get_or_create_account(actual.session, ACTUAL_ACCOUNT)
            existing = list(get_transactions(actual.session, account=actual_account))
            already_matched = existing[:]
        except Exception as e:
            log.error("Actual Budget connection failed: %s (continuing with other destinations)", e)
            if actual_ctx:
                try: actual_ctx.__exit__(None, None, None)
                except Exception: pass
            actual_ctx = None
            actual = None

    try:
        added = updated = skipped = 0

        for txn in raw:
            try:
                status   = txn.get("status", "BOOK")
                date     = parse_date(txn)
                amount   = parse_amount(txn)
                payee    = parse_payee(txn)
                notes    = parse_notes(txn)
                ref      = get_entry_ref(txn)
                currency = parse_currency(txn)
                key      = f"{date}|{amount}"
                ext_id   = make_external_id(date, amount, payee, notes, ref)

                log.info("Txn: %s | %s | %s | %s", status, date, amount, payee)

                # ── The bank ref is the ONLY stable ID ──
                # We pass ref (not ext_id) as imported_id to Actual so that
                # financial_id stores the real bank reference.  ext_id is used
                # only for non-Actual destination dedup keys.
                actual_imported_id = ref or ext_id

                if status == "PDNG":
                    if key in pending_map:
                        skipped += 1
                        continue

                    is_new = True
                    if actual:
                        t = reconcile_transaction(
                            actual.session,
                            date,
                            actual_account,
                            payee,
                            notes,
                            category=None,
                            amount=amount,
                            imported_id=actual_imported_id,
                            cleared=False,
                            already_matched=already_matched,
                        )
                        already_matched.append(t)
                        is_new = t.changed()
                        if is_new:
                            pending_map[key] = str(t.id)
                    else:
                        pending_map[key] = ext_id

                    if is_new:
                        added += 1
                        log.info("Imported pending: %s | %s | %s", date, amount, payee)
                        # Pending transactions go to Actual only — NOT to Notion/Airtable/Sheets/CSV.
                        # When the transaction is confirmed it will be written to all
                        # destinations once with the stable ext_id.
                    else:
                        skipped += 1

                else:  # BOOK = confirmed
                    # Skip if already fully processed (Actual + destinations)
                    csv_backfill_needed = _csv_backfill_needed()
                    if ref and ref in imported_refs and ext_id in written_dest_refs and not csv_backfill_needed:
                        skipped += 1
                        continue

                    if key in pending_map:
                        # Confirm a previously pending transaction
                        if actual:
                            txn_id = pending_map[key]
                            existing_txn = next((t for t in existing if str(t.id) == txn_id), None)
                            if existing_txn:
                                existing_txn.cleared = True
                                # Store bank ref now that the txn is confirmed
                                if ref:
                                    existing_txn.financial_id = ref
                            else:
                                t = reconcile_transaction(
                                    actual.session,
                                    date,
                                    actual_account,
                                    payee,
                                    notes,
                                    category=None,
                                    amount=amount,
                                    imported_id=actual_imported_id,
                                    cleared=True,
                                    already_matched=already_matched,
                                )
                                already_matched.append(t)
                        del pending_map[key]
                        if ref:
                            imported_refs.add(ref)
                        updated += 1
                        log.info("Confirmed pending: %s | %s | %s", date, amount, payee)
                        if ext_id not in written_dest_refs or csv_backfill_needed:
                            dest_ok, failed_dests = _write_destinations(
                                ext_id, date, amount, payee, notes, status, True, ref, currency
                            )
                            if dest_ok:
                                written_dest_refs.add(ext_id)
                            else:
                                log.warning(
                                    "Destination write incomplete for %s (failed: %s). Will retry next sync.",
                                    ext_id,
                                    ", ".join(failed_dests),
                                )

                    else:
                        # New confirmed transaction
                        is_new = True
                        if actual:
                            t = reconcile_transaction(
                                actual.session,
                                date,
                                actual_account,
                                payee,
                                notes,
                                category=None,
                                amount=amount,
                                imported_id=actual_imported_id,
                                cleared=True,
                                already_matched=already_matched,
                            )
                            already_matched.append(t)
                            is_new = t.changed()

                        if ref:
                            imported_refs.add(ref)

                        if is_new:
                            added += 1
                        else:
                            # Actual already had this transaction, but destinations may still
                            # be missing it. Keep destination delivery independent from
                            # Actual changed() result.
                            skipped += 1

                        if ext_id not in written_dest_refs or csv_backfill_needed:
                            dest_ok, failed_dests = _write_destinations(
                                ext_id, date, amount, payee, notes, status, True, ref, currency
                            )
                            if dest_ok:
                                written_dest_refs.add(ext_id)
                            else:
                                log.warning(
                                    "Destination write incomplete for %s (failed: %s). Will retry next sync.",
                                    ext_id,
                                    ", ".join(failed_dests),
                                )

            except Exception as e:
                log.warning("Skipping transaction: %s | %s", e, txn)

        if actual:
            actual.commit()
        if skipped > 0 and added == 0 and updated == 0:
            log.info("Done: %d added, %d confirmed, %d skipped (already imported in a previous sync — this is normal)", added, updated, skipped)
        else:
            log.info("Done: %d added, %d confirmed, %d skipped", added, updated, skipped)

    except Exception as e:
        log.error("Sync error: %s", e)
    finally:
        if actual_ctx:
            try: actual_ctx.__exit__(None, None, None)
            except Exception: pass

    state["last_sync_date"] = datetime.date.today().isoformat()
    state["pending_map"] = pending_map
    state["imported_refs"] = list(imported_refs)
    state["written_dest_refs"] = list(written_dest_refs)
    save_state(state)

def run_backfill():
    """Read all transactions from Actual Budget and push to all other destinations.

    Each destination (Notion, Airtable, Sheets, CSV) handles dedup by ref/entry_ref,
    so running this multiple times is safe.
    """
    if not ACTUAL_ENABLED:
        log.error("Backfill: Actual Budget not configured — nothing to read from")
        return

    _airtable_reset_runtime_cache()
    log.info("Backfill: reading transactions from Actual Budget account '%s'...", ACTUAL_ACCOUNT)
    written = 0
    errors = 0

    try:
        with Actual(
            base_url=ACTUAL_URL,
            password=ACTUAL_PASSWORD,
            file=_current_actual_sync_id(),
            encryption_password=None,
        ) as actual:
            account = get_or_create_account(actual.session, ACTUAL_ACCOUNT)
            transactions = list(get_transactions(actual.session, account=account))

            for txn in transactions:
                try:
                    # Skip split child transactions (they duplicate the parent)
                    if getattr(txn, "is_child", False) or getattr(txn, "parent_id", None):
                        continue
                    raw_date = txn.get_date() if hasattr(txn, "get_date") else txn.date
                    if isinstance(raw_date, datetime.date):
                        date = raw_date
                    elif isinstance(raw_date, int):
                        s = str(raw_date)
                        date = datetime.date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
                    else:
                        date = datetime.date.fromisoformat(str(raw_date)[:10])
                    # Actual stores amounts as integer cents; convert back to decimal
                    amount = decimal.Decimal(txn.amount) / 100
                    # Payee may be an object or a string depending on library version
                    payee_obj = getattr(txn, "payee", None)
                    payee = str(getattr(payee_obj, "name", None) or getattr(txn, "payee_name", None) or "")
                    notes = str(txn.notes or "")
                    # financial_id is the imported/bank reference (actual-python >= 2.x)
                    raw_ref = getattr(txn, "financial_id", None) or getattr(txn, "imported_id", None)
                    ref = str(raw_ref) if raw_ref else ""
                    cleared = bool(txn.cleared)
                    status = "CLRD" if cleared else "PDNG"
                    # Actual doesn't store currency per-transaction; leave blank
                    currency = ""
                    # Build a stable ext_id — if the bank ref is missing, use a
                    # composite key so each destination can dedup properly.
                    ext_id = make_external_id(date, amount, payee, notes, ref)
                    dest_ok, failed_dests = _write_destinations(
                        ext_id, date, amount, payee, notes, status, cleared, ref or ext_id, currency
                    )
                    if dest_ok:
                        written += 1
                    else:
                        errors += 1
                        log.warning(
                            "Backfill: destination write incomplete for %s (failed: %s)",
                            ext_id,
                            ", ".join(failed_dests),
                        )
                except Exception as e:
                    errors += 1
                    log.warning("Backfill: skipping transaction — %s", e)

    except Exception as e:
        log.error("Backfill error: %s", e)
        return

    log.info("Backfill done: %d transactions pushed to destinations, %d skipped/errors", written, errors)


# ── Push: manual FROM → TO ────────────────────────────────────────────

def _push_read_actual():
    """Read all transactions from Actual Budget. Returns list of dicts."""
    if not ACTUAL_ENABLED:
        raise RuntimeError("Actual Budget not configured for this container")
    txns = []
    with Actual(base_url=ACTUAL_URL, password=ACTUAL_PASSWORD,
                file=_current_actual_sync_id(), data_dir="/data/actual-cache") as actual:
        account = get_or_create_account(actual.session, ACTUAL_ACCOUNT)
        for txn in get_transactions(actual.session, account=account):
            if getattr(txn, "is_child", False) or getattr(txn, "parent_id", None):
                continue
            raw_date = txn.get_date() if hasattr(txn, "get_date") else txn.date
            if isinstance(raw_date, datetime.date):
                date = raw_date
            elif isinstance(raw_date, int):
                s = str(raw_date)
                date = datetime.date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
            else:
                date = datetime.date.fromisoformat(str(raw_date)[:10])
            amount = decimal.Decimal(txn.amount) / 100
            payee_obj = getattr(txn, "payee", None)
            payee = str(getattr(payee_obj, "name", None) or getattr(txn, "payee_name", None) or "")
            notes = str(txn.notes or "")
            raw_ref = getattr(txn, "financial_id", None) or getattr(txn, "imported_id", None)
            ref = str(raw_ref) if raw_ref else ""
            cleared = bool(txn.cleared)
            ext_id = make_external_id(date, amount, payee, notes, ref)
            txns.append({"date": date, "amount": amount, "payee": payee, "notes": notes,
                         "status": "CLRD" if cleared else "PDNG", "cleared": cleared,
                         "ref": ref, "ext_id": ext_id, "currency": ""})
    return txns


def _push_read_notion():
    """Read all transactions from Notion DB. Returns list of dicts."""
    if not NOTION_DATABASE_ID or not NOTION_API_KEY:
        raise RuntimeError("Notion not configured for this container")
    txns = []
    cursor = None

    def _pick_prop_name(props: dict, preferred: str, fallbacks: list[str]) -> str:
        candidates = [preferred, *fallbacks]
        for name in candidates:
            key = str(name or "").strip()
            if key and key in props:
                return key
        lowered = {str(k).strip().lower(): str(k) for k in props.keys()}
        for name in candidates:
            key = str(name or "").strip().lower()
            if key and key in lowered:
                return lowered[key]
        return str(preferred or "").strip()
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        r = notion_request("POST", f"{NOTION_API}/databases/{NOTION_DATABASE_ID}/query", body, timeout=30)
        r.raise_for_status()
        data = r.json()
        for page in data["results"]:
            props = page.get("properties", {})
            title_prop = _pick_prop_name(props, NOTION_PROP_TITLE, ["Name Transactions", "Transaction", "Name"])
            date_prop = _pick_prop_name(props, NOTION_PROP_DATE, ["Date"])
            amount_prop = _pick_prop_name(props, NOTION_PROP_AMOUNT, ["Transaction Amount", "Amount"])
            payee_prop = _pick_prop_name(props, NOTION_PROP_PAYEE, ["Payee"])
            notes_prop = _pick_prop_name(props, NOTION_PROP_NOTES, ["Notes"])
            status_prop = _pick_prop_name(props, NOTION_PROP_STATUS, ["Status"])
            currency_prop = _pick_prop_name(props, NOTION_PROP_CURRENCY, ["Currency"])
            entry_ref_prop = _pick_prop_name(props, NOTION_PROP_ENTRY_REF, ["Transaction ID", "Transaction-ID", "Entry Reference"])
            account_prop_name = _pick_prop_name(props, NOTION_PROP_ACCOUNT, ["Account"])

            def _rt(key):
                p = props.get(key, {})
                items = p.get("rich_text", []) or p.get("title", [])
                return "".join(i.get("plain_text", "") for i in items).strip()
            def _num(key):
                p = props.get(key, {})
                num = p.get("number")
                if num is not None:
                    return num
                ptype = str(p.get("type", "")).strip().lower()
                text_value = ""
                if ptype in {"rich_text", "title"}:
                    items = p.get(ptype, []) or []
                    text_value = "".join(i.get("plain_text", "") for i in items).strip()
                elif ptype in {"select", "status"}:
                    text_value = str((p.get(ptype) or {}).get("name", "")).strip()
                if not text_value:
                    return None
                cleaned = (
                    text_value.replace("€", "")
                    .replace("$", "")
                    .replace("£", "")
                    .replace(" ", "")
                )
                # Handle decimal comma values like "12,34"
                if "," in cleaned and "." not in cleaned:
                    cleaned = cleaned.replace(",", ".")
                else:
                    cleaned = cleaned.replace(",", "")
                try:
                    return float(cleaned)
                except Exception:
                    return None
            def _date(key):
                p = props.get(key, {})
                d = (p.get("date") or {}).get("start", "")
                return datetime.date.fromisoformat(d[:10]) if d else None
            def _select(key):
                p = props.get(key, {})
                return (p.get("select") or {}).get("name", "")
            date = _date(date_prop)
            if not date:
                continue
            amount_val = _num(amount_prop)
            if amount_val is None:
                continue
            # In multi-bank setups, each bank container must only read source rows
            # that belong to its own account to avoid cross-bank duplicates.
            if account_prop_name:
                account_prop = props.get(account_prop_name, {}) or {}
                account_type = str(account_prop.get("type", "")).strip().lower()
                if account_type == "relation":
                    relation_items = account_prop.get("relation", []) or []
                    relation_ids = {
                        str(item.get("id", "")).strip()
                        for item in relation_items
                        if isinstance(item, dict) and str(item.get("id", "")).strip()
                    }
                    mapped_page_id = notion_bank_account_map_page_id()
                    if mapped_page_id and relation_ids and mapped_page_id not in relation_ids:
                        continue
                elif account_type in {"select", "status"}:
                    account_name = (account_prop.get(account_type) or {}).get("name", "")
                    if account_name and not _account_name_matches(account_name):
                        continue
                elif account_type in {"rich_text", "title"}:
                    account_text_items = account_prop.get(account_type, []) or []
                    account_text = "".join(item.get("plain_text", "") for item in account_text_items).strip()
                    if account_text and not _account_name_matches(account_text):
                        continue
            amount = decimal.Decimal(str(amount_val))
            payee = _rt(payee_prop) if payee_prop else _rt(title_prop)
            notes = _rt(notes_prop) if notes_prop else ""
            ref = _rt(entry_ref_prop) if entry_ref_prop else ""
            status_val = _select(status_prop) if status_prop else "CLRD"
            status = "PDNG" if "pend" in status_val.lower() else "CLRD"
            cleared = status == "CLRD"
            currency = _select(currency_prop) if currency_prop else ""
            ext_id = ref or make_external_id(date, amount, payee, notes, ref)
            txns.append({"date": date, "amount": amount, "payee": payee, "notes": notes,
                         "status": status, "cleared": cleared, "ref": ref, "ext_id": ext_id,
                         "currency": currency})
        if not data.get("has_more"):
            break
        cursor = data["next_cursor"]
    return txns


def _push_read_airtable(ignore_account_filter=False):
    """Read all transactions from Airtable. Returns list of dicts."""
    if not airtable_enabled():
        raise RuntimeError("Airtable not configured for this container")

    mappings = _airtable_mapping_fields()
    field_ids = [field_meta.get("id") for field_meta in mappings.values() if field_meta]
    txns = []
    for record in _airtable_list_records(field_ids=field_ids):
        fields = record.get("fields", {}) or {}
        date = _airtable_date_value(_airtable_record_value(fields, mappings["date"]))
        if not date:
            continue
        amount = _airtable_decimal_value(_airtable_record_value(fields, mappings["amount"]))
        if amount is None:
            continue

        title = _airtable_stringify_value(_airtable_record_value(fields, mappings["title"]))
        payee = _airtable_stringify_value(_airtable_record_value(fields, mappings["payee"])) if mappings["payee"] else ""
        notes = _airtable_stringify_value(_airtable_record_value(fields, mappings["notes"])) if mappings["notes"] else ""
        currency = _airtable_stringify_value(_airtable_record_value(fields, mappings["currency"])) if mappings["currency"] else ""
        account_value = _airtable_stringify_value(_airtable_record_value(fields, mappings["account"])) if mappings["account"] else ""
        ref = _airtable_stringify_value(_airtable_record_value(fields, mappings["entry_ref"]))

        # In multi-bank setups, process only rows for this bank account when the
        # source contains an account value. During manual push flows we allow
        # disabling this guard so cross-account migration can still run.
        if (not ignore_account_filter) and account_value and not _account_name_matches(account_value):
            continue

        if not payee:
            payee = title or notes or "Unknown"
        if not notes and title and title != payee:
            notes = title

        status_raw = _airtable_record_value(fields, mappings["status"]) if mappings["status"] else None
        cleared_raw = _airtable_record_value(fields, mappings["cleared"]) if mappings["cleared"] else None
        status, cleared = _airtable_status_from_values(status_raw, cleared_raw)

        ext_id = ref or make_external_id(date, amount, payee, notes, ref)
        txns.append({
            "date": date,
            "amount": amount,
            "payee": payee,
            "notes": notes,
            "status": status,
            "cleared": cleared,
            "ref": ref,
            "ext_id": ext_id,
            "currency": currency.upper(),
            "account": account_value,
        })
    return txns


def _push_read_sheets():
    """Read all transactions from Google Sheets. Returns list of dicts."""
    if not SHEETS_AVAILABLE or not sheets_enabled():
        raise RuntimeError("Google Sheets not configured for this container")
    from sheets_sync import _get_access_token, _api_get
    spreadsheet_id = os.environ.get("SHEETS_SPREADSHEET_ID", "").strip()
    access_token = _get_access_token()
    # Columns: A=Date, B=Payee, C=Amount, D=Currency, E=Notes, F=Account, G=Entry Reference
    data = _api_get(access_token, spreadsheet_id, "A2:G")
    txns = []
    for row in data.get("values", []):
        while len(row) < 7:
            row.append("")
        date_str, payee, amount_str, currency, notes, account_value, ref = row[:7]
        try:
            if "/" in date_str:
                parts = date_str.split("/")
                date = datetime.date(int(parts[2]), int(parts[1]), int(parts[0]))
            else:
                date = datetime.date.fromisoformat(date_str[:10])
        except Exception:
            continue
        try:
            amount = decimal.Decimal(str(amount_str))
        except Exception:
            continue
        ext_id = ref or make_external_id(date, amount, payee, notes, ref)
        txns.append({"date": date, "amount": amount, "payee": payee, "notes": notes,
                     "status": "CLRD", "cleared": True, "ref": ref, "ext_id": ext_id,
                     "currency": currency, "account": str(account_value or "").strip()})
    return txns


def _csv_dict_field(row: dict, *names: str) -> str:
    """Read a CSV column case-insensitively (Excel often lowercases headers; strip UTF-8 BOM on keys)."""
    if not row:
        return ""
    norm: dict[str, str] = {}
    for k, v in row.items():
        if k is None:
            continue
        key = str(k).strip().removeprefix("\ufeff").lower()
        val = "" if v is None else str(v).strip()
        if key not in norm or val:
            norm[key] = val
    for name in names:
        v = norm.get(name.lower(), "")
        if v:
            return v
    return ""


def _parse_csv_date(date_str: str) -> datetime.date | None:
    """Parse dates from common bank / Excel CSV exports (EU + ISO)."""
    s = (date_str or "").strip()
    if not s:
        return None
    head = s.split()[0]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y", "%m/%d/%Y", "%m-%d-%Y"):
        chunk = head[:10]
        try:
            return datetime.datetime.strptime(chunk, fmt).date()
        except ValueError:
            continue
    return None


def _parse_csv_amount(amount_str: str) -> decimal.Decimal | None:
    """Parse amounts with optional €/$ and European decimal comma."""
    s = (amount_str or "").strip()
    for sym in ("€", "$", "£", "\xa0"):
        s = s.replace(sym, "")
    s = s.replace(" ", "")
    if not s or s in {"-", "—"}:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    if s.startswith("-"):
        neg = not neg
        s = s[1:].strip()
    elif s.endswith("-"):
        neg = not neg
        s = s[:-1].strip()
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2 and parts[1].isdigit():
            s = parts[0].replace(".", "") + "." + parts[1]
        else:
            s = s.replace(",", ".")
    try:
        v = decimal.Decimal(s)
        return -v if neg else v
    except decimal.InvalidOperation:
        return None


def _load_csv_dict_rows(path: pathlib.Path) -> list[dict]:
    """Load CSV rows with sniffed delimiter (comma / semicolon / tab)."""
    import csv
    import io

    try:
        raw = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raw = path.read_text(encoding="cp1252", errors="replace")
    if not raw.strip():
        return []
    sample = raw[:16384]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(raw), dialect=dialect)
    if not reader.fieldnames:
        return []
    rows = list(reader)
    log.info(
        "CSV columns: %s (%d data rows)",
        ", ".join(str(h) for h in reader.fieldnames if h is not None),
        len(rows),
    )
    return rows


def _push_read_csv():
    """Read all transactions from CSV file. Returns list of dicts."""
    import pathlib

    if not CSV_FILE:
        raise RuntimeError("CSV not configured for this container")
    path = pathlib.Path(CSV_FILE)
    if not path.exists():
        raise RuntimeError(f"CSV file not found: {CSV_FILE}")
    rows = _load_csv_dict_rows(path)
    txns: list[dict] = []
    for row in rows:
        date_str = _csv_dict_field(
            row,
            "Date",
            "date",
            "Booking Date",
            "Transaction Date",
            "Value Date",
            "Data",
            "Datum",
            "Booking date",
        )
        date = _parse_csv_date(date_str)
        if not date:
            continue
        amount: decimal.Decimal | None = None
        for key_groups in (
            ("Amount", "amount", "Importo", "Betrag", "Value", "Saldo"),
            ("Debit", "debit"),
            ("Credit", "credit"),
        ):
            raw = _csv_dict_field(row, *key_groups)
            amount = _parse_csv_amount(raw)
            if amount is not None:
                break
        if amount is None:
            continue
        payee = _csv_dict_field(
            row,
            "Payee",
            "payee",
            "Description",
            "Merchant",
            "Name",
            "Counterparty",
            "Partner",
            "Testo",
        )
        notes = _csv_dict_field(row, "Notes", "notes", "Memo", "Details", "Causale")
        account_value = _csv_dict_field(row, "Account", "account", "Bank Account", "bank account")
        ref = _csv_dict_field(
            row,
            "Entry Reference ID",
            "Entry Reference",
            "entry reference id",
            "entry reference",
            "Reference",
            "reference",
            "Ref",
            "ref",
            "Transaction ID",
            "End to End ID",
        )
        currency = _csv_dict_field(row, "Currency", "currency", "Curr", "Währung", "Divisa")
        status_str = _csv_dict_field(row, "Status", "status") or "Confirmed"
        status = "PDNG" if "pend" in status_str.lower() else "CLRD"
        cleared = status == "CLRD"
        ext_id = ref or make_external_id(date, amount, payee, notes, ref)
        txns.append({"date": date, "amount": amount, "payee": payee, "notes": notes,
                     "status": status, "cleared": cleared, "ref": ref, "ext_id": ext_id,
                     "currency": currency, "account": str(account_value or "").strip()})
    if not txns and rows:
        sample_keys = [str(k) for k in rows[0].keys() if k is not None][:20]
        log.warning(
            "CSV: %d rows present but 0 parsed — check date/amount formats. First row keys: %s",
            len(rows),
            sample_keys,
        )
    return txns


def _push_get_existing_refs(dest):
    """Return set of entry_refs already present in the given destination."""
    if dest == "notion":
        refs = set()
        entry_ref_prop = _notion_resolve_prop_name(
            NOTION_PROP_ENTRY_REF,
            ["Transaction ID", "Transaction-ID", "Entry Reference"],
        )

        def _notion_prop_text(prop: dict) -> str:
            if not isinstance(prop, dict):
                return ""
            ptype = str(prop.get("type", "")).strip().lower()
            if ptype in {"rich_text", "title"}:
                items = prop.get(ptype, []) or []
                return "".join(i.get("plain_text", "") for i in items if isinstance(i, dict)).strip()
            if ptype in {"select", "status"}:
                return str((prop.get(ptype) or {}).get("name", "")).strip()
            if ptype == "number":
                num = prop.get("number")
                return str(num).strip() if num is not None else ""
            return ""

        cursor = None
        while True:
            body = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            r = notion_request("POST", f"{NOTION_API}/databases/{NOTION_DATABASE_ID}/query", body, timeout=30)
            r.raise_for_status()
            data = r.json()
            for page in data["results"]:
                props = page.get("properties", {})
                p = props.get(entry_ref_prop, {}) if entry_ref_prop else {}
                ref = _notion_prop_text(p)
                if ref:
                    refs.add(ref)
            if not data.get("has_more"):
                break
            cursor = data["next_cursor"]
        return refs
    if dest == "airtable":
        if not airtable_enabled():
            return set()
        global _AIRTABLE_EXISTING_REFS
        _AIRTABLE_EXISTING_REFS = _airtable_fetch_existing_refs()
        return set(_AIRTABLE_EXISTING_REFS)
    if dest == "sheets":
        from sheets_sync import _get_access_token, _api_get
        spreadsheet_id = os.environ.get("SHEETS_SPREADSHEET_ID", "").strip()
        access_token = _get_access_token()
        data = _api_get(access_token, spreadsheet_id, "G2:G")
        return {row[0].strip() for row in data.get("values", []) if row and row[0].strip()}
    if dest == "csv":
        import pathlib
        path = pathlib.Path(CSV_FILE) if CSV_FILE else None
        if not path or not path.exists():
            return set()
        rows = _load_csv_dict_rows(path)
        return {
            r
            for row in rows
            if (
                r := _csv_dict_field(
                    row,
                    "Entry Reference ID",
                    "Entry Reference",
                    "entry reference id",
                    "entry reference",
                    "Reference",
                    "reference",
                    "Ref",
                    "ref",
                    "Transaction ID",
                    "End to End ID",
                )
            )
        }
    if dest == "actual":
        if not ACTUAL_ENABLED:
            return set()
        refs = set()
        with Actual(base_url=ACTUAL_URL, password=ACTUAL_PASSWORD,
                    file=_current_actual_sync_id(), data_dir="/data/actual-cache") as actual:
            account = get_or_create_account(actual.session, ACTUAL_ACCOUNT)
            for txn in get_transactions(actual.session, account=account):
                raw_ref = getattr(txn, "financial_id", None) or getattr(txn, "imported_id", None)
                if raw_ref:
                    refs.add(str(raw_ref))
        return refs
    return set()


def _sheets_connected_email() -> str:
    token_file = str(os.environ.get("GOOGLE_TOKEN_FILE", "/data/gmail-oauth.json")).strip() or "/data/gmail-oauth.json"
    try:
        payload = json.loads(pathlib.Path(token_file).read_text(encoding="utf-8"))
    except Exception:
        return ""
    return str(payload.get("email", "")).strip()


def _validate_sheets_write_access() -> None:
    """Fail fast when OAuth user cannot read/write target spreadsheet."""
    from sheets_sync import _get_access_token, _api_get

    spreadsheet_id = str(os.environ.get("SHEETS_SPREADSHEET_ID", "")).strip()
    if not spreadsheet_id:
        raise RuntimeError("Google Sheets spreadsheet id is empty.")

    access_token = _get_access_token()
    try:
        # Read test is enough to detect missing sharing / wrong account quickly.
        _api_get(access_token, spreadsheet_id, "A1:A1")
    except Exception as exc:
        response_text = ""
        response = getattr(exc, "response", None)
        if response is not None:
            try:
                response_text = str(response.text or "")
            except Exception:
                response_text = ""
        raw = f"{exc} {response_text}"
        if "insufficient authentication scopes" in raw.lower() or "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in raw:
            raise RuntimeError(
                "Google OAuth token missing Sheets scope. Reconnect Google in Step 3 "
                "and grant 'See, edit, create, and delete all your Google Sheets spreadsheets'."
            ) from exc
        connected_email = _sheets_connected_email()
        share_hint = f" Share this spreadsheet with {connected_email} as Editor." if connected_email else ""
        raise RuntimeError(
            f"Google Sheets access denied for spreadsheet {spreadsheet_id}.{share_hint} ({exc})"
        ) from exc


def _normalize_push_period(period: str) -> str:
    value = str(period or "").strip().lower()
    return value if value in {"all", "30d", "2m", "3m"} else "all"


def _subtract_calendar_months(base_date: datetime.date, months: int) -> datetime.date:
    year = base_date.year
    month = base_date.month - months
    while month <= 0:
        month += 12
        year -= 1
    max_day = calendar.monthrange(year, month)[1]
    return datetime.date(year, month, min(base_date.day, max_day))


def _push_period_start(period: str) -> datetime.date | None:
    today = datetime.date.today()
    normalized = _normalize_push_period(period)
    if normalized == "30d":
        return today - datetime.timedelta(days=30)
    if normalized == "2m":
        return _subtract_calendar_months(today, 2)
    if normalized == "3m":
        return _subtract_calendar_months(today, 3)
    return None


def _coerce_push_date(value) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for parser in (
        lambda raw: datetime.date.fromisoformat(raw[:10]),
        lambda raw: datetime.datetime.fromisoformat(raw).date(),
        lambda raw: datetime.datetime.strptime(raw, "%d/%m/%Y").date(),
    ):
        try:
            return parser(text)
        except Exception:
            continue
    return None


def run_push(from_dest: str, to_dest: str, period: str = "all") -> bool:
    """Push transactions from one destination to another, skipping duplicates.

    from_dest / to_dest: "actual" | "notion" | "airtable" | "sheets" | "csv"
    """
    from_dest = str(from_dest or "").strip().lower()
    to_dest = str(to_dest or "").strip().lower()
    period = _normalize_push_period(period)
    _airtable_reset_runtime_cache()
    log.info("Push: %s → %s (%s)", from_dest, to_dest, period)

    # Read source
    # Airtable push should read all mapped rows (account mismatches included).
    # Bank routing is handled by the orchestrator + per-row account propagation.
    airtable_ignore_account = (from_dest == "airtable")
    readers = {"actual": _push_read_actual, "notion": _push_read_notion,
               "airtable": (lambda: _push_read_airtable(ignore_account_filter=airtable_ignore_account)),
               "sheets": _push_read_sheets, "csv": _push_read_csv}
    if from_dest not in readers:
        log.error("Push: unknown source '%s'", from_dest)
        return False
    if to_dest not in readers:
        log.error("Push: unknown destination '%s'", to_dest)
        return False
    if from_dest == to_dest:
        log.error("Push: source and destination are the same")
        return False

    if from_dest == "notion" and not notion_enabled():
        log.error("Push: Notion is not configured in this container.")
        return False
    if from_dest == "airtable" and not airtable_enabled():
        log.error("Push: Airtable is not configured in this container.")
        return False
    if from_dest == "sheets" and not SHEETS_ENABLED:
        log.error("Push: Google Sheets is not configured in this container (missing SHEETS_SPREADSHEET_ID).")
        return False
    if from_dest == "csv":
        import pathlib as _pl_csv
        if not str(CSV_FILE or "").strip():
            log.error("Push: CSV is not configured (CSV_FILE empty). Enable CSV export and regenerate compose.")
            return False
        if not _pl_csv.Path(CSV_FILE).exists():
            log.error("Push: CSV file not found at %s (check the csv folder path in the wizard).", CSV_FILE)
            return False

    if to_dest == "notion" and not notion_enabled():
        log.error("Push: Notion is not configured in this container.")
        return False
    if to_dest == "airtable" and not airtable_enabled():
        log.error("Push: Airtable is not configured in this container.")
        return False
    if to_dest == "sheets" and not SHEETS_ENABLED:
        log.error(
            "Push: Google Sheets is not configured in this container. "
            "Save a Sheet URL in the wizard, generate docker-compose, restart sync, then retry."
        )
        return False
    if to_dest == "csv" and not str(CSV_FILE or "").strip():
        log.error("Push: CSV is not configured in this container.")
        return False

    if to_dest == "sheets":
        try:
            _validate_sheets_write_access()
        except Exception as e:
            log.error("Push: %s", e)
            return False

    try:
        transactions = readers[from_dest]()
    except Exception as e:
        log.error("Push: failed to read from %s: %s", from_dest, e)
        return False

    period_start = _push_period_start(period)
    if period_start is not None:
        original_count = len(transactions)
        transactions = [
            txn for txn in transactions
            if (_coerce_push_date(txn.get("date")) or datetime.date.min) >= period_start
        ]
        log.info(
            "Push: kept %d of %d transactions for period %s (from %s)",
            len(transactions),
            original_count,
            period,
            period_start.isoformat(),
        )

    log.info("Push: read %d transactions from %s", len(transactions), from_dest)
    if not transactions and from_dest == "csv":
        log.warning(
            "Push: CSV parsed 0 transactions — check column headers (Date, Amount, Payee, …) and date formats."
        )

    # Pre-fetch existing refs in destination to minimise API calls.
    if to_dest == "actual":
        existing_refs = set()
    else:
        try:
            existing_refs = _push_get_existing_refs(to_dest)
        except Exception as e:
            log.warning("Push: could not pre-fetch refs from %s (%s) — dedup relies on destination write", to_dest, e)
            existing_refs = set()

    log.info("Push: %d transactions already in %s", len(existing_refs), to_dest)

    written = skipped = errors = skipped_no_ref = 0

    # For writing to Actual we need a persistent connection
    actual_ctx = actual_obj = actual_account = None
    actual_accounts_cache = {}

    def _open_actual_with_retry(max_attempts: int = 3):
        # Push is an interactive action: fail fast on rate-limit so UI does not
        # stay in 'Pushing' for many minutes.
        delays = [3, 6, 10]
        last_error = None
        relink_attempted = False
        for attempt in range(1, max_attempts + 1):
            try:
                ctx = Actual(
                    base_url=ACTUAL_URL,
                    password=ACTUAL_PASSWORD,
                    file=_current_actual_sync_id(),
                    data_dir="/data/actual-cache",
                )
                obj = ctx.__enter__()
                account = get_or_create_account(obj.session, ACTUAL_ACCOUNT)
                return ctx, obj, account
            except Exception as exc:
                last_error = exc
                if _is_missing_actual_file_error(exc) and not relink_attempted:
                    relink_attempted = True
                    recovered_sync_id = ""
                    try:
                        recovered_sync_id = _recover_actual_sync_id()
                    except Exception as recover_exc:
                        log.warning("Push: failed to discover replacement Actual Sync ID: %s", recover_exc)
                    if recovered_sync_id and recovered_sync_id != _current_actual_sync_id():
                        log.warning(
                            "Push: Actual file id '%s' missing. Auto-relinked to '%s'.",
                            _current_actual_sync_id(),
                            recovered_sync_id,
                        )
                        _set_current_actual_sync_id(recovered_sync_id)
                        _persist_actual_sync_id(recovered_sync_id)
                        continue
                message = str(exc).lower()
                is_rate_limited = "429" in message or "too many requests" in message or "too-many-requests" in message
                if not is_rate_limited or attempt >= max_attempts:
                    break
                wait_s = delays[min(attempt - 1, len(delays) - 1)]
                log.warning("Push: Actual login rate-limited (attempt %d/%d). Retrying in %ds...", attempt, max_attempts, wait_s)
                time.sleep(wait_s)
        raise last_error

    if to_dest == "actual" and ACTUAL_ENABLED:
        try:
            actual_ctx, actual_obj, actual_account = _open_actual_with_retry()
            actual_accounts_cache[ACTUAL_ACCOUNT] = actual_account
            # In push mode, dedup for Actual must be strict on imported_id only.
            for account_obj in get_accounts(actual_obj.session):
                try:
                    actual_accounts_cache[str(account_obj.name)] = account_obj
                    for existing_txn in get_transactions(actual_obj.session, account=account_obj):
                        existing_ref = getattr(existing_txn, "financial_id", None) or getattr(existing_txn, "imported_id", None)
                        if existing_ref:
                            existing_refs.add(str(existing_ref).strip())
                except Exception:
                    continue
        except Exception as e:
            log.error("Push: cannot open Actual Budget: %s", e)
            return False

    try:
        for txn in transactions:
            try:
                # Push dedup must be anchored to Entry Reference only.
                # If a source row has no ref, skip it to avoid accidental duplicates.
                ref = txn["ref"]
                if not ref and from_dest == "airtable":
                    # Allow manual Airtable rows without Entry Reference using a
                    # deterministic fallback id.
                    ref = txn.get("ext_id", "")
                if not ref:
                    skipped_no_ref += 1
                    continue
                already_exists = ref in existing_refs
                if already_exists:
                    skipped += 1
                    continue

                source_account = str(txn.get("account") or "").strip() if from_dest in {"airtable", "csv", "sheets"} else ""
                mapped_account_name = source_account or ACCOUNT_NAME

                if to_dest == "notion":
                    if not _write_notion(txn["ext_id"], txn["date"], txn["amount"], txn["payee"],
                                         txn["notes"], txn["status"], txn["cleared"], ref, txn["currency"],
                                         account_name=mapped_account_name):
                        errors += 1
                        continue
                    existing_refs.add(ref)
                    written += 1
                    continue
                elif to_dest == "airtable":
                    ok_write = _write_airtable(txn["ext_id"], txn["date"], txn["amount"], txn["payee"],
                                               txn["notes"], txn["currency"], txn["status"], txn["cleared"], ref,
                                               account_name=mapped_account_name)
                elif to_dest == "sheets":
                    sheet_out = _write_sheets(txn["ext_id"], txn["date"], txn["amount"], txn["payee"],
                                              txn["notes"], txn["currency"], txn["status"], txn["cleared"], ref,
                                              account_name=mapped_account_name)
                    if sheet_out is False:
                        errors += 1
                        continue
                    if sheet_out is None:
                        skipped += 1
                        continue
                    existing_refs.add(ref)
                    written += 1
                    continue
                elif to_dest == "csv":
                    ok_write = _write_csv(txn["ext_id"], txn["date"], txn["amount"], txn["payee"],
                                          txn["notes"], txn["currency"], txn["status"], txn["cleared"], ref,
                                          account_name=mapped_account_name)
                elif to_dest == "actual" and actual_obj and actual_account:
                    target_account_name = mapped_account_name or ACTUAL_ACCOUNT
                    target_account = actual_accounts_cache.get(target_account_name)
                    if target_account is None:
                        target_account = get_or_create_account(actual_obj.session, target_account_name)
                        actual_accounts_cache[target_account_name] = target_account
                    create_transaction(
                        actual_obj.session,
                        txn["date"],
                        target_account,
                        txn["payee"],
                        txn["notes"],
                        category=None,
                        amount=txn["amount"],
                        imported_id=ref,
                        cleared=bool(txn.get("cleared", False)),
                    )
                    actual_obj.session.flush()
                    existing_refs.add(ref)
                    written += 1
                    continue

                if to_dest in ("airtable", "csv"):
                    if not ok_write:
                        errors += 1
                        continue
                elif to_dest not in ("notion", "actual", "airtable", "sheets", "csv"):
                    log.error("Push: unhandled destination %r", to_dest)
                    errors += 1
                    continue
                existing_refs.add(ref)
                written += 1
            except Exception as e:
                log.warning("Push: error writing %s: %s", txn.get("ref"), e)
                errors += 1
        if to_dest == "actual" and actual_obj and written > 0:
            actual_obj.commit()
    finally:
        if actual_ctx:
            try:
                actual_ctx.__exit__(None, None, None)
            except Exception:
                pass

    if skipped_no_ref:
        log.warning("Push: %d transactions skipped — no entry reference (pre-fix data)", skipped_no_ref)
    log.info(
        "Push done: %d written, %d updated existing, %d skipped (already existed), %d errors",
        written,
        0,
        skipped,
        errors,
    )
    return errors == 0


def _next_sync_from_daily_anchor(now: datetime.datetime, daily_time: str, interval_hours: int) -> datetime.datetime:
    hour_text, minute_text = daily_time.split(":", 1)
    anchor = now.replace(
        hour=int(hour_text),
        minute=int(minute_text),
        second=0,
        microsecond=0,
    )
    if anchor > now:
        anchor -= datetime.timedelta(hours=interval_hours)
    next_run = anchor + datetime.timedelta(hours=interval_hours)
    while next_run <= now:
        next_run += datetime.timedelta(hours=interval_hours)
    return next_run


def _sleep_until(target: datetime.datetime) -> None:
    while True:
        remaining_seconds = (target - datetime.datetime.now()).total_seconds()
        if remaining_seconds <= 0:
            return
        time.sleep(min(60, max(1, int(remaining_seconds))))


def run_scheduler() -> None:
    if SYNC_DAILY_TIME:
        log.info("Starting scheduler (daily anchor %s, every %dh)", SYNC_DAILY_TIME, SYNC_HOURS)
        while True:
            now = datetime.datetime.now()
            next_run = _next_sync_from_daily_anchor(now, SYNC_DAILY_TIME, SYNC_HOURS)
            log.info("Next scheduled sync at %s", next_run.strftime("%Y-%m-%d %H:%M:%S"))
            _sleep_until(next_run)
            run_sync()
    else:
        log.info("Starting scheduler (every %dh)", SYNC_HOURS)
        run_sync()
        schedule.every(SYNC_HOURS).hours.do(run_sync)
        while True:
            schedule.run_pending()
            time.sleep(60)


if __name__ == "__main__":
    import sys
    if "--backfill" in sys.argv:
        run_backfill()
    elif any(a.startswith("--push-from=") for a in sys.argv):
        from_dest = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--push-from="))
        to_dest   = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--push-to=")), "")
        period    = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--push-period=")), "all")
        if not to_dest:
            log.error("--push-to= required")
            sys.exit(1)
        ok = run_push(from_dest, to_dest, period)
        if not ok:
            sys.exit(1)
    else:
        run_scheduler()
