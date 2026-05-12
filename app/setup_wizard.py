#!/usr/bin/env python3
"""Local browser-based setup wizard for SyncBank."""

from __future__ import annotations

import argparse
import base64
import copy
import datetime as dt
import html
import json
import os
import shutil
import sys
import threading
import time
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import requests
import licence as _licence

from enable_banking import (
    DEFAULT_REDIRECT_URL,
    exchange_code,
    fetch_aspsps,
    parse_redirect_result,
    request_authorisation,
    resolve_account_uid,
    summarize_accounts,
)
from gmail_auth import (
    build_google_auth_url,
    exchange_google_code,
    fetch_google_email,
    gmail_auth_status,
    load_google_client_config,
    load_google_client_config_from_payload,
    save_google_oauth_token,
)
from syncbank_paths import resolve_config_dir

APP_DIR = Path(__file__).resolve().parent
ROOT_DIR = APP_DIR.parent
LEGACY_DATA_DIR = ROOT_DIR / "data"
DATA_DIR = resolve_config_dir(ROOT_DIR)
BANK_DATA_ROOT = DATA_DIR / "Data"
BANK_DATA_ROOT_NAME = BANK_DATA_ROOT.name
LEGACY_BANK_DATA_ROOT = ROOT_DIR / "Data"
ACTUAL_DATA_ROOT = DATA_DIR / "actual-data"
LEGACY_ACTUAL_DATA_ROOT = ROOT_DIR / "actual-data"
ACTUAL_IMAGE = str(os.environ.get("SYNCBANK_ACTUAL_IMAGE", "actualbudget/actual-server:latest")).strip() or "actualbudget/actual-server:latest"
ACTUAL_VOLUME_NAME = "syncbank-actual-data"
ACTUAL_LEGACY_VOLUME_NAMES = (
    "sync-bank_syncbank-actual-data",
    "actual-data",
    "actual-budget-data",
)
VERSION_FILE = ROOT_DIR / "version.json"
CONFIG_FILE = DATA_DIR / "config.json"
MASTER_KEY_FILE = DATA_DIR / "private.pem"
DRAFT_FILE = DATA_DIR / ".setup-wizard.json"
UI_DRAFT_FILE = DATA_DIR / ".wizard-ui-draft.json"
COMPOSE_FILE = ROOT_DIR / "docker-compose.yml"
LOCAL_COMPOSE_FILE = COMPOSE_FILE  # alias — everything points to the single file now
LEGACY_COMPOSE_FILE = COMPOSE_FILE  # alias — backwards compat
LEGACY_REMINDER_FILE = ROOT_DIR / "syncbank-renewals.ics"
REMINDER_FILE = DATA_DIR / "syncbank-renewals.ics"
GOOGLE_CLIENT_ROOT_FILE = ROOT_DIR / "google-oauth-client.json"
GOOGLE_CLIENT_DATA_FILE = DATA_DIR / "google-oauth-client.json"
GOOGLE_AUTH_STATE_FILE = DATA_DIR / ".gmail-auth-state.json"
GOOGLE_TOKEN_FILE = DATA_DIR / "gmail-oauth.json"
HTML_FILE = APP_DIR / "wizard" / "index.html"
LICENCE_HTML_FILE = APP_DIR / "wizard" / "licence.html"
PUBLIC_REDIRECT_ENV_VALUE = str(os.environ.get("EB_PUBLIC_REDIRECT_URL", "")).strip()
PUBLIC_REDIRECT_FALLBACK_URL = (
    PUBLIC_REDIRECT_ENV_VALUE
    or DEFAULT_REDIRECT_URL
)
USE_PUBLIC_REDIRECT_PRIMARY = bool(PUBLIC_REDIRECT_ENV_VALUE)

COMMON_REQUIRED_FIELDS = (
    "actual_url",
    "actual_password",
    "actual_sync_id",
    "eb_application_id",
)

DEFAULT_COMMON_CONFIG = {
    "wizard_url": "http://localhost:3030",
    "actual_url": "http://actual-budget:5006",
    "actual_password": "",
    "actual_sync_id": "",
    "eb_application_id": "",
    "sync_daily_time": "08:00",
    "sync_interval_hours": "24",
    "sync_timezone": "UTC",
    "initial_sync_days": "30",
    "account_holder_name": "",
    "notify_email": "",
    "smtp_user": "",
    "smtp_password": "",
    "notion_api_key": "",
    "notion_database_id": "",
    "airtable_access_token": "",
    "airtable_base_id": "",
    "airtable_table_id": "",
    "airtable_field_title": "",
    "airtable_field_amount": "",
    "airtable_field_date": "",
    "airtable_field_account": "",
    "airtable_field_currency": "",
    "airtable_field_payee": "",
    "airtable_field_notes": "",
    "airtable_field_status": "",
    "airtable_field_cleared": "",
    "airtable_field_entry_ref": "",
    "sheets_spreadsheet_id": "",
    "csv_folder": "",
    "csv_format": "standard",
}

TIMEZONE_ALIAS_MAP = {
    "CET": "Europe/Rome",
    "CEST": "Europe/Rome",
    "GMT": "UTC",
}


DEFAULT_BANK_CONFIG = {
    "bank_name": "",
    "bank_country": "",
    "eb_psu_type": "personal",
    "custom_label": "",
}

PERSISTED_BANK_FIELDS = (
    "bank_name",
    "bank_country",
    "eb_psu_type",
    "custom_label",
    "actual_account",
    "resolved_actual_account",
    "selected_account_summary",
    "runtime",
    "status",
)


def _load_notion_props_from_compose() -> None:
    """Seed NOTION_PROP_* env vars from ALL config sources (compose files AND
    .env.bank-* files) so the wizard validator uses the same property names
    that sync.py will use at runtime."""
    import re as _re
    # Pattern for inline env vars in docker-compose YAML
    yaml_pattern = _re.compile(r'^\s*(NOTION_PROP_\w+|NOTION_NOTES_FROM|NOTION_BANK_\w+):\s*(.*)$')
    # Pattern for KEY=VALUE in .env files
    env_pattern = _re.compile(r'^(NOTION_PROP_\w+|NOTION_NOTES_FROM|NOTION_BANK_\w+)=(.*)$')

    def _parse_yaml_env_value(raw: str) -> str:
        """Parse a YAML scalar used in docker-compose env blocks.

        Handles quoted JSON payloads (including single-quoted strings with
        internal double-quotes) and strips inline comments outside quotes.
        """
        value_chars: list[str] = []
        in_single = False
        in_double = False
        escaped = False
        for ch in raw.strip():
            if ch == "#" and not in_single and not in_double:
                break
            if ch == "\\" and in_double and not escaped:
                escaped = True
                value_chars.append(ch)
                continue
            if ch == "'" and not in_double and not escaped:
                in_single = not in_single
                value_chars.append(ch)
                continue
            if ch == '"' and not in_single and not escaped:
                in_double = not in_double
                value_chars.append(ch)
                continue
            value_chars.append(ch)
            escaped = False

        value = "".join(value_chars).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            quote = value[0]
            inner = value[1:-1]
            if quote == "'":
                return inner.replace("''", "'")
            try:
                return str(json.loads(value))
            except json.JSONDecodeError:
                return inner.replace('\\"', '"').replace("\\\\", "\\")
        return value

    # Read from ALL compose files (don't stop at first — local may have no inline vars)
    for compose_path in (LEGACY_COMPOSE_FILE, LOCAL_COMPOSE_FILE):
        if not compose_path.exists():
            continue
        for line in compose_path.read_text().splitlines():
            m = yaml_pattern.match(line)
            if m:
                key = m.group(1).strip()
                value = _parse_yaml_env_value(m.group(2))
                if key not in os.environ:
                    os.environ[key] = value

    # Also read from .env.bank-* files (only the first one — they share Notion config)
    env_files = sorted(ROOT_DIR.glob(".env.bank-*"))
    if not env_files:
        single = ROOT_DIR / ".env"
        if single.exists():
            env_files = [single]
    for env_path in env_files[:1]:
        for line in env_path.read_text().splitlines():
            m = env_pattern.match(line)
            if m:
                key = m.group(1).strip()
                value = parse_env_value(m.group(2).strip())
                if key not in os.environ:
                    os.environ[key] = value


def quote_env(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def save_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n")


def ensure_persistent_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    if DATA_DIR.resolve() == LEGACY_DATA_DIR.resolve():
        return

    legacy_files = (
        "config.json",
        "private.pem",
        ".setup-wizard.json",
        "google-oauth-client.json",
        ".gmail-auth-state.json",
        "gmail-oauth.json",
    )
    for filename in legacy_files:
        source = LEGACY_DATA_DIR / filename
        target = DATA_DIR / filename
        if source.exists() and not target.exists():
            shutil.copy2(source, target)

    licence_candidates = (
        LEGACY_DATA_DIR / ".licence.json",
        LEGACY_DATA_DIR / "licence.json",
    )
    licence_target = DATA_DIR / ".licence.json"
    for source in licence_candidates:
        if source.exists() and not licence_target.exists():
            shutil.copy2(source, licence_target)
            break

    for source in sorted(LEGACY_DATA_DIR.glob("bank-session-*.json")):
        target = DATA_DIR / source.name
        if not target.exists():
            shutil.copy2(source, target)

    if GOOGLE_CLIENT_ROOT_FILE.exists() and not GOOGLE_CLIENT_DATA_FILE.exists():
        shutil.copy2(GOOGLE_CLIENT_ROOT_FILE, GOOGLE_CLIENT_DATA_FILE)

    if LEGACY_REMINDER_FILE.exists() and not REMINDER_FILE.exists():
        shutil.copy2(LEGACY_REMINDER_FILE, REMINDER_FILE)


def build_persisted_setup(payload: dict[str, Any]) -> dict[str, Any]:
    raw_common = payload.get("common_config", {}) if isinstance(payload, dict) else {}
    common = recover_common_config(raw_common if isinstance(raw_common, dict) else {})

    raw_banks = payload.get("banks", []) if isinstance(payload, dict) else []
    banks: list[dict[str, Any]] = []
    total = len(raw_banks) if isinstance(raw_banks, list) else 0
    for index, raw_bank in enumerate(raw_banks if isinstance(raw_banks, list) else []):
        if not isinstance(raw_bank, dict):
            continue
        bank: dict[str, Any] = {}
        for key in PERSISTED_BANK_FIELDS:
            if key in raw_bank:
                bank[key] = copy.deepcopy(raw_bank[key])
        if "runtime" not in bank:
            bank["runtime"] = runtime_names(total, index)
        if "status" not in bank:
            bank["status"] = "complete"
        banks.append(bank)

    return {
        "common_config": common,
        "banks": banks,
    }


def load_saved_config() -> dict[str, Any] | None:
    ensure_persistent_data_dir()
    payload = load_json(CONFIG_FILE)
    if not payload or not payload.get("banks"):
        return None
    persisted = build_persisted_setup(payload)
    return {
        "source": "config_json",
        "common_config": persisted["common_config"],
        "banks": persisted["banks"],
    }


def save_saved_config(payload: dict[str, Any]) -> None:
    ensure_persistent_data_dir()
    save_json(CONFIG_FILE, build_persisted_setup(payload))


def save_draft(payload: dict[str, Any]) -> None:
    ensure_persistent_data_dir()
    save_json(DRAFT_FILE, payload)
    if payload.get("banks"):
        save_saved_config(payload)


def load_ui_draft() -> dict[str, Any]:
    ensure_persistent_data_dir()
    payload = load_json(UI_DRAFT_FILE)
    return payload if isinstance(payload, dict) else {}


def save_ui_draft(payload: dict[str, Any]) -> None:
    ensure_persistent_data_dir()
    cleaned = payload if isinstance(payload, dict) else {}
    if cleaned:
        save_json(UI_DRAFT_FILE, cleaned)
        return
    if UI_DRAFT_FILE.exists():
        UI_DRAFT_FILE.unlink()


def load_app_version() -> str:
    payload = load_json(VERSION_FILE)
    version = str(payload.get("version", "")).strip()
    return version or "3.0.0"


ensure_persistent_data_dir()
APP_VERSION = load_app_version()


def parse_env_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return str(json.loads(value))
        except json.JSONDecodeError:
            return value[1:-1]
    return value


def parse_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = parse_env_value(value)
    return env


def pick_common_config(env: dict[str, str]) -> dict[str, str]:
    return {
        "wizard_url": str(env.get("WIZARD_URL", DEFAULT_COMMON_CONFIG["wizard_url"])).strip(),
        "actual_url": str(env.get("ACTUAL_URL", DEFAULT_COMMON_CONFIG["actual_url"])).strip(),
        "actual_password": str(env.get("ACTUAL_PASSWORD", "")).strip(),
        "actual_sync_id": str(env.get("ACTUAL_SYNC_ID", "")).strip(),
        "eb_application_id": str(env.get("EB_APPLICATION_ID", "")).strip(),
        "sync_daily_time": str(env.get("SYNC_DAILY_TIME", DEFAULT_COMMON_CONFIG["sync_daily_time"])).strip(),
        "sync_interval_hours": str(env.get("SYNC_INTERVAL_HOURS", DEFAULT_COMMON_CONFIG["sync_interval_hours"])).strip(),
        "sync_timezone": normalize_timezone_value(str(env.get("TZ", env.get("SYNC_TIMEZONE", DEFAULT_COMMON_CONFIG["sync_timezone"]))).strip()),
        "initial_sync_days": str(env.get("INITIAL_SYNC_DAYS", DEFAULT_COMMON_CONFIG["initial_sync_days"])).strip(),
        "account_holder_name": str(env.get("ACCOUNT_HOLDER_NAME", "")).strip(),
        "notify_email": str(env.get("NOTIFY_EMAIL", "")).strip(),
        "smtp_user": str(env.get("SMTP_USER", "")).strip(),
        "smtp_password": str(env.get("SMTP_PASSWORD", env.get("SMTP_PASS", ""))).strip(),
        "notion_api_key": str(env.get("NOTION_API_KEY", "")).strip(),
        "notion_database_id": str(env.get("NOTION_DATABASE_ID", "")).strip(),
        "airtable_access_token": str(env.get("AIRTABLE_ACCESS_TOKEN", "")).strip(),
        "airtable_base_id": str(env.get("AIRTABLE_BASE_ID", "")).strip(),
        "airtable_table_id": str(env.get("AIRTABLE_TABLE_ID", "")).strip(),
        "airtable_field_title": str(env.get("AIRTABLE_FIELD_TITLE", "")).strip(),
        "airtable_field_amount": str(env.get("AIRTABLE_FIELD_AMOUNT", "")).strip(),
        "airtable_field_date": str(env.get("AIRTABLE_FIELD_DATE", "")).strip(),
        "airtable_field_account": str(env.get("AIRTABLE_FIELD_ACCOUNT", "")).strip(),
        "airtable_field_currency": str(env.get("AIRTABLE_FIELD_CURRENCY", "")).strip(),
        "airtable_field_payee": str(env.get("AIRTABLE_FIELD_PAYEE", "")).strip(),
        "airtable_field_notes": str(env.get("AIRTABLE_FIELD_NOTES", "")).strip(),
        "airtable_field_status": str(env.get("AIRTABLE_FIELD_STATUS", "")).strip(),
        "airtable_field_cleared": str(env.get("AIRTABLE_FIELD_CLEARED", "")).strip(),
        "airtable_field_entry_ref": str(env.get("AIRTABLE_FIELD_ENTRY_REF", "")).strip(),
        "sheets_spreadsheet_id": str(env.get("SHEETS_SPREADSHEET_ID", "")).strip(),
        "csv_folder": str(env.get("CSV_FOLDER", "")).strip(),
        "csv_format": str(env.get("CSV_FORMAT", DEFAULT_COMMON_CONFIG["csv_format"])).strip() or DEFAULT_COMMON_CONFIG["csv_format"],
    }


def merge_common_config_candidates(candidates: list[dict[str, str]]) -> dict[str, str]:
    if not candidates:
        return {key: str(default).strip() for key, default in DEFAULT_COMMON_CONFIG.items()}
    merged = dict(candidates[0])
    for cand in candidates[1:]:
        for key in DEFAULT_COMMON_CONFIG.keys():
            if not str(merged.get(key, "")).strip() and str(cand.get(key, "")).strip():
                merged[key] = str(cand.get(key, "")).strip()
    for key, default in DEFAULT_COMMON_CONFIG.items():
        merged.setdefault(key, str(default).strip())
    return merged


def latest_session_application_id() -> str:
    sessions: list[tuple[float, str]] = []
    for path in DATA_DIR.glob("bank-session-*.json"):
        try:
            payload = load_json(path)
            app_id = str(payload.get("eb_application_id", "")).strip()
            if app_id:
                sessions.append((path.stat().st_mtime, app_id))
        except Exception:
            continue
    if not sessions:
        return ""
    sessions.sort(key=lambda item: item[0], reverse=True)
    return sessions[0][1]


def recover_common_config(common: dict[str, str]) -> dict[str, str]:
    merged = {key: str(common.get(key, "")).strip() for key in DEFAULT_COMMON_CONFIG.keys()}
    if not merged.get("eb_application_id"):
        recovered_app_id = latest_session_application_id()
        if recovered_app_id:
            merged["eb_application_id"] = recovered_app_id
    if not merged.get("notify_email") and merged.get("smtp_user"):
        merged["notify_email"] = merged["smtp_user"]
    for key, default in DEFAULT_COMMON_CONFIG.items():
        merged.setdefault(key, str(default).strip())
    return merged


def fill_missing_common_from_saved(
    current_common: dict[str, Any],
    saved_common: dict[str, Any] | None,
) -> dict[str, str]:
    current = recover_common_config(current_common if isinstance(current_common, dict) else {})
    saved = recover_common_config(saved_common if isinstance(saved_common, dict) else {})
    for key in DEFAULT_COMMON_CONFIG.keys():
        if not str(current.get(key, "")).strip() and str(saved.get(key, "")).strip():
            current[key] = str(saved.get(key, "")).strip()
    return current


def normalize_timezone_value(raw_tz: str) -> str:
    tz = str(raw_tz or "").strip()
    if not tz:
        return DEFAULT_COMMON_CONFIG["sync_timezone"]

    alias = TIMEZONE_ALIAS_MAP.get(tz.upper())
    if alias:
        tz = alias

    try:
        ZoneInfo(tz)
        return tz
    except Exception:
        return DEFAULT_COMMON_CONFIG["sync_timezone"]


def pick_bank_config(env: dict[str, str]) -> dict[str, str]:
    actual_account = str(env.get("ACTUAL_ACCOUNT", "")).strip()
    bank_label = str(env.get("BANK_LABEL", "")).strip()
    bank_name = str(env.get("EB_BANK_NAME", "")).strip()
    return {
        "bank_name": bank_name or actual_account,
        "bank_country": str(env.get("EB_BANK_COUNTRY", "")).strip(),
        "eb_psu_type": str(env.get("EB_PSU_TYPE", DEFAULT_BANK_CONFIG["eb_psu_type"])).strip() or "personal",
        "actual_account": actual_account,
        "custom_label": bank_label,
    }


def generated_env_files(root_dir: Path) -> list[Path]:
    multi_envs = sorted(root_dir.glob(".env.bank-*"))
    if multi_envs:
        return multi_envs
    single_env = root_dir / ".env"
    if single_env.exists():
        return [single_env]
    return []


def load_saved_generated_setup(root_dir: Path = ROOT_DIR) -> dict[str, Any] | None:
    env_files = generated_env_files(root_dir)
    if not env_files:
        return None

    env_payloads = [parse_env_file(path) for path in env_files]
    common_candidates = [pick_common_config(env) for env in env_payloads]

    banks: list[dict[str, str]] = []
    for env in env_payloads:
        bank = pick_bank_config(env)
        if bank["bank_name"]:
            banks.append(bank)
    if not banks:
        return None

    return {
        "source": "generated",
        "common_config": recover_common_config(merge_common_config_candidates(common_candidates)),
        "banks": banks,
    }


def parse_legacy_compose_services(compose_file: Path) -> list[dict[str, str]]:
    """Parse bank services from docker-compose.yml.

    Detects any service that has an environment block with EB_APPLICATION_ID,
    regardless of service name (bank-1, syncbank, etc.).
    """
    services: list[dict[str, str]] = []
    current_name = ""
    current_env: dict[str, str] | None = None
    in_environment = False
    current_data_dir = ""

    for raw_line in compose_file.read_text().splitlines():
        service_match = re.match(r"^  ([A-Za-z0-9._-]+):\s*$", raw_line)
        if service_match:
            if current_env is not None:
                current_env["_service_name"] = current_name
                current_env["_data_dir"] = current_data_dir
                services.append(current_env)
            current_name = service_match.group(1)
            # Track all services; filter by EB_APPLICATION_ID later
            current_env = {}
            current_data_dir = ""
            in_environment = False
            continue

        if not current_name:
            continue

        if re.match(r"^    environment:\s*$", raw_line):
            in_environment = True
            continue

        if re.match(r"^    [A-Za-z0-9._-]+:\s*$", raw_line):
            in_environment = False
            continue

        # Capture data volume mapping (e.g. "- ./data:/data")
        vol_match = re.match(r"^\s+-\s+\./([^:]+):/data\s*$", raw_line)
        if vol_match and current_env is not None:
            current_data_dir = vol_match.group(1)

        if not in_environment or current_env is None:
            continue

        env_match = re.match(r'^      ([A-Za-z0-9_]+):\s*(.*?)\s*(?:#.*)?$', raw_line)
        if env_match:
            current_env[env_match.group(1)] = parse_env_value(env_match.group(2))

    if current_env is not None:
        current_env["_service_name"] = current_name
        current_env["_data_dir"] = current_data_dir
        services.append(current_env)

    return [
        service
        for service in services
        if service.get("EB_APPLICATION_ID")
        or service.get("EB_BANK_NAME")
        or service.get("ACTUAL_ACCOUNT")
    ]


def parse_actual_host_port_from_compose(compose_file: Path) -> int | None:
    """Extract published Actual host port from docker-compose.yml (e.g. 5005:5006)."""
    if not compose_file.exists():
        return None
    text = compose_file.read_text()
    block_match = re.search(
        r"^  actual-budget:\s*$\n(.*?)(?=^  [A-Za-z0-9._-]+:\s*$|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    if not block_match:
        return None
    block = block_match.group(1)
    port_match = re.search(
        r'^\s*-\s*["\']?(\d+)\s*:\s*5006["\']?\s*$',
        block,
        re.MULTILINE,
    )
    if not port_match:
        return None
    try:
        port = int(port_match.group(1))
    except Exception:
        return None
    if 1 <= port <= 65535:
        return port
    return None


def load_saved_legacy_setup(compose_file: Path = LEGACY_COMPOSE_FILE) -> dict[str, Any] | None:
    if not compose_file.exists():
        return None

    services = parse_legacy_compose_services(compose_file)
    if not services:
        return None

    banks: list[dict[str, Any]] = []
    for env in services:
        bank: dict[str, Any] = pick_bank_config(env)
        if bank["bank_name"]:
            # Preserve runtime info from compose (service name + data dir)
            svc_name = env.get("_service_name", "")
            data_dir = env.get("_data_dir", "")
            if svc_name and data_dir:
                bank["runtime"] = {"service_name": svc_name, "data_dir": data_dir}
            banks.append(bank)
    if not banks:
        return None

    common_candidates = [pick_common_config(env) for env in services]
    common_config = recover_common_config(merge_common_config_candidates(common_candidates))
    actual_url = str(common_config.get("actual_url", "")).strip().lower()
    actual_port = parse_actual_host_port_from_compose(compose_file)
    if actual_port and (
        "actual-budget" in actual_url
        or "localhost" in actual_url
        or "127.0.0.1" in actual_url
        or "host.docker.internal" in actual_url
    ):
        common_config["actual_url"] = f"http://127.0.0.1:{actual_port}"
    return {
        "source": "legacy_compose",
        "common_config": common_config,
        "banks": banks,
    }


def load_saved_setup(root_dir: Path = ROOT_DIR) -> dict[str, Any] | None:
    saved = (
        load_saved_config()
        or load_saved_legacy_setup(root_dir / "docker-compose.yml")
        or load_saved_generated_setup(root_dir)
    )
    if not saved:
        return None
    saved["common_config"] = recover_common_config(saved.get("common_config", {}) if isinstance(saved, dict) else {})
    return saved


def slot_name(index: int) -> str:
    return f"Bank {index + 1}"


def normalize_common_config(payload: dict[str, Any]) -> dict[str, str]:
    config = {
        key: str(payload.get(key, default)).strip()
        for key, default in DEFAULT_COMMON_CONFIG.items()
    }
    for field in COMMON_REQUIRED_FIELDS:
        if not config[field]:
            raise ValueError(f"Missing required field: {field}")

    try:
        hours = int(config["sync_interval_hours"] or DEFAULT_COMMON_CONFIG["sync_interval_hours"])
    except ValueError as exc:
        raise ValueError("Sync interval must be a whole number of hours.") from exc

    if hours not in {6, 12, 24}:
        raise ValueError("Sync interval must be one of: 6, 12, 24 hours.")

    daily_time_raw = str(config.get("sync_daily_time", "")).strip()
    daily_time_match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", daily_time_raw)
    if not daily_time_match:
        raise ValueError("Daily sync time must be in HH:MM format.")
    daily_hour = int(daily_time_match.group(1))
    daily_minute = int(daily_time_match.group(2))
    if daily_hour < 0 or daily_hour > 23 or daily_minute < 0 or daily_minute > 59:
        raise ValueError("Daily sync time must be a valid time (00:00 to 23:59).")

    config["sync_daily_time"] = f"{daily_hour:02d}:{daily_minute:02d}"
    config["sync_interval_hours"] = str(hours)
    config["sync_timezone"] = normalize_timezone_value(config.get("sync_timezone", ""))
    config["wizard_url"] = normalize_wizard_url(config.get("wizard_url", ""), fallback_port=3030)
    if config.get("csv_format", DEFAULT_COMMON_CONFIG["csv_format"]) not in {"excel_eu", "standard"}:
        raise ValueError("CSV format must be either excel_eu or standard.")
    return config


def normalize_banks(payload: dict[str, Any]) -> list[dict[str, str]]:
    raw_banks = payload.get("banks")
    if not isinstance(raw_banks, list) or not raw_banks:
        raise ValueError("Add at least one bank.")

    banks: list[dict[str, str]] = []
    for index, raw_bank in enumerate(raw_banks):
        bank = {
            key: str((raw_bank or {}).get(key, default)).strip()
            for key, default in DEFAULT_BANK_CONFIG.items()
        }
        label = slot_name(index)
        if not bank["bank_name"]:
            raise ValueError(f"Enter the bank name for {label}.")
        if not bank["bank_country"]:
            raise ValueError(f"Enter the bank country for {label}.")
        if bank["eb_psu_type"] not in {"personal", "business"}:
            raise ValueError(f"Invalid account type for {label}.")
        bank["bank_country"] = bank["bank_country"].upper()
        banks.append(bank)
    return banks


def ensure_master_private_key(private_key_pem: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    normalized = private_key_pem.strip()
    if normalized:
        if "BEGIN" not in normalized or "PRIVATE KEY" not in normalized:
            raise ValueError("The uploaded file does not look like a PEM private key.")
        MASTER_KEY_FILE.write_text(normalized + "\n")
        return
    if not MASTER_KEY_FILE.exists():
        raise ValueError("Upload your private.pem file or place it in the SyncBank config folder first.")


def active_google_client_file() -> Path | None:
    if GOOGLE_CLIENT_DATA_FILE.exists():
        return GOOGLE_CLIENT_DATA_FILE
    if GOOGLE_CLIENT_ROOT_FILE.exists():
        return GOOGLE_CLIENT_ROOT_FILE
    return None


def save_google_client_config_file(client_json: str) -> None:
    normalized = client_json.strip()
    if not normalized:
        return
    payload = json.loads(normalized)
    loadable = load_google_client_config_from_payload(payload)
    if not loadable:
        raise ValueError(
            "The uploaded Google OAuth client file does not look valid. Download the OAuth client JSON from Google Cloud and try again."
        )
    GOOGLE_CLIENT_DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    GOOGLE_CLIENT_DATA_FILE.write_text(json.dumps(payload, indent=2) + "\n")


def list_bank_options(payload: dict[str, Any]) -> list[dict[str, str]]:
    app_id = str(payload.get("eb_application_id", "")).strip()
    country = str(payload.get("bank_country", "")).strip().upper()
    psu_type = str(payload.get("eb_psu_type", "personal")).strip() or "personal"

    if not app_id:
        raise ValueError("Enter the Enable Banking Application ID first.")
    if not country:
        raise ValueError("Enter the bank country first.")

    ensure_master_private_key(str(payload.get("private_key_pem", "")))
    aspsps = fetch_aspsps(
        app_id=app_id,
        key_file=MASTER_KEY_FILE,
        country=country,
        psu_type=psu_type,
    )
    options = [
        {
            "name": str(item.get("name", "")).strip(),
            "country": str(item.get("country", country)).strip(),
        }
        for item in aspsps
        if str(item.get("name", "")).strip()
    ]
    options.sort(key=lambda item: item["name"].lower())
    return options


def build_google_redirect_uri(port: int) -> str:
    return f"http://127.0.0.1:{port}/oauth/google/callback"


def normalize_wizard_url(raw_url: str, fallback_port: int = 3030) -> str:
    value = str(raw_url or "").strip().rstrip("/")
    if not value:
        return f"http://localhost:{fallback_port}"
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Wizard URL must start with http:// or https:// and include host/port.")
    normalized = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    return normalized


def build_bank_redirect_uri(wizard_url: str, fallback_port: int = 3030) -> str:
    return f"{normalize_wizard_url(wizard_url, fallback_port=fallback_port)}/oauth/bank/callback"


def resolve_bank_redirect_url(
    payload: dict[str, Any],
    common_wizard_url: str = "",
    fallback_port: int = 3030,
) -> str:
    explicit_redirect = str(payload.get("redirect_url", "")).strip()
    if explicit_redirect:
        parsed = urlparse(explicit_redirect)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return explicit_redirect
        raise ValueError("Invalid callback URL. Use a full http(s) URL.")

    wizard_url = str(payload.get("wizard_url", "")).strip() or str(common_wizard_url).strip()
    try:
        return build_bank_redirect_uri(wizard_url, fallback_port=fallback_port)
    except ValueError:
        if wizard_url:
            raise
        return build_bank_redirect_uri("", fallback_port=fallback_port)


def _is_redirect_uri_not_allowed_error(exc: Exception) -> bool:
    if not isinstance(exc, requests.HTTPError):
        return False
    payload = _extract_http_error_payload(exc)
    error_code = str(payload.get("error", "")).strip().upper()
    message = str(payload.get("message", "")).strip().upper()
    response_text = str(getattr(exc.response, "text", "")).upper()
    return (
        error_code == "REDIRECT_URI_NOT_ALLOWED"
        or "REDIRECT_URI_NOT_ALLOWED" in response_text
        or "REDIRECT URI NOT ALLOWED" in message
    )


def _extract_http_error_payload(exc: Exception) -> dict[str, Any]:
    if not isinstance(exc, requests.HTTPError):
        return {}
    response = exc.response
    if response is None:
        return {}
    try:
        payload = response.json()
    except Exception:
        payload = {}
    if isinstance(payload, dict):
        return payload
    text = str(getattr(response, "text", "")).strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = {}
    if isinstance(parsed, dict):
        return parsed
    return {"message": text}


def _is_already_authorized_error(exc: Exception) -> bool:
    if not isinstance(exc, requests.HTTPError):
        return False
    payload = _extract_http_error_payload(exc)
    error_code = str(payload.get("error", "")).strip().upper()
    message = str(payload.get("message", "")).strip().upper()
    response_text = str(getattr(exc.response, "text", "")).upper()
    return (
        error_code == "ALREADY_AUTHORIZED"
        or "ALREADY_AUTHORIZED" in response_text
        or "SESSION IS ALREADY AUTHORIZED" in message
    )


def _friendly_request_exception_message(exc: requests.RequestException) -> str:
    if isinstance(exc, requests.HTTPError):
        if _is_already_authorized_error(exc):
            return (
                "This authorization link was already used. Click Start over, generate "
                "a fresh authorization link, then complete the flow once."
            )
        if _is_redirect_uri_not_allowed_error(exc):
            return "Redirect URL not allowed. Allow this callback URL in Enable Banking."
        payload = _extract_http_error_payload(exc)
        message = str(payload.get("message", "")).strip()
        if message:
            return message
        error_code = str(payload.get("error", "")).strip()
        if error_code:
            return error_code
    response_text = str(getattr(exc.response, "text", "")).strip()
    if response_text:
        return response_text
    return str(exc)


def _normalize_redirect_value(value: str) -> str:
    return str(value or "").strip().rstrip("/")


def _build_public_callback_state(return_url: str) -> str:
    target = str(return_url or "").strip()
    parsed = urlparse(target)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    payload = {
        "v": 1,
        "nonce": uuid.uuid4().hex,
        "return_url": target,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"bbcb1.{encoded}"


def _states_match(expected_state: str | None, returned_state: str | None) -> bool:
    expected = str(expected_state or "").strip()
    returned = str(returned_state or "").strip()
    return bool(expected) and expected == returned


def request_authorisation_with_redirect_fallback(
    app_id: str,
    key_file: str | Path,
    bank_name: str,
    bank_country: str,
    psu_type: str,
    preferred_redirect_url: str,
    valid_days: int = 180,
) -> tuple[dict[str, str], str, str]:
    requested_redirect = str(preferred_redirect_url or "").strip() or DEFAULT_REDIRECT_URL
    public_redirect = _normalize_redirect_value(PUBLIC_REDIRECT_FALLBACK_URL)

    def local_aliases(url: str) -> list[str]:
        parsed = urlparse(str(url or "").strip())
        host = str(parsed.hostname or "").strip().lower()
        if host not in {"localhost", "127.0.0.1", "0.0.0.0"}:
            return []
        if host == "localhost":
            alias_hosts = ["127.0.0.1"]
        elif host == "127.0.0.1":
            alias_hosts = ["localhost"]
        else:  # 0.0.0.0
            alias_hosts = ["localhost", "127.0.0.1"]
        aliases: list[str] = []
        port = f":{parsed.port}" if parsed.port else ""
        for alias_host in alias_hosts:
            candidate = parsed._replace(netloc=f"{alias_host}{port}").geturl()
            if candidate and candidate not in aliases:
                aliases.append(candidate)
        return aliases

    requested_redirect_normalized = _normalize_redirect_value(requested_redirect)
    public_state = ""
    if requested_redirect_normalized and requested_redirect_normalized != public_redirect:
        public_state = _build_public_callback_state(requested_redirect)

    ordered_candidates: list[str]
    if USE_PUBLIC_REDIRECT_PRIMARY:
        ordered_candidates = [
            PUBLIC_REDIRECT_FALLBACK_URL,
            PUBLIC_REDIRECT_FALLBACK_URL.rstrip("/"),
            requested_redirect,
            *local_aliases(requested_redirect),
        ]
    else:
        ordered_candidates = [
            requested_redirect,
            *local_aliases(requested_redirect),
            PUBLIC_REDIRECT_FALLBACK_URL,
            PUBLIC_REDIRECT_FALLBACK_URL.rstrip("/"),
        ]

    candidates: list[str] = []
    for candidate in ordered_candidates:
        normalized = str(candidate or "").strip()
        if normalized and normalized not in candidates:
            candidates.append(normalized)

    last_redirect_error: requests.HTTPError | None = None
    for idx, redirect_url in enumerate(candidates):
        try:
            state_override = None
            if public_state and _normalize_redirect_value(redirect_url) == public_redirect:
                state_override = public_state
            auth = request_authorisation(
                app_id=app_id,
                key_file=key_file,
                bank_name=bank_name,
                bank_country=bank_country,
                psu_type=psu_type,
                redirect_url=redirect_url,
                state=state_override,
                valid_days=valid_days,
            )
            used_normalized = _normalize_redirect_value(redirect_url)
            if used_normalized == requested_redirect_normalized:
                mode = "requested"
            elif used_normalized == public_redirect and USE_PUBLIC_REDIRECT_PRIMARY:
                mode = "public_primary"
            else:
                mode = "fallback"
            return auth, redirect_url, mode
        except requests.HTTPError as exc:
            if not _is_redirect_uri_not_allowed_error(exc):
                raise
            last_redirect_error = exc
            if idx == len(candidates) - 1:
                raise

    if last_redirect_error:
        raise last_redirect_error
    raise RuntimeError("Unable to start Enable Banking authorisation.")


def detect_request_base_url(handler: BaseHTTPRequestHandler) -> str:
    proto = str(handler.headers.get("X-Forwarded-Proto", "")).split(",")[0].strip().lower()
    if proto not in {"http", "https"}:
        proto = "http"
    host = str(handler.headers.get("X-Forwarded-Host", "")).split(",")[0].strip()
    if not host:
        host = str(handler.headers.get("Host", "")).strip()
    if not host:
        host = f"127.0.0.1:{handler.server.server_address[1]}"
    return f"{proto}://{host}"


def build_bank_callback_html(redirect_url: str, ok: bool, message: str) -> str:
    payload = {
        "type": "syncbank-auth-callback",
        "ok": bool(ok),
        "redirect_url": redirect_url,
    }
    payload_json = json.dumps(payload, ensure_ascii=False)
    safe_redirect = html.escape(redirect_url)
    safe_message = html.escape(message)
    status_text = "Authorization received" if ok else "Callback warning"
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>SyncBank callback</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
      margin: 0; padding: 24px; background: #0b0f14; color: #e5e7eb;
    }}
    .card {{
      max-width: 760px; margin: 0 auto; background: #111827; border: 1px solid #1f2937;
      border-radius: 12px; padding: 18px;
    }}
    h1 {{ margin: 0 0 8px; font-size: 18px; }}
    p {{ margin: 0 0 12px; line-height: 1.55; color: #9ca3af; }}
    textarea {{
      width: 100%; min-height: 84px; border: 1px solid #374151; background: #0b1220;
      color: #e5e7eb; border-radius: 8px; padding: 10px; resize: vertical;
    }}
    code {{ color: #93c5fd; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{status_text}</h1>
    <p id="callback-message">{safe_message}</p>
    <p>If automatic completion does not start in the wizard, copy this URL and paste it manually:</p>
    <textarea readonly id="redirect-url">{safe_redirect}</textarea>
  </div>
  <script>
    (function() {{
      const payload = {payload_json};
      const redirectUrl = String(payload.redirect_url || "");
      const autoReturnUrl = "/?bb_callback_url=" + encodeURIComponent(redirectUrl);
      try {{
        if (window.opener && !window.opener.closed) {{
          window.opener.postMessage(payload, "*");
          const msg = document.getElementById("callback-message");
          if (msg) msg.textContent = "Authorization sent to the wizard window. You can close this tab.";
          setTimeout(function () {{ window.close(); }}, 900);
          setTimeout(function () {{
            if (!window.closed) window.location.replace(autoReturnUrl);
          }}, 1200);
          return;
        }}
      }} catch (error) {{
        // continue with same-tab fallback
      }}
      const msg = document.getElementById("callback-message");
      if (msg) msg.textContent = "Returning to wizard to complete authorization...";
      setTimeout(function () {{ window.location.replace(autoReturnUrl); }}, 500);
    }})();
  </script>
</body>
</html>"""


def get_google_client_config() -> dict[str, str]:
    client_config = load_google_client_config(active_google_client_file())
    if not client_config:
        raise ValueError(
            "Google email auth is not configured for this SyncBank install yet. "
            "Add GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET, or place "
            "google-oauth-client.json in the SyncBank config folder or the repository root."
        )
    return client_config


def start_google_auth(port: int) -> dict[str, str]:
    client_config = get_google_client_config()
    state_token = str(uuid.uuid4())
    redirect_uri = build_google_redirect_uri(port)
    payload = {
        "state": state_token,
        "redirect_uri": redirect_uri,
    }
    save_json(GOOGLE_AUTH_STATE_FILE, payload)
    return {
        "auth_url": build_google_auth_url(client_config, redirect_uri, state_token),
    }


def complete_google_auth(port: int, code: str, state: str) -> str:
    pending = load_json(GOOGLE_AUTH_STATE_FILE)
    expected_state = str(pending.get("state", "")).strip()
    redirect_uri = str(pending.get("redirect_uri", "")).strip() or build_google_redirect_uri(port)
    if not expected_state or state != expected_state:
        raise ValueError("Google auth state mismatch. Start the Google connection again.")

    client_config = get_google_client_config()
    token_response = exchange_google_code(client_config, code, redirect_uri)
    refresh_token = str(token_response.get("refresh_token", "")).strip()
    access_token = str(token_response.get("access_token", "")).strip()
    if not refresh_token:
        raise ValueError("Google OAuth did not return a refresh token. Disconnect and try again.")
    if not access_token:
        raise ValueError("Google OAuth did not return an access token.")

    email = fetch_google_email(access_token)
    if not email:
        raise ValueError("Could not determine the Google account email from Google OAuth.")

    save_google_oauth_token(GOOGLE_TOKEN_FILE, client_config, refresh_token, email)
    _propagate_google_token_to_runtime_storages()
    if GOOGLE_AUTH_STATE_FILE.exists():
        GOOGLE_AUTH_STATE_FILE.unlink()
    return email


def _propagate_google_token_to_runtime_storages() -> None:
    """Copy latest google token from config store into all bank runtime data stores."""
    if not COMPOSE_FILE.exists():
        return
    try:
        compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    except Exception:
        return
    bank_services = re.findall(r"^  (bank-\d+):", compose_text, re.MULTILINE)
    for svc in bank_services:
        try:
            storage = _get_bank_runtime_storage(svc, compose_text)
            sync_runtime_shared_files(storage)
        except Exception:
            # Non-blocking: wizard auth should still complete even if one runtime
            # storage is unavailable right now.
            continue


def configure_google_auth(payload: dict[str, Any]) -> dict[str, Any]:
    client_json = str(payload.get("google_client_json", "")).strip()
    client_id = str(payload.get("google_client_id", "")).strip()
    client_secret = str(payload.get("google_client_secret", "")).strip()

    if client_json:
        save_google_client_config_file(client_json)
    elif client_id and client_secret:
        GOOGLE_CLIENT_DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        GOOGLE_CLIENT_DATA_FILE.write_text(
            json.dumps(
                {
                    "web": {
                        "client_id": client_id,
                        "client_secret": client_secret,
                    }
                },
                indent=2,
            )
            + "\n"
        )
    else:
        raise ValueError("Upload the Google OAuth client JSON file, or paste both Google client ID and client secret.")

    return {
        "gmail_auth": gmail_auth_status(GOOGLE_TOKEN_FILE, active_google_client_file()),
    }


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


def send_smtp_test_email(payload: dict[str, Any]) -> dict[str, Any]:
    smtp_user = str(payload.get("smtp_user", "")).strip()
    smtp_password = str(payload.get("smtp_password", "")).strip()
    notify_email = str(payload.get("notify_email", "")).strip()

    if not smtp_user:
        raise ValueError("SMTP login email is required.")
    if not smtp_password:
        raise ValueError("SMTP app password is required.")

    recipient = notify_email or smtp_user
    smtp_host = _smtp_host_for(smtp_user)
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))

    from email.mime.text import MIMEText
    import smtplib

    now_text = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    msg = MIMEText(
        "This is a test email from SyncBank.\n\n"
        f"Sent at: {now_text}\n"
        f"SMTP account: {smtp_user}\n"
    )
    msg["Subject"] = "SyncBank: SMTP test email"
    msg["From"] = smtp_user
    msg["To"] = recipient

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as s:
            s.starttls()
            s.login(smtp_user, smtp_password)
            s.sendmail(smtp_user, [recipient], msg.as_string())
    except Exception as exc:
        raise ValueError(f"Failed to send test email: {exc}")

    return {"ok": True, "to_email": recipient, "smtp_host": smtp_host}


def runtime_names(total_banks: int, index: int) -> dict[str, str]:
    position = index + 1
    _ = total_banks
    return {
        "service_name": f"bank-{position}",
        "data_dir": f"{BANK_DATA_ROOT_NAME}/bank-{position}",
        "volume_name": f"syncbank-bank-{position}-data",
    }


def _display_path(path: Path) -> str:
    resolved = path.resolve()
    for base, prefix in (
        (DATA_DIR.resolve(), DATA_DIR.name),
        (ROOT_DIR.resolve(), "."),
    ):
        try:
            rel = resolved.relative_to(base)
            rel_text = str(rel).replace("\\", "/")
            return prefix if rel_text == "." else f"{prefix}/{rel_text}".replace("./", "")
        except Exception:
            continue
    return str(resolved)


def _compose_config_host_expr() -> str:
    default_host = str(DATA_DIR.resolve()).replace("\\", "/")
    return f"${{SYNCBANK_CONFIG_DIR_HOST:-{default_host}}}"


def _join_host_child(root: str, child: str) -> str:
    cleaned = str(root or "").strip().replace("\\", "/").rstrip("/")
    if re.match(r"^[A-Za-z]:", cleaned):
        return f"{cleaned}/{child}"
    return f"{cleaned}/{child}"


def _compose_app_host_expr() -> str:
    explicit = str(os.environ.get("SYNCBANK_APP_HOST_PATH", "")).strip().replace("\\", "/")
    if explicit:
        return f"${{SYNCBANK_APP_HOST_PATH:-{explicit}}}"
    try:
        host_root = _detect_host_workspace_root(_find_docker())
    except Exception:
        host_root = ""
    default_host = _join_host_child(host_root, "app") if host_root else str((ROOT_DIR / "app").resolve()).replace("\\", "/")
    return f"${{SYNCBANK_APP_HOST_PATH:-{default_host}}}"


def _compose_runtime_bind(relative_path: str = "") -> str:
    base = _compose_config_host_expr()
    cleaned = relative_path.strip("/").replace("\\", "/")
    return f"{base}/{cleaned}" if cleaned else base


def determine_actual_account_name(bank: dict[str, Any], selected_account: dict[str, Any]) -> str:
    # Custom label wins — user set it intentionally
    custom_label = str(bank.get("custom_label", "")).strip()
    if custom_label:
        return custom_label
    selected_name = str(selected_account.get("name", "")).strip()
    if selected_name:
        return selected_name
    connector_name = str(bank.get("bank_name", "")).strip()
    if connector_name:
        return connector_name
    return "Bank account"


def merge_service_config(common: dict[str, str], bank: dict[str, Any]) -> dict[str, str]:
    notify_email = str(common.get("notify_email", "")).strip()
    smtp_user = str(common.get("smtp_user", "")).strip()
    custom_label = str(bank.get("custom_label", "")).strip()
    resolved_actual = str(bank.get("resolved_actual_account", "")).strip()
    legacy_actual = str(bank.get("actual_account", "")).strip()
    actual_account = custom_label or resolved_actual or legacy_actual
    return {
        "wizard_url": common["wizard_url"],
        "actual_url": common["actual_url"],
        "actual_password": common["actual_password"],
        "actual_sync_id": common["actual_sync_id"],
        # Keep Actual account mapping aligned with user label choices.
        "actual_account": actual_account,
        "eb_application_id": common["eb_application_id"],
        "eb_bank_name": str(bank["bank_name"]),
        "eb_bank_country": str(bank["bank_country"]),
        "eb_psu_type": str(bank["eb_psu_type"]),
        "custom_label": custom_label,
        "sync_daily_time": common["sync_daily_time"],
        "sync_interval_hours": common["sync_interval_hours"],
        "sync_timezone": normalize_timezone_value(common.get("sync_timezone", DEFAULT_COMMON_CONFIG["sync_timezone"])),
        "initial_sync_days": str(bank.get("initial_sync_days", "") or common.get("initial_sync_days", "30")).strip() or "30",
        "account_holder_name": common["account_holder_name"],
        "notify_email": notify_email or smtp_user,
        "smtp_user": smtp_user,
        "smtp_password": str(common.get("smtp_password", "")).strip(),
        "notion_api_key": common["notion_api_key"],
        "notion_database_id": common["notion_database_id"],
        "airtable_access_token": common.get("airtable_access_token", ""),
        "airtable_base_id": common.get("airtable_base_id", ""),
        "airtable_table_id": common.get("airtable_table_id", ""),
        "airtable_field_title": common.get("airtable_field_title", ""),
        "airtable_field_amount": common.get("airtable_field_amount", ""),
        "airtable_field_date": common.get("airtable_field_date", ""),
        "airtable_field_account": common.get("airtable_field_account", ""),
        "airtable_field_currency": common.get("airtable_field_currency", ""),
        "airtable_field_payee": common.get("airtable_field_payee", ""),
        "airtable_field_notes": common.get("airtable_field_notes", ""),
        "airtable_field_status": common.get("airtable_field_status", ""),
        "airtable_field_cleared": common.get("airtable_field_cleared", ""),
        "airtable_field_entry_ref": common.get("airtable_field_entry_ref", ""),
        "sheets_spreadsheet_id": common.get("sheets_spreadsheet_id", ""),
        "csv_folder": common.get("csv_folder", ""),
        "csv_format": common.get("csv_format", DEFAULT_COMMON_CONFIG["csv_format"]),
    }


def build_env_text(config: dict[str, str]) -> str:
    lines = [
        "# SyncBank configuration",
        "# Generated by setup_wizard.py",
        "",
        "# --- Actual Budget ---",
        f"ACTUAL_URL={quote_env(config['actual_url'])}",
        f"ACTUAL_PASSWORD={quote_env(config['actual_password'])}",
        f"ACTUAL_SYNC_ID={quote_env(config['actual_sync_id'])}",
        f"ACTUAL_ACCOUNT={quote_env(config['actual_account'])}",
        "",
        "# --- Enable Banking ---",
        f"EB_APPLICATION_ID={quote_env(config['eb_application_id'])}",
        f"EB_BANK_NAME={quote_env(config['eb_bank_name'])}",
        f"EB_BANK_COUNTRY={quote_env(config['eb_bank_country'])}",
        f"EB_PSU_TYPE={quote_env(config['eb_psu_type'])}",
        "",
        "# --- Sync settings ---",
        f"WIZARD_URL={quote_env(config['wizard_url'])}",
        f"SYNC_DAILY_TIME={quote_env(config['sync_daily_time'])}",
        f"SYNC_INTERVAL_HOURS={quote_env(config['sync_interval_hours'])}",
        f"SYNC_TIMEZONE={quote_env(config['sync_timezone'])}",
        f"TZ={quote_env(config['sync_timezone'])}",
        f"ACCOUNT_HOLDER_NAME={quote_env(config['account_holder_name'])}",
        "",
        "# --- Renewal email (optional, SMTP app password) ---",
        f"NOTIFY_EMAIL={quote_env(config['notify_email'])}",
        f"SMTP_USER={quote_env(config['smtp_user'])}",
        f"SMTP_PASSWORD={quote_env(config['smtp_password'])}",
        "",
        "# --- Notion mirror (optional) ---",
        f"NOTION_API_KEY={quote_env(config['notion_api_key'])}",
        f"NOTION_DATABASE_ID={quote_env(config['notion_database_id'])}",
        f"NOTION_PROP_TITLE={quote_env(os.environ.get('NOTION_PROP_TITLE', 'Transaction'))}",
        f"NOTION_PROP_EXTERNAL_ID={quote_env(os.environ.get('NOTION_PROP_EXTERNAL_ID', ''))}",
        f"NOTION_PROP_DATE={quote_env(os.environ.get('NOTION_PROP_DATE', 'Date'))}",
        f"NOTION_PROP_AMOUNT={quote_env(os.environ.get('NOTION_PROP_AMOUNT', 'Amount'))}",
        f"NOTION_PROP_CURRENCY={quote_env(os.environ.get('NOTION_PROP_CURRENCY', 'Currency'))}",
        f"NOTION_PROP_PAYEE={quote_env(os.environ.get('NOTION_PROP_PAYEE', ''))}",
        f"NOTION_PROP_NOTES={quote_env(os.environ.get('NOTION_PROP_NOTES', 'Notes'))}",
        f"NOTION_NOTES_FROM={quote_env(os.environ.get('NOTION_NOTES_FROM', 'notes'))}",
        f"NOTION_PROP_STATUS={quote_env(os.environ.get('NOTION_PROP_STATUS', ''))}",
        f"NOTION_PROP_ACCOUNT={quote_env(os.environ.get('NOTION_PROP_ACCOUNT', 'Account'))}",
        f"NOTION_PROP_ACCOUNT_TYPE={quote_env(os.environ.get('NOTION_PROP_ACCOUNT_TYPE', 'select'))}",
        f"NOTION_PROP_CLEARED={quote_env(os.environ.get('NOTION_PROP_CLEARED', ''))}",
        f"NOTION_PROP_ENTRY_REF={quote_env(os.environ.get('NOTION_PROP_ENTRY_REF', 'Transaction-ID'))}",
        f"NOTION_BANK_ACCOUNTS_DB_ID={quote_env(os.environ.get('NOTION_BANK_ACCOUNTS_DB_ID', ''))}",
        f"NOTION_BANK_ACCOUNT_MAP={quote_env(os.environ.get('NOTION_BANK_ACCOUNT_MAP', '{}'))}",
        "",
        "# --- Airtable mirror (optional) ---",
        f"AIRTABLE_ACCESS_TOKEN={quote_env(config.get('airtable_access_token', ''))}",
        f"AIRTABLE_BASE_ID={quote_env(config.get('airtable_base_id', ''))}",
        f"AIRTABLE_TABLE_ID={quote_env(config.get('airtable_table_id', ''))}",
        f"AIRTABLE_FIELD_TITLE={quote_env(config.get('airtable_field_title', ''))}",
        f"AIRTABLE_FIELD_AMOUNT={quote_env(config.get('airtable_field_amount', ''))}",
        f"AIRTABLE_FIELD_DATE={quote_env(config.get('airtable_field_date', ''))}",
        f"AIRTABLE_FIELD_ACCOUNT={quote_env(config.get('airtable_field_account', ''))}",
        f"AIRTABLE_FIELD_CURRENCY={quote_env(config.get('airtable_field_currency', ''))}",
        f"AIRTABLE_FIELD_PAYEE={quote_env(config.get('airtable_field_payee', ''))}",
        f"AIRTABLE_FIELD_NOTES={quote_env(config.get('airtable_field_notes', ''))}",
        f"AIRTABLE_FIELD_STATUS={quote_env(config.get('airtable_field_status', ''))}",
        f"AIRTABLE_FIELD_CLEARED={quote_env(config.get('airtable_field_cleared', ''))}",
        f"AIRTABLE_FIELD_ENTRY_REF={quote_env(config.get('airtable_field_entry_ref', ''))}",
        f"CSV_FORMAT={quote_env(config.get('csv_format', DEFAULT_COMMON_CONFIG['csv_format']))}",
        "",
    ]
    return "\n".join(lines)


def format_ics_date(value: dt.date) -> str:
    return value.strftime("%Y%m%d")


def build_renewal_calendar(draft: dict[str, Any]) -> str:
    events: list[str] = []
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    for index, bank in enumerate(draft.get("banks", [])):
        valid_until = str(bank.get("valid_until", "")).strip()
        if not valid_until:
            continue

        expiry = dt.datetime.fromisoformat(valid_until.replace("Z", "+00:00")).date()
        reminder_day = expiry - dt.timedelta(days=7)
        summary = f"Renew SyncBank access for {slot_name(index)} ({bank.get('bank_name', 'Bank')})"
        description = (
            f"Enable Banking access for {slot_name(index)} ({bank.get('bank_name', 'Bank')}) "
            f"expires on {expiry.isoformat()}. Run app/setup_wizard.py and reconnect this bank."
        )
        uid = f"syncbank-renewal-{index + 1}@local"
        events.append(
            "\n".join(
                [
                    "BEGIN:VEVENT",
                    f"UID:{uid}",
                    f"DTSTAMP:{stamp}",
                    f"DTSTART;VALUE=DATE:{format_ics_date(reminder_day)}",
                    f"SUMMARY:{summary}",
                    f"DESCRIPTION:{description}",
                    "BEGIN:VALARM",
                    "ACTION:DISPLAY",
                    "TRIGGER:-PT9H",
                    f"DESCRIPTION:{summary}",
                    "END:VALARM",
                    "END:VEVENT",
                ]
            )
        )

    return "\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//SyncBank//Renewal Reminder//EN",
            "CALSCALE:GREGORIAN",
            *events,
            "END:VCALENDAR",
            "",
        ]
    )


def _notion_env_block() -> dict[str, str]:
    """Collect all NOTION_PROP_* and NOTION_NOTES_FROM values from os.environ."""
    return {
        "NOTION_PROP_TITLE": os.environ.get("NOTION_PROP_TITLE", "Transaction"),
        "NOTION_PROP_EXTERNAL_ID": os.environ.get("NOTION_PROP_EXTERNAL_ID", ""),
        "NOTION_PROP_DATE": os.environ.get("NOTION_PROP_DATE", "Date"),
        "NOTION_PROP_AMOUNT": os.environ.get("NOTION_PROP_AMOUNT", "Amount"),
        "NOTION_PROP_CURRENCY": os.environ.get("NOTION_PROP_CURRENCY", "Currency"),
        "NOTION_PROP_PAYEE": os.environ.get("NOTION_PROP_PAYEE", ""),
        "NOTION_PROP_NOTES": os.environ.get("NOTION_PROP_NOTES", "Notes"),
        "NOTION_NOTES_FROM": os.environ.get("NOTION_NOTES_FROM", "notes"),
        "NOTION_PROP_STATUS": os.environ.get("NOTION_PROP_STATUS", ""),
        "NOTION_PROP_ACCOUNT": os.environ.get("NOTION_PROP_ACCOUNT", "Account"),
        "NOTION_PROP_ACCOUNT_TYPE": os.environ.get("NOTION_PROP_ACCOUNT_TYPE", "select"),
        "NOTION_PROP_CLEARED": os.environ.get("NOTION_PROP_CLEARED", ""),
        "NOTION_PROP_ENTRY_REF": os.environ.get("NOTION_PROP_ENTRY_REF", "Transaction-ID"),
        "NOTION_BANK_ACCOUNTS_DB_ID": os.environ.get("NOTION_BANK_ACCOUNTS_DB_ID", ""),
        "NOTION_BANK_ACCOUNT_MAP": os.environ.get("NOTION_BANK_ACCOUNT_MAP", "{}"),
    }


def build_compose_text(draft: dict[str, Any]) -> str:
    banks = draft.get("banks", [])
    common = draft.get("common_config", {})
    sync_timezone = normalize_timezone_value(common.get("sync_timezone", DEFAULT_COMMON_CONFIG["sync_timezone"]))
    gmail_status = gmail_auth_status(GOOGLE_TOKEN_FILE, active_google_client_file())
    notion_props = _notion_env_block()
    config_host_expr = _compose_config_host_expr()
    app_host_expr = _compose_app_host_expr()

    lines = ["name: sync-bank", "", "services:"]

    # Keep wizard service in the main compose so users can always start with
    # `docker compose up -d`, same flow as other single-command setups.
    lines.extend([
        "  syncbank-wizard:",
        "    build:",
        "      context: .",
        "      dockerfile: Dockerfile",
        "    image: syncbank-wizard:local",
        "    container_name: ${WIZARD_CONTAINER_NAME:-SyncBank-wizard}",
        "    restart: unless-stopped",
        "    working_dir: /workspace",
        "    environment:",
        "      - EB_PUBLIC_REDIRECT_URL=${EB_PUBLIC_REDIRECT_URL:-https://syncbank.app/callback}",
        "      - SYNCBANK_CONFIG_DIR=/syncbank-config",
        f"      - SYNCBANK_CONFIG_DIR_HOST={config_host_expr}",
        f"      - SYNCBANK_APP_HOST_PATH={app_host_expr}",
        f"      - TZ={sync_timezone}",
        "    command: >",
        '      sh -lc "python -u app/setup_wizard.py --host 0.0.0.0 --port ${WIZARD_PORT:-3030} --no-browser"',
        "    volumes:",
        "      - .:/workspace",
        f'      - "{config_host_expr}:/syncbank-config"',
        "      - /var/run/docker.sock:/var/run/docker.sock",
        "    ports:",
        '      - "${WIZARD_PORT:-3030}:${WIZARD_PORT:-3030}"',
        "    networks:",
        "      - sync-bank",
        "",
    ])

    # ── Actual Budget service (only if configured) ──
    actual_url_raw = common.get("actual_url", "http://actual-budget:5006")
    actual_configured = bool(
        common.get("actual_password", "").strip()
        and common.get("actual_sync_id", "").strip()
    )
    actual_host_port = _actual_port_from_url(actual_url_raw, default_port=5006)
    actual_url = actual_url_raw
    # Keep the selected host port, but use service DNS for inter-container calls.
    if (
        "localhost" in actual_url_raw
        or "127.0.0.1" in actual_url_raw
        or "host.docker.internal" in actual_url_raw
        or "actual-budget" in actual_url_raw
    ):
        actual_url = "http://actual-budget:5006"
    if actual_configured:
        lines.extend([
            "  actual-budget:",
            f"    image: {ACTUAL_IMAGE}",
            "    container_name: syncbank-actual-budget",
            "    restart: unless-stopped",
            "    ports:",
            f'      - "{actual_host_port}:5006"',
            "    volumes:",
            f"      - {ACTUAL_VOLUME_NAME}:/data",
            "    networks:",
            "      - sync-bank",
            "",
        ])

    # ── Bank services ──
    for bank in banks:
        runtime = bank["runtime"]
        config = merge_service_config(common, bank)
        # Rewrite Actual URL for Docker networking
        actual_svc_url = actual_url

        # CSV: single shared file for all banks (Account column tells them apart)
        csv_folder = config.get("csv_folder", "").strip()
        csv_format = config.get("csv_format", DEFAULT_COMMON_CONFIG["csv_format"]).strip() or DEFAULT_COMMON_CONFIG["csv_format"]
        csv_file_line = ""
        csv_format_line = ""
        csv_volume_line = ""
        if csv_folder:
            csv_filename = "transactions_excel.csv" if csv_format == "excel_eu" else "transactions.csv"
            csv_file_line = f'      CSV_FILE: "/csv/{csv_filename}"'
            csv_format_line = f'      CSV_FORMAT: "{csv_format}"'
            csv_host_path = csv_folder.replace("\\", "/")
            csv_volume_line = f'      - "{csv_host_path}:/csv"'

        volumes = [
            f'      - "{_compose_runtime_bind(runtime["data_dir"])}:/data"',
            f'      - "{config_host_expr}:/syncbank-config"',
            f'      - "{app_host_expr}:/app:ro"',
        ]
        if csv_volume_line:
            volumes.append(csv_volume_line)

        lines.extend([
            f"  {runtime['service_name']}:",
            "    image: python:3.12-slim",
            f"    container_name: syncbank-{runtime['service_name']}",
            "    restart: unless-stopped",
            "    networks:",
            "      - sync-bank",
            "    volumes:",
            *volumes,
            "    working_dir: /app",
            "    command: >",
            '      bash -c "PIP_ROOT_USER_ACTION=ignore pip install -q -r /app/requirements.txt && python -u /app/sync.py"',
            "    environment:",
            "      # --- Actual Budget ---",
            f'      ACTUAL_URL: "{actual_svc_url}"',
            f'      ACTUAL_PASSWORD: "{config["actual_password"]}"',
            f'      ACTUAL_SYNC_ID: "{config["actual_sync_id"]}"',
            f'      ACTUAL_ACCOUNT: "{config["actual_account"]}"',
            f'      WIZARD_URL: "{config["wizard_url"]}"',
            '      SYNCBANK_CONFIG_DIR: "/syncbank-config"',
            "",
            "      # --- Enable Banking ---",
            f'      EB_APPLICATION_ID: "{config["eb_application_id"]}"',
            f'      EB_BANK_NAME: "{config["eb_bank_name"]}"',
            f'      EB_BANK_COUNTRY: "{config["eb_bank_country"]}"',
            f'      BANK_LABEL: "{config.get("custom_label", "")}"',
            "",
            "      # --- Sync settings ---",
            f'      SYNC_DAILY_TIME: "{config["sync_daily_time"]}"',
            f'      SYNC_INTERVAL_HOURS: "{config["sync_interval_hours"]}"',
            f'      SYNC_TIMEZONE: "{sync_timezone}"',
            f'      TZ: "{sync_timezone}"',
            f'      INITIAL_SYNC_DAYS: "{config["initial_sync_days"]}"',
            "",
            "      # --- Notion mirror (optional) ---",
            f'      NOTION_API_KEY: "{config["notion_api_key"]}"',
            f'      NOTION_DATABASE_ID: "{config["notion_database_id"]}"',
        ])
        # Notion property mapping
        for key, value in notion_props.items():
            lines.append(f'      {key}: {_yaml_val(value)}')

        airtable_configured = any(
            str(config.get(key, "")).strip()
            for key in (
                "airtable_access_token",
                "airtable_base_id",
                "airtable_table_id",
                "airtable_field_title",
                "airtable_field_amount",
                "airtable_field_date",
                "airtable_field_entry_ref",
            )
        )
        if airtable_configured:
            lines.extend([
                "",
                "      # --- Airtable mirror (optional) ---",
                f'      AIRTABLE_ACCESS_TOKEN: "{config.get("airtable_access_token", "")}"',
                f'      AIRTABLE_BASE_ID: "{config.get("airtable_base_id", "")}"',
                f'      AIRTABLE_TABLE_ID: "{config.get("airtable_table_id", "")}"',
                f'      AIRTABLE_FIELD_TITLE: "{config.get("airtable_field_title", "")}"',
                f'      AIRTABLE_FIELD_AMOUNT: "{config.get("airtable_field_amount", "")}"',
                f'      AIRTABLE_FIELD_DATE: "{config.get("airtable_field_date", "")}"',
                f'      AIRTABLE_FIELD_ACCOUNT: "{config.get("airtable_field_account", "")}"',
                f'      AIRTABLE_FIELD_CURRENCY: "{config.get("airtable_field_currency", "")}"',
                f'      AIRTABLE_FIELD_PAYEE: "{config.get("airtable_field_payee", "")}"',
                f'      AIRTABLE_FIELD_NOTES: "{config.get("airtable_field_notes", "")}"',
                f'      AIRTABLE_FIELD_STATUS: "{config.get("airtable_field_status", "")}"',
                f'      AIRTABLE_FIELD_CLEARED: "{config.get("airtable_field_cleared", "")}"',
                f'      AIRTABLE_FIELD_ENTRY_REF: "{config.get("airtable_field_entry_ref", "")}"',
            ])

        # Google Sheets (optional)
        sheets_id = config.get("sheets_spreadsheet_id", "")
        if sheets_id:
            lines.extend([
                "",
                "      # --- Google Sheets (optional) ---",
                f'      SHEETS_SPREADSHEET_ID: "{sheets_id}"',
                '      GOOGLE_TOKEN_FILE: "/data/gmail-oauth.json"',
            ])

        # CSV export (optional)
        if csv_file_line:
            lines.extend([
                "",
                "      # --- CSV export (optional) ---",
                csv_file_line,
                csv_format_line,
            ])

        lines.extend([
            "",
            "      # --- Payee detection (optional) ---",
            f'      ACCOUNT_HOLDER_NAME: "{config["account_holder_name"]}"',
            "",
            "      # --- Renewal email (optional, SMTP app password) ---",
            f'      NOTIFY_EMAIL: "{config["notify_email"]}"',
            f'      SMTP_USER: "{config["smtp_user"]}"',
            f'      SMTP_PASSWORD: "{config["smtp_password"]}"',
        ])

        lines.extend([
            "",
        ])

    lines.extend([
        "networks:",
        "  sync-bank:",
        "    name: sync-bank",
        "",
    ])
    if actual_configured:
        lines.extend([
            "volumes:",
            f"  {ACTUAL_VOLUME_NAME}:",
            f"    name: {ACTUAL_VOLUME_NAME}",
            "",
        ])
    return "\n".join(lines)


def _update_bank_in_compose(
    saved: dict[str, Any],
    bank_index: int,
    updated_bank: dict[str, Any],
    fallback_eb_application_id: str = "",
) -> None:
    """Update a bank's info in the saved setup and regenerate compose."""
    banks = saved.get("banks", [])
    if bank_index >= len(banks):
        return
    banks[bank_index].update({
        "bank_name": updated_bank.get("bank_name", ""),
        "bank_country": updated_bank.get("bank_country", ""),
    })
    for i, bank in enumerate(banks):
        if "runtime" not in bank:
            bank["runtime"] = runtime_names(len(banks), i)
        if "status" not in bank:
            bank["status"] = "complete"
    common_raw = saved.get("common_config", {}) if isinstance(saved, dict) else {}
    common = {
        key: str(common_raw.get(key, default)).strip()
        for key, default in DEFAULT_COMMON_CONFIG.items()
    }
    # If Step 1 values were not generated yet, keep the config usable by
    # propagating the app ID from the current re-auth flow payload.
    if not common.get("eb_application_id"):
        common["eb_application_id"] = str(fallback_eb_application_id or "").strip()
    common["wizard_url"] = normalize_wizard_url(common.get("wizard_url", ""), fallback_port=3030)
    draft = {"common_config": common, "banks": banks}
    compose_text = build_compose_text(draft)
    _write_compose_with_runtime_migration(draft, compose_text)
    save_saved_config(draft)


def summarize_draft_banks(draft: dict[str, Any]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for index, bank in enumerate(draft.get("banks", [])):
        selected = bank.get("selected_account_summary") or {}
        summaries.append(
            {
                "index": index,
                "slot_name": slot_name(index),
                "connector_name": bank.get("bank_name", ""),
                "bank_country": bank.get("bank_country", ""),
                "status": bank.get("status", "pending"),
                "actual_account": bank.get("resolved_actual_account") or "Automatic from connected bank account",
                "selected_account_name": selected.get("name", ""),
                "selected_account_iban": selected.get("iban", ""),
            }
        )
    return summaries


def get_active_bank_index(draft: dict[str, Any]) -> int | None:
    for index, bank in enumerate(draft.get("banks", [])):
        if bank.get("status") in {"awaiting_redirect", "awaiting_account"}:
            return index
    return None


def build_auth_context(draft: dict[str, Any]) -> dict[str, Any]:
    context: dict[str, Any] = {
        "finished": False,
        "banks": summarize_draft_banks(draft),
    }

    active_index = get_active_bank_index(draft)
    if active_index is None:
        return context

    bank = draft["banks"][active_index]
    current_bank = {
        "index": active_index,
        "slot_name": slot_name(active_index),
        "bank_name": bank.get("bank_name", ""),
    }

    if bank.get("status") == "awaiting_redirect":
        context["mode"] = "awaiting_redirect"
        context["current_bank"] = {
            **current_bank,
            "auth_url": bank.get("auth_url", ""),
            "valid_until": bank.get("valid_until", ""),
        }
        return context

    if bank.get("status") == "awaiting_account":
        context["mode"] = "awaiting_account"
        context["current_bank"] = current_bank
        context["accounts"] = summarize_accounts(bank.get("pending_accounts") or [])
        return context

    return context


def is_setup_complete(draft: dict[str, Any]) -> bool:
    banks = draft.get("banks") or []
    return bool(banks) and all(bank.get("status") == "complete" for bank in banks)


def build_status() -> dict[str, Any]:
    draft = load_json(DRAFT_FILE)
    saved_setup = load_saved_setup(ROOT_DIR)
    google_client_file = active_google_client_file()
    payload = {
        "has_private_key": MASTER_KEY_FILE.exists(),
        "has_local_compose": COMPOSE_FILE.exists(),
        "draft_banks": summarize_draft_banks(draft) if draft else [],
        "gmail_auth": gmail_auth_status(GOOGLE_TOKEN_FILE, google_client_file),
        "saved_setup": saved_setup,
        "has_google_client_file": bool(google_client_file),
    }
    if draft:
        payload["draft_context"] = build_result(draft) if is_setup_complete(draft) else build_auth_context(draft)
    return payload


def prepare_setup(payload: dict[str, Any]) -> dict[str, Any]:
    common_config = normalize_common_config(payload)
    banks = normalize_banks(payload)
    ensure_master_private_key(str(payload.get("private_key_pem", "")))
    draft = {
        "common_config": common_config,
        "banks": [{**bank, "status": "pending"} for bank in banks],
    }
    save_draft(draft)
    return build_auth_context(draft)


def get_draft() -> dict[str, Any]:
    draft = load_json(DRAFT_FILE)
    if not draft:
        raise ValueError("No pending setup found. Create the setup on this page first.")
    return draft


def copy_master_key(target_key_file: Path) -> None:
    target_key_file.parent.mkdir(parents=True, exist_ok=True)
    target_key_file.write_bytes(MASTER_KEY_FILE.read_bytes())


def copy_google_token(target_token_file: Path) -> None:
    if not GOOGLE_TOKEN_FILE.exists():
        return
    target_token_file.parent.mkdir(parents=True, exist_ok=True)
    target_token_file.write_bytes(GOOGLE_TOKEN_FILE.read_bytes())


def sync_runtime_shared_files(target: Path | dict[str, Any]) -> None:
    if isinstance(target, dict):
        _storage_sync_runtime_shared_files(target)
        return
    _storage_sync_runtime_shared_files(_bind_storage(target))


def _storage_save_state(
    storage: dict[str, Any],
    *,
    session_id: str,
    valid_until: str,
    account_uid: str,
    extra_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state = _storage_read_json(storage, "state.json")
    state["eb_session_id"] = session_id
    state["eb_session_expiry"] = valid_until
    state["eb_account_uid"] = account_uid
    if extra_state:
        state.update(extra_state)
    _storage_write_json(storage, "state.json", state)
    return state


def finalize_bank(draft: dict[str, Any], bank_index: int, account_index: int) -> dict[str, Any]:
    banks = draft["banks"]
    bank = banks[bank_index]
    pending_accounts = bank.get("pending_accounts") or []
    if account_index < 0 or account_index >= len(pending_accounts):
        raise ValueError("Invalid account selection.")

    selected_account = pending_accounts[account_index]
    account_uid = resolve_account_uid(selected_account)
    runtime = runtime_names(len(banks), bank_index)
    resolved_actual_account = determine_actual_account_name(bank, selected_account)
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else build_compose_text(draft)
    storage = _get_bank_runtime_storage(runtime["service_name"], compose_text)

    sync_runtime_shared_files(storage)
    _storage_save_state(
        storage,
        session_id=bank["pending_session_id"],
        valid_until=bank["valid_until"],
        account_uid=account_uid,
    )

    bank["status"] = "complete"
    bank["resolved_actual_account"] = resolved_actual_account
    bank["selected_account_summary"] = summarize_accounts([selected_account])[0]
    bank["runtime"] = runtime
    bank.pop("pending_state", None)
    bank.pop("pending_session_id", None)
    bank.pop("pending_accounts", None)
    bank.pop("auth_url", None)

    save_draft(draft)
    return bank


def build_result(draft: dict[str, Any]) -> dict[str, Any]:
    common = draft["common_config"]
    gmail_status = gmail_auth_status(GOOGLE_TOKEN_FILE, active_google_client_file())
    files: list[str] = [str(COMPOSE_FILE), str(CONFIG_FILE)]
    compose_text = build_compose_text(draft)

    for index, bank in enumerate(draft["banks"]):
        runtime = bank["runtime"]
        storage = _get_bank_runtime_storage(runtime["service_name"], compose_text)
        files.append(_storage_entry_label(storage, "state.json"))
        if _storage_read_json(storage, "gmail-oauth.json"):
            files.append(_storage_entry_label(storage, "gmail-oauth.json"))

    _write_compose_with_runtime_migration(draft, compose_text)
    reminder_text = build_renewal_calendar(draft)
    REMINDER_FILE.write_text(reminder_text)
    files.append(str(REMINDER_FILE))
    draft["finished"] = True
    save_draft(draft)

    return {
        "finished": True,
        "banks": summarize_draft_banks(draft),
        "compose_text": compose_text,
        "gmail_email": str(gmail_status.get("email", "")).strip(),
        "reminder_file": str(REMINDER_FILE),
        "start_command": "docker compose up -d",
        "files": files,
    }


def start_bank_auth(bank_index: int) -> dict[str, Any]:
    draft = get_draft()
    active_index = get_active_bank_index(draft)
    if active_index is not None and active_index != bank_index:
        raise ValueError("Finish the current bank authorisation before starting another one.")

    try:
        bank = draft["banks"][bank_index]
    except IndexError as exc:
        raise ValueError("Invalid bank selection.") from exc

    if bank.get("status") == "complete":
        raise ValueError("This bank is already connected.")

    requested_redirect_url = build_bank_redirect_uri(
        str(draft.get("common_config", {}).get("wizard_url", "")).strip(),
        fallback_port=3030,
    )
    auth, used_redirect_url, _ = request_authorisation_with_redirect_fallback(
        app_id=draft["common_config"]["eb_application_id"],
        key_file=MASTER_KEY_FILE,
        bank_name=bank["bank_name"],
        bank_country=bank["bank_country"],
        psu_type=bank["eb_psu_type"],
        preferred_redirect_url=requested_redirect_url,
    )
    bank["status"] = "awaiting_redirect"
    bank["pending_state"] = auth["state"]
    bank["valid_until"] = auth["valid_until"]
    bank["auth_url"] = auth["auth_url"]
    bank["auth_redirect_url"] = used_redirect_url
    save_draft(draft)

    return build_auth_context(draft)


def complete_bank_auth(redirect_url: str) -> dict[str, Any]:
    draft = get_draft()
    active_index = get_active_bank_index(draft)
    if active_index is None:
        raise ValueError("No bank authorisation is in progress.")

    bank = draft["banks"][active_index]
    if bank.get("status") != "awaiting_redirect":
        raise ValueError("This bank is waiting for account selection, not a redirect URL.")

    code, returned_state = parse_redirect_result(redirect_url)
    if not _states_match(str(bank.get("pending_state", "")), returned_state):
        raise ValueError("Redirect state mismatch. Create a fresh authorisation link and try again.")

    response = exchange_code(
        app_id=draft["common_config"]["eb_application_id"],
        key_file=MASTER_KEY_FILE,
        code=code,
        state=returned_state,
    )
    accounts = response.get("accounts") or []
    if not accounts:
        raise ValueError("No accounts found for this bank. Make sure you have already connected it on the Enable Banking dashboard (enablebanking.com) before adding it here. If the session expired, reconnect on Enable Banking first, then try again.")

    bank["pending_session_id"] = response["session_id"]
    bank["pending_accounts"] = accounts

    if len(accounts) == 1:
        finalize_bank(draft, active_index, 0)
        if all(item.get("status") == "complete" for item in draft["banks"]):
            return build_result(draft)
        return build_auth_context(draft)

    bank["status"] = "awaiting_account"
    save_draft(draft)
    return build_auth_context(draft)


def select_bank_account(account_index: int) -> dict[str, Any]:
    draft = get_draft()
    active_index = get_active_bank_index(draft)
    if active_index is None:
        raise ValueError("No bank account selection is pending.")

    bank = draft["banks"][active_index]
    if bank.get("status") != "awaiting_account":
        raise ValueError("This bank is not waiting for account selection.")

    finalize_bank(draft, active_index, account_index)
    if all(item.get("status") == "complete" for item in draft["banks"]):
        return build_result(draft)

    return build_auth_context(draft)


def _bank_session_path(session_id: str) -> Path:
    clean = session_id.replace("-", "")
    if not clean.isalnum() or len(clean) != 32:
        raise ValueError("Invalid session ID.")
    return DATA_DIR / f"bank-session-{session_id}.json"


def _all_bank_session_files() -> list[Path]:
    return sorted(DATA_DIR.glob("bank-session-*.json"))


def _session_id_from_path(path: Path) -> str:
    name = path.name
    if not (name.startswith("bank-session-") and name.endswith(".json")):
        return ""
    return name[len("bank-session-"):-len(".json")]


def _find_bank_session_by_state(returned_state: str) -> tuple[str, dict[str, Any]] | None:
    state = str(returned_state or "").strip()
    if not state:
        return None
    for path in _all_bank_session_files():
        try:
            session = load_json(path)
        except Exception:
            continue
        expected_state = str(session.get("pending_state", "")).strip()
        if expected_state and expected_state == state:
            session_id = _session_id_from_path(path)
            if session_id:
                return session_id, session
    return None


def complete_bank_callback_direct(code: str, returned_state: str) -> dict[str, Any]:
    """Finalize bank auth directly from callback params and persist config."""
    match = _find_bank_session_by_state(returned_state)
    if not match:
        raise ValueError("No matching bank authorization session found.")
    session_id, session = match

    response = exchange_code(
        app_id=session["eb_application_id"],
        key_file=MASTER_KEY_FILE,
        code=code,
        state=returned_state,
    )
    accounts = response.get("accounts") or []
    if not accounts:
        raise ValueError("No accounts found in authorization response.")

    session["pending_session_id"] = response["session_id"]
    session["pending_accounts"] = accounts
    save_json(_bank_session_path(session_id), session)

    if session.get("reauth"):
        result = _finalize_bank_reauth(session_id, session, 0)
    else:
        result = _finalize_bank_session(session_id, session, 0)
    if len(accounts) > 1:
        result["auto_selected_account"] = summarize_accounts(accounts)[0] if accounts else {}
        result["auto_selected_from_count"] = len(accounts)
    return result


def bank_start_auth(payload: dict[str, Any]) -> dict[str, Any]:
    bank_name = str(payload.get("bank_name", "")).strip()
    bank_country = str(payload.get("bank_country", "")).strip().upper()
    eb_psu_type = str(payload.get("eb_psu_type", "personal")).strip()
    eb_application_id = str(payload.get("eb_application_id", "")).strip()
    custom_label = str(payload.get("custom_label", "")).strip()
    initial_sync_days = str(payload.get("initial_sync_days", "30")).strip() or "30"
    ensure_master_private_key(str(payload.get("private_key_pem", "")))
    if not bank_name:
        raise ValueError("Bank name is required.")
    if not bank_country:
        raise ValueError("Country code is required.")
    if not eb_application_id:
        raise ValueError("Application ID is required.")
    requested_redirect_url = resolve_bank_redirect_url(
        payload,
        common_wizard_url=str((load_saved_setup(ROOT_DIR) or {}).get("common_config", {}).get("wizard_url", "")).strip(),
        fallback_port=3030,
    )
    auth, used_redirect_url, _ = request_authorisation_with_redirect_fallback(
        app_id=eb_application_id,
        key_file=MASTER_KEY_FILE,
        bank_name=bank_name,
        bank_country=bank_country,
        psu_type=eb_psu_type,
        preferred_redirect_url=requested_redirect_url,
    )
    session_id = str(uuid.uuid4())
    session = {
        "bank_name": bank_name,
        "bank_country": bank_country,
        "eb_psu_type": eb_psu_type,
        "eb_application_id": eb_application_id,
        "custom_label": custom_label,
        "initial_sync_days": initial_sync_days,
        "pending_state": auth["state"],
        "valid_until": auth["valid_until"],
        "redirect_url": used_redirect_url,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    save_json(_bank_session_path(session_id), session)
    return {"session_id": session_id, "auth_url": auth["auth_url"]}


def bank_complete_auth(payload: dict[str, Any]) -> dict[str, Any]:
    session_id = str(payload.get("session_id", ""))
    redirect_url = str(payload.get("redirect_url", "")).strip()
    if not redirect_url:
        raise ValueError("Paste the redirect URL from Enable Banking.")
    session_path = _bank_session_path(session_id)
    session = load_json(session_path)
    if "pending_accounts" in session:
        raise ValueError("Account selection is already pending.")
    code, returned_state = parse_redirect_result(redirect_url)
    if not _states_match(str(session.get("pending_state", "")), returned_state):
        raise ValueError("Redirect state mismatch. Create a fresh authorisation link.")
    response = exchange_code(
        app_id=session["eb_application_id"],
        key_file=MASTER_KEY_FILE,
        code=code,
        state=returned_state,
    )
    accounts = response.get("accounts") or []
    if not accounts:
        raise ValueError("No accounts found for this bank. Make sure you have already connected it on the Enable Banking dashboard (enablebanking.com) before adding it here. If the session expired, reconnect on Enable Banking first, then try again.")
    session["pending_session_id"] = response["session_id"]
    session["pending_accounts"] = accounts
    save_json(session_path, session)
    auto_select_raw = payload.get("auto_select_first_account", True)
    auto_select_first_account = not (
        auto_select_raw is False
        or str(auto_select_raw).strip().lower() in {"0", "false", "no", "off"}
    )
    if len(accounts) == 1 or auto_select_first_account:
        result = _finalize_bank_session(session_id, session, 0)
        if len(accounts) > 1:
            result["auto_selected_account"] = summarize_accounts(accounts)[0] if accounts else {}
            result["auto_selected_from_count"] = len(accounts)
        return result
    return {
        "needs_account_selection": True,
        "session_id": session_id,
        "accounts": summarize_accounts(accounts),
    }


def bank_select_account_inline(payload: dict[str, Any]) -> dict[str, Any]:
    session_id = str(payload.get("session_id", ""))
    account_index = int(payload.get("account_index", 0))
    session = load_json(_bank_session_path(session_id))
    if "pending_accounts" not in session:
        raise ValueError("No account selection is pending.")
    return _finalize_bank_session(session_id, session, account_index)


def _finalize_bank_session(session_id: str, session: dict[str, Any], account_index: int) -> dict[str, Any]:
    accounts = session.get("pending_accounts") or []
    if account_index < 0 or account_index >= len(accounts):
        raise ValueError("Invalid account selection.")
    selected_account = accounts[account_index]
    account_uid = resolve_account_uid(selected_account)
    actual_account = determine_actual_account_name(session, selected_account)

    saved = load_saved_setup(ROOT_DIR)
    existing_banks = (saved or {}).get("banks", [])
    new_index = len(existing_banks)
    total = new_index + 1
    runtime = runtime_names(total, new_index)
    draft = {
        "common_config": (saved or {}).get("common_config", {}) if saved else {},
        "banks": list(existing_banks),
    }

    # Update the compose file with the new bank service
    common_raw = draft["common_config"]
    common = {
        key: str(common_raw.get(key, default)).strip()
        for key, default in DEFAULT_COMMON_CONFIG.items()
    }
    # Keep compose usable even if Step 1 wasn't explicitly generated yet.
    if not common.get("eb_application_id"):
        common["eb_application_id"] = str(session.get("eb_application_id", "")).strip()
    common["wizard_url"] = normalize_wizard_url(common.get("wizard_url", ""), fallback_port=3030)
    new_bank = {
        "bank_name": session["bank_name"],
        "bank_country": session["bank_country"],
        "eb_psu_type": session["eb_psu_type"],
        "custom_label": str(session.get("custom_label", "")).strip(),
        "initial_sync_days": session.get("initial_sync_days", "30"),
        "resolved_actual_account": actual_account,
        "status": "complete",
        "runtime": runtime,
    }
    # Rebuild draft with all banks (existing + new)
    draft["common_config"] = common
    draft["banks"].append(new_bank)
    compose_text = build_compose_text(draft)
    storage = _get_bank_runtime_storage(runtime["service_name"], compose_text)

    sync_runtime_shared_files(storage)
    _storage_save_state(
        storage,
        session_id=session["pending_session_id"],
        valid_until=session["valid_until"],
        account_uid=account_uid,
    )
    # Give existing banks runtime info if missing
    for i, bank in enumerate(draft["banks"]):
        if "runtime" not in bank:
            bank["runtime"] = runtime_names(len(draft["banks"]), i)
    compose_text = build_compose_text(draft)
    _write_compose_with_runtime_migration(draft, compose_text)
    save_draft(draft)

    try:
        _bank_session_path(session_id).unlink()
    except Exception:
        pass

    return {"ok": True, "bank_name": session["bank_name"], "slot_name": slot_name(new_index)}


def bank_sessions_status() -> list[dict[str, Any]]:
    """Return session expiry info for all configured banks."""
    saved = load_saved_setup(ROOT_DIR)
    if not saved:
        return []
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else ""
    today = dt.date.today()
    result = []
    banks = saved.get("banks", [])
    for i, bank in enumerate(banks):
        runtime = bank.get("runtime") or runtime_names(len(banks), i)
        storage = _get_bank_runtime_storage(runtime.get("service_name", f"bank-{i + 1}"), compose_text)
        entry: dict[str, Any] = {
            "index": i,
            "bank_name": bank.get("bank_name", ""),
            "service_name": runtime.get("service_name", ""),
            "data_dir": runtime.get("data_dir", ""),
            "valid_until": None,
            "days_remaining": None,
            "runtime_ready": False,
        }
        state = _storage_read_json(storage, "state.json")
        entry["runtime_ready"] = bool(
            str(state.get("eb_session_id", "")).strip()
            and str(state.get("eb_account_uid", "")).strip()
        )
        valid_until_str = str(state.get("eb_session_expiry", "") or state.get("valid_until", "")).strip()
        if valid_until_str:
            try:
                expiry = dt.datetime.fromisoformat(valid_until_str.replace("Z", "+00:00")).date()
                entry["valid_until"] = expiry.isoformat()
                entry["days_remaining"] = (expiry - today).days
            except Exception:
                pass
        result.append(entry)
    return result


def bank_reauth_start(payload: dict[str, Any]) -> dict[str, Any]:
    """Start re-authorization for an existing configured bank (in-place renewal)."""
    bank_index = int(payload.get("bank_index", 0))
    saved = load_saved_setup(ROOT_DIR)
    if not saved or bank_index >= len(saved.get("banks", [])):
        raise ValueError("Bank not found.")
    bank = saved["banks"][bank_index]

    # Allow the frontend to override bank_name / bank_country
    # (needed for legacy compose files that didn't store them)
    bank_name = str(payload.get("bank_name", "") or bank.get("bank_name", "")).strip()
    bank_country = str(payload.get("bank_country", "") or bank.get("bank_country", "")).strip().upper()
    actual_account = str(bank.get("actual_account", "") or bank.get("resolved_actual_account", "")).strip()

    eb_application_id = str(
        payload.get("eb_application_id", "") or
        saved.get("common_config", {}).get("eb_application_id", "")
    ).strip()
    if not eb_application_id:
        raise ValueError("Application ID is required.")
    ensure_master_private_key(str(payload.get("private_key_pem", "")))

    # Detect if bank_name is just the Actual account label (not a persisted ASPSP).
    # If there is exactly one exact connector match, auto-resolve it and continue.
    if not bank_country or bank_name == actual_account or not bank_name:
        if bank_country and bank_name:
            try:
                aspsps = fetch_aspsps(
                    eb_application_id,
                    MASTER_KEY_FILE,
                    country=bank_country,
                    psu_type=bank.get("eb_psu_type", "personal"),
                )
                exact_matches = [
                    item for item in aspsps
                    if str(item.get("name", "")).strip().lower() == bank_name.lower()
                ]
                if len(exact_matches) == 1:
                    bank_name = str(exact_matches[0].get("name", "")).strip() or bank_name
                else:
                    return {
                        "needs_bank_info": True,
                        "bank_index": bank_index,
                        "current_bank_name": bank_name,
                        "actual_account": actual_account,
                    }
            except Exception:
                return {
                    "needs_bank_info": True,
                    "bank_index": bank_index,
                    "current_bank_name": bank_name,
                    "actual_account": actual_account,
                }
        else:
            return {
                "needs_bank_info": True,
                "bank_index": bank_index,
                "current_bank_name": bank_name,
                "actual_account": actual_account,
            }

    # Persist the ASPSP info back into compose if it was missing
    if not bank.get("bank_country") or bank.get("bank_name") != bank_name:
        bank["bank_name"] = bank_name
        bank["bank_country"] = bank_country
        _update_bank_in_compose(saved, bank_index, bank, eb_application_id)

    requested_redirect_url = resolve_bank_redirect_url(
        payload,
        common_wizard_url=str(saved.get("common_config", {}).get("wizard_url", "")).strip(),
        fallback_port=3030,
    )
    auth, used_redirect_url, _ = request_authorisation_with_redirect_fallback(
        app_id=eb_application_id,
        key_file=MASTER_KEY_FILE,
        bank_name=bank_name,
        bank_country=bank_country,
        psu_type=bank.get("eb_psu_type", "personal"),
        preferred_redirect_url=requested_redirect_url,
    )
    session_id = str(uuid.uuid4())
    session = {
        "bank_index": bank_index,
        "bank_name": bank_name,
        "bank_country": bank_country,
        "eb_psu_type": bank.get("eb_psu_type", "personal"),
        "eb_application_id": eb_application_id,
        "pending_state": auth["state"],
        "valid_until": auth["valid_until"],
        "reauth": True,
        "redirect_url": used_redirect_url,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    save_json(_bank_session_path(session_id), session)
    return {"session_id": session_id, "auth_url": auth["auth_url"]}


def bank_reauth_complete(payload: dict[str, Any]) -> dict[str, Any]:
    """Exchange redirect URL code for a re-auth session."""
    session_id = str(payload.get("session_id", ""))
    redirect_url = str(payload.get("redirect_url", "")).strip()
    if not redirect_url:
        raise ValueError("Paste the redirect URL from Enable Banking.")
    session_path = _bank_session_path(session_id)
    session = load_json(session_path)
    if "pending_accounts" in session:
        raise ValueError("Account selection is already pending.")
    code, returned_state = parse_redirect_result(redirect_url)
    if not _states_match(str(session.get("pending_state", "")), returned_state):
        raise ValueError("Redirect state mismatch. Create a fresh authorisation link.")
    response = exchange_code(
        app_id=session["eb_application_id"],
        key_file=MASTER_KEY_FILE,
        code=code,
        state=returned_state,
    )
    accounts = response.get("accounts") or []
    if not accounts:
        raise ValueError("No accounts found for this bank. Make sure you have already connected it on the Enable Banking dashboard (enablebanking.com) before adding it here. If the session expired, reconnect on Enable Banking first, then try again.")
    session["pending_session_id"] = response["session_id"]
    session["pending_accounts"] = accounts
    save_json(session_path, session)
    if len(accounts) == 1:
        return _finalize_bank_reauth(session_id, session, 0)
    return {
        "needs_account_selection": True,
        "session_id": session_id,
        "accounts": summarize_accounts(accounts),
    }


def bank_reauth_select_account(payload: dict[str, Any]) -> dict[str, Any]:
    session_id = str(payload.get("session_id", ""))
    account_index = int(payload.get("account_index", 0))
    session = load_json(_bank_session_path(session_id))
    if "pending_accounts" not in session:
        raise ValueError("No account selection is pending.")
    return _finalize_bank_reauth(session_id, session, account_index)


def _finalize_bank_reauth(session_id: str, session: dict[str, Any], account_index: int) -> dict[str, Any]:
    """Update state.json in-place for the existing bank's data dir. No compose change needed."""
    accounts = session.get("pending_accounts") or []
    if account_index < 0 or account_index >= len(accounts):
        raise ValueError("Invalid account selection.")
    selected_account = accounts[account_index]
    account_uid = resolve_account_uid(selected_account)
    bank_index = int(session.get("bank_index", 0))
    saved = load_saved_setup(ROOT_DIR)
    if not saved or bank_index >= len(saved.get("banks", [])):
        raise ValueError("Bank not found in saved setup.")
    banks = saved["banks"]
    bank = banks[bank_index]
    runtime = bank.get("runtime") or runtime_names(len(banks), bank_index)
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else ""
    storage = _get_bank_runtime_storage(runtime.get("service_name", f"bank-{bank_index + 1}"), compose_text)
    state = _storage_read_json(storage, "state.json")
    state["eb_session_id"] = session["pending_session_id"]
    state["eb_session_expiry"] = session["valid_until"]
    state["eb_account_uid"] = account_uid
    _storage_write_json(storage, "state.json", state)
    try:
        _bank_session_path(session_id).unlink()
    except Exception:
        pass
    return {
        "ok": True,
        "bank_name": session["bank_name"],
        "valid_until": session["valid_until"],
    }


def _archive_removed_bank_data(storage: dict[str, Any], removed_service: str) -> str:
    """Move removed bank data out of active runtime folders or volumes."""
    if not _storage_exists(storage):
        return ""

    if storage.get("mode") == "bind":
        data_dir = Path(storage["path"])
        if data_dir.resolve() == DATA_DIR.resolve():
            archived_any = False
            archive_root = BANK_DATA_ROOT / "_removed"
            archive_root.mkdir(parents=True, exist_ok=True)
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            for filename in ("state.json", "gmail-oauth.json"):
                src = data_dir / filename
                if not src.exists():
                    continue
                dst = archive_root / f"{removed_service}-{stamp}-{filename}"
                src.rename(dst)
                archived_any = True
            return _display_path(archive_root) if archived_any else ""

        archive_root = BANK_DATA_ROOT / "_removed"
        archive_root.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        target = archive_root / f"{removed_service}-{stamp}"
        if target.exists():
            target = archive_root / f"{removed_service}-{stamp}-{uuid.uuid4().hex[:6]}"
        data_dir.rename(target)
        return _display_path(target)

    archive_root = DATA_DIR / "_removed"
    archive_root.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    target = archive_root / f"{removed_service}-{stamp}"
    if target.exists():
        target = archive_root / f"{removed_service}-{stamp}-{uuid.uuid4().hex[:6]}"
    _storage_export_to_dir(storage, target)
    _remove_volume(str(storage["name"]))
    return str(target)


def _reindex_bank_data_dirs(transitions: list[tuple[dict[str, Any], dict[str, Any]]]) -> list[str]:
    """Reindex runtime storage after bank removal."""
    if not transitions:
        return []

    modes = {str(src.get("mode")) for src, _ in transitions}
    modes.update(str(dst.get("mode")) for _, dst in transitions)

    if modes == {"bind"}:
        staged: list[tuple[Path, Path, Path]] = []
        moved: list[str] = []

        for src_storage, dst_storage in transitions:
            src = Path(src_storage["path"])
            dst = Path(dst_storage["path"])
            if src.resolve() == dst.resolve() or not src.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = src.parent / f".tmp-bank-move-{uuid.uuid4().hex[:10]}"
            src.rename(tmp)
            staged.append((tmp, dst, src))

        for tmp, dst, original_src in staged:
            if dst.exists():
                tmp.rename(original_src)
                raise ValueError(f"Cannot reindex bank data folder: target already exists ({dst}).")
            tmp.rename(dst)
            moved.append(f"{_display_path(original_src)} -> {_display_path(dst)}")

        return moved

    if modes != {"volume"}:
        raise ValueError("Cannot reindex bank data across mixed storage modes.")

    staged: list[tuple[str, str, str]] = []
    moved: list[str] = []

    for src_storage, dst_storage in transitions:
        src_name = str(src_storage["name"])
        dst_name = str(dst_storage["name"])
        if src_name == dst_name or not _volume_exists(src_name):
            continue
        tmp_name = f"syncbank-tmp-bank-move-{uuid.uuid4().hex[:10]}"
        _run_volume_copy(src_name, tmp_name)
        _remove_volume(src_name)
        staged.append((tmp_name, dst_name, src_name))

    for tmp_name, dst_name, src_name in staged:
        if _volume_exists(dst_name):
            _remove_volume(tmp_name)
            raise ValueError(f"Cannot reindex bank data volume: target already exists ({dst_name}).")
        _run_volume_copy(tmp_name, dst_name)
        _remove_volume(tmp_name)
        moved.append(f"docker volume {src_name} -> docker volume {dst_name}")

    return moved


def remove_configured_bank(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove one configured bank for real: compose + data + running containers."""
    saved = load_saved_setup(ROOT_DIR)
    if not saved or not saved.get("banks"):
        raise ValueError("No configured banks found.")

    banks = saved.get("banks", [])
    bank_index = int(payload.get("bank_index", -1))
    if bank_index < 0 or bank_index >= len(banks):
        raise ValueError("Invalid bank index.")

    remove_data = bool(payload.get("remove_data", True))
    old_total = len(banks)
    removed_bank = banks[bank_index]
    removed_runtime = removed_bank.get("runtime") or runtime_names(old_total, bank_index)
    removed_service = str(removed_runtime.get("service_name", f"bank-{bank_index + 1}"))
    removed_label = (
        str(removed_bank.get("custom_label", "")).strip()
        or str(removed_bank.get("actual_account", "")).strip()
        or str(removed_bank.get("bank_name", "")).strip()
        or slot_name(bank_index)
    )
    current_compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else build_compose_text(saved)
    removed_storage = _get_bank_runtime_storage(removed_service, current_compose_text)

    # Build remaining banks preserving metadata, but reindex runtime slots.
    remaining_entries: list[tuple[int, dict[str, Any]]] = []
    for i, bank in enumerate(banks):
        if i == bank_index:
            continue
        remaining_entries.append((i, dict(bank)))

    # First archive removed bank data so target slots can be reused safely.
    archived_to = ""
    if remove_data or _storage_exists(removed_storage):
        archived_to = _archive_removed_bank_data(removed_storage, removed_service)

    # Reindex remaining runtime folders/services to keep contiguous bank-N slots.
    updated_banks: list[dict[str, Any]] = []
    new_total = len(remaining_entries)
    for new_index, (old_index, bank) in enumerate(remaining_entries):
        new_runtime = runtime_names(new_total, new_index)
        bank["runtime"] = new_runtime
        if "status" not in bank:
            bank["status"] = "complete"
        updated_banks.append(bank)

    draft = {
        "common_config": saved.get("common_config", {}),
        "banks": updated_banks,
    }
    compose_text = build_compose_text(draft)
    transitions: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for new_index, (old_index, old_bank) in enumerate(remaining_entries):
        old_runtime = old_bank.get("runtime") or runtime_names(old_total, old_index)
        new_runtime = updated_banks[new_index].get("runtime") or runtime_names(new_total, new_index)
        transitions.append((
            _get_bank_runtime_storage(str(old_runtime.get("service_name", f"bank-{old_index + 1}")), current_compose_text),
            _get_bank_runtime_storage(str(new_runtime.get("service_name", f"bank-{new_index + 1}")), compose_text),
        ))

    moved_dirs = _reindex_bank_data_dirs(transitions)
    _write_compose_with_runtime_migration(draft, compose_text)
    save_draft(draft)

    # Keep per-bank Google token files in sync (if shared token exists).
    for i, bank in enumerate(draft.get("banks", [])):
        runtime = bank.get("runtime") or runtime_names(len(draft["banks"]), i)
        storage = _get_bank_runtime_storage(runtime["service_name"], compose_text)
        sync_runtime_shared_files(storage)

    restart_warning = ""
    try:
        # Applies compose changes and removes orphaned bank containers.
        docker_restart()
    except Exception as exc:
        restart_warning = str(exc)

    details: list[str] = [f"Disconnected \"{removed_label}\"."]
    if archived_to:
        details.append(f"Data moved to {archived_to}.")
    if moved_dirs:
        details.append("Reindexed bank data folders.")
    if restart_warning:
        lowered = restart_warning.lower()
        if "docker compose is not available" in lowered or "cli mismatch" in lowered:
            details.append("Config saved. Restart sync manually from Terminal.")
        else:
            details.append(f"Config saved, but Docker restart failed: {restart_warning}")
    else:
        details.append("Containers refreshed.")

    return {
        "ok": True,
        "message": " ".join(details),
        "removed_bank": removed_label,
        "archived_to": archived_to,
        "moved_dirs": moved_dirs,
        "restart_warning": restart_warning,
        "compose_text": compose_text,
    }
 
 
def _remove_file_if_exists(path: Path, removed_files: list[str], failed_files: list[str]) -> None:
    try:
        if path.exists() and path.is_file():
            path.unlink()
            removed_files.append(str(path))
    except Exception as exc:
        failed_files.append(f"{path}: {exc}")


def cleanup_destination_artifacts(disabled_destinations: list[Any]) -> dict[str, list[str]]:
    disabled = {
        str(name or "").strip()
        for name in disabled_destinations
        if str(name or "").strip()
    }
    removed_files: list[str] = []
    failed_files: list[str] = []

    if "google_sheets" in disabled:
        google_paths = [
            GOOGLE_TOKEN_FILE,
            GOOGLE_AUTH_STATE_FILE,
            GOOGLE_CLIENT_DATA_FILE,
            GOOGLE_CLIENT_ROOT_FILE,
            BANK_DATA_ROOT / "gmail-oauth.json",
            BANK_DATA_ROOT / ".gmail-auth-state.json",
            BANK_DATA_ROOT / "google-oauth-client.json",
            LEGACY_BANK_DATA_ROOT / "gmail-oauth.json",
            LEGACY_BANK_DATA_ROOT / ".gmail-auth-state.json",
            LEGACY_BANK_DATA_ROOT / "google-oauth-client.json",
        ]
        for path in google_paths:
            _remove_file_if_exists(path, removed_files, failed_files)
        for token_file in sorted(BANK_DATA_ROOT.glob("bank-*/gmail-oauth.json")):
            _remove_file_if_exists(token_file, removed_files, failed_files)
        compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else ""
        for service_name in _list_bank_services_from_compose(compose_text):
            storage = _get_bank_runtime_storage(service_name, compose_text)
            token_label = _storage_entry_label(storage, "gmail-oauth.json")
            try:
                _storage_delete_relative(storage, "gmail-oauth.json")
                removed_files.append(token_label)
            except Exception as exc:
                failed_files.append(f"{token_label}: {exc}")

    return {
        "removed_files": removed_files,
        "failed_files": failed_files,
    }


def clear_google_auth_files() -> dict[str, Any]:
    cleanup_summary = cleanup_destination_artifacts(["google_sheets"])

    draft = load_json(DRAFT_FILE)
    if draft:
        common = draft.setdefault("common_config", {})
        common["sheets_spreadsheet_id"] = ""
        save_draft(draft)

    gmail_status = gmail_auth_status(GOOGLE_TOKEN_FILE, active_google_client_file())
    return {
        "ok": True,
        "cleanup": cleanup_summary,
        "gmail_auth": gmail_status,
    }


def _migrate_runtime_storage_to_named_volumes(draft: dict[str, Any], compose_text: str) -> dict[str, list[str]]:
    summary: dict[str, list[str]] = {"migrated": [], "backed_up": [], "removed": []}
    current_compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else ""
    backup_root = DATA_DIR / "migration-backup"
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    def _migrate_one(label: str, source_storage: dict[str, Any], target_storage: dict[str, Any]) -> None:
        if target_storage.get("mode") != "volume":
            return
        _ensure_compose_volume(str(target_storage["name"]))
        if source_storage.get("mode") == "volume" and source_storage.get("name") == target_storage.get("name"):
            return
        if not _storage_exists(source_storage):
            return

        backup_dir = backup_root / f"{label}-{stamp}"
        _storage_export_to_dir(source_storage, backup_dir)
        summary["backed_up"].append(str(backup_dir))

        _storage_copy_contents(source_storage, target_storage)
        summary["migrated"].append(f"{_storage_label(source_storage)} -> {_storage_label(target_storage)}")

        if source_storage.get("mode") == "bind":
            source_path = Path(source_storage["path"])
            if source_path.exists():
                shutil.rmtree(source_path, ignore_errors=True)
                summary["removed"].append(str(source_path))
            return

        source_name = str(source_storage["name"])
        _remove_volume(source_name)
        summary["removed"].append(f"docker volume {source_name}")

    if re.search(r"^  actual-budget:\s*$", compose_text, re.MULTILINE):
        _migrate_one("actual-budget", _get_actual_runtime_storage(current_compose_text), _get_actual_runtime_storage(compose_text))

    for index, bank in enumerate(draft.get("banks", [])):
        runtime = bank.get("runtime") or runtime_names(len(draft["banks"]), index)
        service_name = runtime["service_name"]
        _migrate_one(
            service_name,
            _get_bank_runtime_storage(service_name, current_compose_text),
            _get_bank_runtime_storage(service_name, compose_text),
        )

    return summary


def _write_compose_with_runtime_migration(draft: dict[str, Any], compose_text: str) -> dict[str, list[str]]:
    migration_summary = _migrate_runtime_storage_to_named_volumes(draft, compose_text)
    COMPOSE_FILE.write_text(compose_text)
    return migration_summary


def generate_compose(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Regenerate docker-compose.yml from the current draft or saved setup."""
    saved = load_saved_setup(ROOT_DIR)
    draft = load_json(DRAFT_FILE)
    if not draft or not draft.get("banks"):
        # Fall back to saved setup (reads existing docker-compose.yml)
        if not saved or not saved.get("banks"):
            raise ValueError("No bank configuration found. Complete bank setup first.")
        # Build a draft-like structure from saved setup
        banks = saved["banks"]
        for i, bank in enumerate(banks):
            if "runtime" not in bank:
                bank["runtime"] = runtime_names(len(banks), i)
            if "status" not in bank:
                bank["status"] = "complete"
        draft = {"common_config": saved["common_config"], "banks": banks}
    else:
        # Protect against accidental field loss: if draft has empty common values,
        # keep previously saved non-empty values from compose/env sources.
        draft["common_config"] = fill_missing_common_from_saved(
            draft.get("common_config", {}),
            (saved or {}).get("common_config", {}),
        )
    cleanup_summary: dict[str, list[str]] = {"removed_files": [], "failed_files": []}

    # Merge any common config overrides sent from the wizard UI
    if payload:
        common = draft.setdefault("common_config", {})
        clear_common_keys = payload.get("clear_common_keys", [])
        if isinstance(clear_common_keys, list):
            for key in clear_common_keys:
                key_name = str(key or "").strip()
                if key_name in DEFAULT_COMMON_CONFIG:
                    common[key_name] = ""

        for key in ("wizard_url", "sync_daily_time", "sync_interval_hours", "sync_timezone", "initial_sync_days", "actual_url",
                    "actual_password", "actual_sync_id", "eb_application_id",
                    "account_holder_name", "notify_email", "smtp_user", "smtp_password",
                    "notion_api_key", "notion_database_id",
                    "airtable_access_token", "airtable_base_id", "airtable_table_id",
                    "airtable_field_title", "airtable_field_amount", "airtable_field_date",
                    "airtable_field_account", "airtable_field_currency", "airtable_field_payee",
                    "airtable_field_notes", "airtable_field_status", "airtable_field_cleared",
                    "airtable_field_entry_ref",
                    "sheets_spreadsheet_id", "csv_folder", "csv_format"):
            if key in payload and str(payload[key]).strip():
                common[key] = str(payload[key]).strip()

        if _as_bool(payload.get("clear_notion_relation", False)):
            os.environ["NOTION_BANK_ACCOUNTS_DB_ID"] = ""
            os.environ["NOTION_BANK_ACCOUNT_MAP"] = "{}"
            if os.environ.get("NOTION_PROP_ACCOUNT_TYPE", "").strip().lower() == "relation":
                os.environ["NOTION_PROP_ACCOUNT_TYPE"] = "select"

        # Keep Notion relation mapping in sync with what the UI currently shows.
        if "notion_bank_accounts_db_id" in payload:
            os.environ["NOTION_BANK_ACCOUNTS_DB_ID"] = str(payload.get("notion_bank_accounts_db_id", "")).strip()
        if "notion_bank_account_map" in payload and isinstance(payload.get("notion_bank_account_map"), dict):
            account_map_json = json.dumps(payload.get("notion_bank_account_map") or {}, ensure_ascii=False)
            os.environ["NOTION_BANK_ACCOUNT_MAP"] = account_map_json
            if os.environ.get("NOTION_BANK_ACCOUNTS_DB_ID", "").strip():
                os.environ["NOTION_PROP_ACCOUNT_TYPE"] = "relation"
        # Apply custom labels from wizard UI to banks
        bank_labels = payload.get("bank_labels", [])
        if isinstance(bank_labels, list):
            for i, label in enumerate(bank_labels):
                if i < len(draft.get("banks", [])):
                    normalized_label = str(label).strip()
                    draft["banks"][i]["custom_label"] = normalized_label
                    # Keep persisted Actual target aligned with the latest custom label.
                    if normalized_label:
                        draft["banks"][i]["actual_account"] = normalized_label
                        draft["banks"][i]["resolved_actual_account"] = normalized_label
        cleanup_destinations = payload.get("cleanup_destinations", [])
        if isinstance(cleanup_destinations, list):
            cleanup_summary = cleanup_destination_artifacts(cleanup_destinations)
    compose_text = build_compose_text(draft)
    migration_summary = _write_compose_with_runtime_migration(draft, compose_text)
    save_draft(draft)
    # Re-copy shared files to every bank data dir so Docker containers get
    # the latest version (e.g. updated Google OAuth token with new scopes).
    for i, bank in enumerate(draft.get("banks", [])):
        runtime = bank.get("runtime") or runtime_names(len(draft["banks"]), i)
        storage = _get_bank_runtime_storage(runtime["service_name"], compose_text)
        sync_runtime_shared_files(storage)
    return {
        "ok": True,
        "compose_text": compose_text,
        "cleanup": cleanup_summary,
        "migration": migration_summary,
    }


def clear_draft() -> dict[str, Any]:
    if DRAFT_FILE.exists():
        DRAFT_FILE.unlink()
    return {"ok": True}


def save_common_overrides(payload: dict[str, Any]) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    updates: dict[str, str] = {}

    if "csv_folder" in payload:
        csv_folder = str(payload.get("csv_folder", "")).strip()
        if not csv_folder:
            raise ValueError("CSV folder cannot be empty.")
        updates["csv_folder"] = csv_folder

    if "csv_format" in payload:
        csv_format = str(payload.get("csv_format", "")).strip() or DEFAULT_COMMON_CONFIG["csv_format"]
        if csv_format not in {"excel_eu", "standard"}:
            raise ValueError("CSV format must be either excel_eu or standard.")
        updates["csv_format"] = csv_format

    if "sheets_spreadsheet_id" in payload:
        spreadsheet_id = str(payload.get("sheets_spreadsheet_id", "")).strip()
        if not spreadsheet_id:
            raise ValueError("Google Sheets ID cannot be empty.")
        updates["sheets_spreadsheet_id"] = spreadsheet_id

    if not updates:
        raise ValueError("No supported fields to save.")

    saved = load_saved_setup(ROOT_DIR) or {"common_config": {}, "banks": []}
    common = recover_common_config(saved.get("common_config", {}) if isinstance(saved, dict) else {})
    common.update(updates)
    saved["common_config"] = common
    save_saved_config(saved)

    draft = load_json(DRAFT_FILE)
    if isinstance(draft, dict) and draft:
        draft_common = draft.setdefault("common_config", {})
        if isinstance(draft_common, dict):
            draft_common.update(updates)
        save_draft(draft)

    ui_draft = load_ui_draft()
    if isinstance(ui_draft, dict) and ui_draft:
        ui_draft.update(updates)
        save_ui_draft(ui_draft)

    return {"ok": True, "saved": updates}


def _service_compose_block(service_name: str, compose_text: str) -> str:
    import re as _re
    pattern = rf"^  {_re.escape(service_name)}:\n(.*?)(?=^  [A-Za-z0-9._-]+:\s*$|^networks:\s*$|^volumes:\s*$|\Z)"
    block = _re.search(pattern, compose_text, _re.MULTILINE | _re.DOTALL)
    return block.group(0) if block else ""


def _service_container_name(service_name: str, compose_text: str) -> str:
    import re as _re
    block = _service_compose_block(service_name, compose_text)
    match = _re.search(r'^\s+container_name:\s*(?:"([^"]*)"|\'([^\']*)\'|([^\n#]+))', block, _re.MULTILINE)
    if match:
        container_name = (match.group(1) or match.group(2) or match.group(3) or "").strip()
        if container_name:
            return container_name
    return service_name


def _bind_storage(path: Path) -> dict[str, Any]:
    return {"mode": "bind", "path": path}


def _volume_storage(name: str) -> dict[str, Any]:
    return {"mode": "volume", "name": name}


def _resolve_host_config_bind_source() -> Path:
    raw = str(os.environ.get("SYNCBANK_CONFIG_DIR_HOST", str(DATA_DIR))).strip() or str(DATA_DIR)
    if _is_windows_style_path(raw):
        normalized = raw.replace("\\", "/")
        return Path(normalized)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path.resolve()


def _resolve_host_install_root_from_app_bind() -> Path:
    """Resolve host SyncBank install root from wizard app bind mount/env.

    Preferred source is SYNCBANK_APP_HOST_PATH, which points to the host path
    mounted as /app inside the wizard container.
    """
    raw = str(os.environ.get("SYNCBANK_APP_HOST_PATH", "")).strip()
    if raw:
        if _is_windows_style_path(raw):
            normalized = raw.replace("\\", "/")
            if normalized.lower().endswith("/app"):
                normalized = normalized[: -4]
            return Path(normalized)
        app_path = Path(raw).expanduser()
        if not app_path.is_absolute():
            app_path = (ROOT_DIR / app_path).resolve()
        # Expected ".../<install-root>/app" => parent is install root.
        if app_path.name.lower() == "app":
            return app_path.parent.resolve()
        return app_path.resolve()
    return ROOT_DIR.resolve()


def _is_windows_style_path(raw: str) -> bool:
    text = str(raw or "").strip()
    return bool(re.match(r"^[A-Za-z]:[\\/]", text))


def _default_desktop_path_from_install_root() -> str:
    """Return Desktop path based on detected host install root style.

    - Windows host paths are returned as `<drive>:/Users/<name>/Desktop` style.
    - POSIX host paths are returned as `/home/<name>/Desktop` or `/Users/<name>/Desktop`.
    """
    config_root = str(_resolve_host_config_bind_source()).strip()
    if config_root.endswith("-backup-last"):
        config_root = config_root[: -len("-backup-last")]

    if _is_windows_style_path(config_root):
        normalized = config_root.replace("\\", "/")
        parts = normalized.split("/")
        # Expected: C:/Users/<user>/AppData/Local/SyncBank
        if len(parts) >= 3:
            return "/".join(parts[:3] + ["Desktop"])
        drive = parts[0] if parts else "C:"
        return f"{drive}/Users/Desktop"

    # macOS expected: /Users/<user>/Library/Application Support/SyncBank
    m = re.match(r"^(/Users/[^/]+)/", config_root)
    if m:
        return f"{m.group(1)}/Desktop"

    # Linux expected: /home/<user>/.local/share/SyncBank or $XDG_DATA_HOME/SyncBank
    m = re.match(r"^(/home/[^/]+)/", config_root)
    if m:
        return f"{m.group(1)}/Desktop"

    # Fallback: derive from install root; if still container path, use ~/Desktop
    install_root = str(_resolve_host_install_root_from_app_bind()).strip()
    if install_root.startswith("/workspace"):
        return str((Path.home() / "Desktop").resolve())
    install_path = Path(install_root)
    return str((install_path.parent / "Desktop").resolve())


def _resolve_runtime_config_access_root() -> Path:
    raw = str(os.environ.get("SYNCBANK_CONFIG_DIR", str(DATA_DIR))).strip() or str(DATA_DIR)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path.resolve()


def _run_volume_helper(
    volume_name: str,
    python_code: str,
    *,
    args: list[str] | None = None,
    stdin_text: str | None = None,
    mount_config: bool = False,
) -> str:
    docker_bin = _find_docker()
    cmd = [docker_bin, "run", "--rm"]
    if stdin_text is not None:
        cmd.append("-i")
    cmd.extend(["-v", f"{volume_name}:/data"])
    if mount_config:
        config_host = _resolve_host_config_bind_source()
        config_host.mkdir(parents=True, exist_ok=True)
        cmd.extend(["-v", f"{config_host}:/syncbank-config:ro"])
    cmd.extend(["python:3.12-slim", "python", "-c", python_code, *(args or [])])
    result = subprocess.run(
        cmd,
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        input=stdin_text,
    )
    if result.returncode != 0:
        raise ValueError(_compact_docker_error((result.stderr or "") + "\n" + (result.stdout or "")))
    return result.stdout


def _run_volume_copy(
    source_volume: str,
    target_volume: str,
    *,
    source_subdir: str = ".",
    target_subdir: str = ".",
) -> None:
    docker_bin = _find_docker()
    python_code = """
import shutil
from pathlib import Path

source_root = Path("/from")
target_root = Path("/to")
source = (source_root / SOURCE_SUBDIR).resolve()
target = (target_root / TARGET_SUBDIR).resolve()

if not str(source).startswith(str(source_root.resolve())):
    raise SystemExit("invalid source path")
if not str(target).startswith(str(target_root.resolve())):
    raise SystemExit("invalid target path")
if not source.exists():
    raise SystemExit(0)

target.mkdir(parents=True, exist_ok=True)
for entry in source.iterdir():
    destination = target / entry.name
    if destination.exists():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        else:
            destination.unlink()
    if entry.is_dir() and not entry.is_symlink():
        shutil.copytree(entry, destination)
    else:
        shutil.copy2(entry, destination)
"""
    env = [
        "-e", f"SOURCE_SUBDIR={source_subdir}",
        "-e", f"TARGET_SUBDIR={target_subdir}",
    ]
    cmd = [
        docker_bin,
        "run",
        "--rm",
        *env,
        "-v",
        f"{source_volume}:/from",
        "-v",
        f"{target_volume}:/to",
        "python:3.12-slim",
        "python",
        "-c",
        python_code,
    ]
    result = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(_compact_docker_error((result.stderr or "") + "\n" + (result.stdout or "")))


def _run_host_to_volume_copy(source_dir: Path, target_volume: str) -> None:
    docker_bin = _find_docker()
    source_dir = source_dir.resolve()
    source_dir.mkdir(parents=True, exist_ok=True)
    python_code = """
import shutil
from pathlib import Path

source = Path("/from")
target = Path("/to")
target.mkdir(parents=True, exist_ok=True)
for entry in source.iterdir():
    destination = target / entry.name
    if destination.exists():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        else:
            destination.unlink()
    if entry.is_dir() and not entry.is_symlink():
        shutil.copytree(entry, destination)
    else:
        shutil.copy2(entry, destination)
"""
    cmd = [
        docker_bin,
        "run",
        "--rm",
        "-v",
        f"{source_dir}:/from:ro",
        "-v",
        f"{target_volume}:/to",
        "python:3.12-slim",
        "python",
        "-c",
        python_code,
    ]
    result = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(_compact_docker_error((result.stderr or "") + "\n" + (result.stdout or "")))


def _run_container_path_to_volume_copy(source_dir: Path, target_volume: str) -> None:
    """Copy a container-internal directory to a named volume via base64-encoded tar stdin."""
    import base64, io, tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        if source_dir.exists():
            for entry in source_dir.rglob("*"):
                if entry.is_file():
                    tf.add(entry, arcname=str(entry.relative_to(source_dir)))
    tar_b64 = base64.b64encode(buf.getvalue()).decode()
    if not tar_b64:
        return
    _run_volume_helper(
        target_volume,
        (
            "import base64, io, sys, tarfile; "
            "from pathlib import Path; "
            "data = Path('/data'); data.mkdir(parents=True, exist_ok=True); "
            "raw = base64.b64decode(sys.stdin.read().strip()); "
            "tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz').extractall(data)"
        ),
        stdin_text=tar_b64,
    )


def _run_volume_to_host_copy(source_volume: str, target_dir: Path) -> None:
    docker_bin = _find_docker()
    target_dir = target_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    python_code = """
import shutil
from pathlib import Path

source = Path("/from")
target = Path("/to")
target.mkdir(parents=True, exist_ok=True)
for entry in source.iterdir():
    destination = target / entry.name
    if destination.exists():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        else:
            destination.unlink()
    if entry.is_dir() and not entry.is_symlink():
        shutil.copytree(entry, destination)
    else:
        shutil.copy2(entry, destination)
"""
    cmd = [
        docker_bin,
        "run",
        "--rm",
        "-v",
        f"{source_volume}:/from:ro",
        "-v",
        f"{target_dir}:/to",
        "python:3.12-slim",
        "python",
        "-c",
        python_code,
    ]
    result = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(_compact_docker_error((result.stderr or "") + "\n" + (result.stdout or "")))


def _volume_exists(volume_name: str) -> bool:
    docker_bin = _find_docker()
    result = subprocess.run(
        [docker_bin, "volume", "inspect", volume_name],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _desired_compose_volume_labels(volume_name: str) -> dict[str, str]:
    return {
        "com.docker.compose.project": "sync-bank",
        "com.docker.compose.volume": volume_name,
    }


def _inspect_volume_labels(volume_name: str) -> dict[str, str]:
    docker_bin = _find_docker()
    result = subprocess.run(
        [docker_bin, "volume", "inspect", volume_name],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return {}
    try:
        payload = json.loads(result.stdout or "[]")
        if not isinstance(payload, list) or not payload:
            return {}
        labels = (((payload[0] or {}).get("Labels")) or {})
        return {str(key): str(value) for key, value in dict(labels).items()}
    except Exception:
        return {}


def _create_compose_volume(volume_name: str) -> None:
    docker_bin = _find_docker()
    labels = _desired_compose_volume_labels(volume_name)
    cmd = [docker_bin, "volume", "create"]
    for key, value in labels.items():
        cmd.extend(["--label", f"{key}={value}"])
    cmd.append(volume_name)
    result = subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(_compact_docker_error((result.stderr or "") + "\n" + (result.stdout or "")))


def _ensure_compose_volume(volume_name: str) -> bool:
    desired = _desired_compose_volume_labels(volume_name)
    if not _volume_exists(volume_name):
        _create_compose_volume(volume_name)
        return True

    labels = _inspect_volume_labels(volume_name)
    if all(labels.get(key) == value for key, value in desired.items()):
        return True

    try:
        tmp_name = f"syncbank-volume-adopt-{uuid.uuid4().hex[:10]}"
        _create_compose_volume(tmp_name)
        _run_volume_copy(volume_name, tmp_name)
        _remove_volume(volume_name)
        _create_compose_volume(volume_name)
        _run_volume_copy(tmp_name, volume_name)
        _remove_volume(tmp_name)
        return True
    except Exception:
        return False


def _remove_volume(volume_name: str) -> None:
    docker_bin = _find_docker()
    result = subprocess.run(
        [docker_bin, "volume", "rm", "-f", volume_name],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        lowered = str(result.stderr or result.stdout or "").lower()
        if "no such volume" in lowered:
            return
        raise ValueError(_compact_docker_error((result.stderr or "") + "\n" + (result.stdout or "")))


def _storage_exists(storage: dict[str, Any]) -> bool:
    if storage.get("mode") == "bind":
        path = Path(storage["path"])
        return path.exists() and any(path.iterdir()) if path.is_dir() else path.exists()
    return _volume_exists(str(storage["name"]))


def _storage_label(storage: dict[str, Any]) -> str:
    if storage.get("mode") == "bind":
        return _display_path(Path(storage["path"]))
    return f"docker volume {storage['name']}"


def _storage_entry_label(storage: dict[str, Any], relative_path: str) -> str:
    relative = relative_path.strip("/").replace("\\", "/")
    if storage.get("mode") == "bind":
        return str(Path(storage["path"]) / relative)
    return f"docker volume {storage['name']}::{relative}"


def _storage_delete_relative(storage: dict[str, Any], relative_path: str) -> None:
    normalized = relative_path.strip("/").replace("\\", "/")
    if storage.get("mode") == "bind":
        target = Path(storage["path"]) / normalized
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink()
        return

    _run_volume_helper(
        str(storage["name"]),
        """
from pathlib import Path
import shutil
import sys

target = Path("/data") / sys.argv[1]
if target.exists():
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
""",
        args=[normalized],
    )


def _storage_export_to_dir(storage: dict[str, Any], target_dir: Path) -> None:
    if storage.get("mode") == "bind":
        source_dir = Path(storage["path"])
        target_dir.mkdir(parents=True, exist_ok=True)
        for entry in source_dir.iterdir() if source_dir.exists() else []:
            destination = target_dir / entry.name
            if destination.exists():
                if destination.is_dir() and not destination.is_symlink():
                    shutil.rmtree(destination)
                else:
                    destination.unlink()
            if entry.is_dir() and not entry.is_symlink():
                shutil.copytree(entry, destination)
            else:
                shutil.copy2(entry, destination)
        return

    _run_volume_to_host_copy(str(storage["name"]), target_dir)


def _storage_copy_contents(src: dict[str, Any], dst: dict[str, Any]) -> None:
    src_mode = src.get("mode")
    dst_mode = dst.get("mode")
    if src_mode == "bind" and dst_mode == "bind":
        source_dir = Path(src["path"])
        target_dir = Path(dst["path"])
        target_dir.mkdir(parents=True, exist_ok=True)
        for entry in source_dir.iterdir() if source_dir.exists() else []:
            destination = target_dir / entry.name
            if destination.exists():
                if destination.is_dir() and not destination.is_symlink():
                    shutil.rmtree(destination)
                else:
                    destination.unlink()
            if entry.is_dir() and not entry.is_symlink():
                shutil.copytree(entry, destination)
            else:
                shutil.copy2(entry, destination)
        return
    if src_mode == "bind" and dst_mode == "volume":
        _ensure_compose_volume(str(dst["name"]))
        src_path = Path(src["path"])
        if src_path.exists() and any(src_path.iterdir() if src_path.is_dir() else []):
            try:
                _run_host_to_volume_copy(src_path, str(dst["name"]))
            except ValueError:
                # If bind mount is a container-internal path (not a host path),
                # fall back to tar-via-stdin transfer.
                _run_container_path_to_volume_copy(src_path, str(dst["name"]))
        return
    if src_mode == "volume" and dst_mode == "bind":
        _run_volume_to_host_copy(str(src["name"]), Path(dst["path"]))
        return
    _ensure_compose_volume(str(dst["name"]))
    _run_volume_copy(str(src["name"]), str(dst["name"]))


def _list_bank_services_from_compose(compose_text: str) -> list[str]:
    return re.findall(r"^  (bank-\d+):", compose_text, re.MULTILINE)


def _get_service_runtime_storage(
    service_name: str,
    compose_text: str,
    *,
    bind_candidates: list[Path],
    volume_fallback: str | None = None,
) -> dict[str, Any]:
    import re as _re
    block = _service_compose_block(service_name, compose_text)
    if block:
        bind_match = _re.search(r'-\s+"?([^"\n]+):/data"?(?:\s|$)', block)
        if bind_match:
            raw_source = bind_match.group(1).strip()
            if raw_source.startswith("${SYNCBANK_CONFIG_DIR_HOST:-"):
                suffix = raw_source.split("}", 1)[1].lstrip("/")
                root = _resolve_runtime_config_access_root()
                return _bind_storage(root / suffix if suffix else root)
            if "/" in raw_source or "\\" in raw_source or raw_source.startswith("."):
                source_path = Path(raw_source).expanduser()
                if not source_path.is_absolute():
                    source_path = ROOT_DIR / source_path
                return _bind_storage(source_path.resolve())
        volume_match = _re.search(r"-\s+([A-Za-z0-9._-]+):/data(?:\s|$)", block)
        if volume_match:
            return _volume_storage(volume_match.group(1).strip())
    for candidate in bind_candidates:
        if candidate.exists():
            return _bind_storage(candidate)
    if volume_fallback:
        return _volume_storage(volume_fallback)
    return _bind_storage(bind_candidates[0])


def _get_bank_runtime_storage(svc: str, compose_text: str) -> dict[str, Any]:
    """Return runtime storage details for a bank service."""
    import re as _re
    candidates: list[Path] = []
    m = _re.match(r"bank-(\d+)$", svc.strip())
    if m:
        index = m.group(1)
        candidates.extend(
            [
                BANK_DATA_ROOT / f"bank-{index}",
                LEGACY_BANK_DATA_ROOT / f"bank-{index}",
                ROOT_DIR / f"data-bank-{index}",
            ]
        )
        if index == "1":
            candidates.append(ROOT_DIR / "data")
    candidates.append(ROOT_DIR / f"data-{svc}")
    return _get_service_runtime_storage(
        svc,
        compose_text,
        bind_candidates=candidates,
        volume_fallback=f"syncbank-{svc}-data",
    )


def _get_actual_runtime_storage(compose_text: str) -> dict[str, Any]:
    return _get_service_runtime_storage(
        "actual-budget",
        compose_text,
        bind_candidates=[ACTUAL_DATA_ROOT, LEGACY_ACTUAL_DATA_ROOT],
        volume_fallback=ACTUAL_VOLUME_NAME,
    )


def _migrate_legacy_actual_data_layout() -> dict[str, list[str]]:
    result: dict[str, list[str]] = {"moved": [], "skipped": []}
    if not LEGACY_ACTUAL_DATA_ROOT.exists():
        return result
    if ACTUAL_DATA_ROOT.exists():
        result["skipped"].append(f"{LEGACY_ACTUAL_DATA_ROOT.name} (target exists)")
        return result
    ACTUAL_DATA_ROOT.parent.mkdir(parents=True, exist_ok=True)
    try:
        LEGACY_ACTUAL_DATA_ROOT.rename(ACTUAL_DATA_ROOT)
        result["moved"].append(f"{LEGACY_ACTUAL_DATA_ROOT.name} -> {_display_path(ACTUAL_DATA_ROOT)}")
    except Exception as exc:
        result["skipped"].append(f"{LEGACY_ACTUAL_DATA_ROOT.name} ({exc})")
    return result


def _volume_has_actual_payload(volume_name: str) -> bool:
    if not _volume_exists(volume_name):
        return False
    try:
        output = _run_volume_helper(
            volume_name,
            (
                "from pathlib import Path; "
                "data = Path('/data'); "
                "account_db = data / 'server-files' / 'account.sqlite'; "
                "user_files = data / 'user-files'; "
                "has_user_files = user_files.exists() and any(user_files.iterdir()); "
                "print('1' if account_db.exists() or has_user_files else '0')"
            ),
        ).strip()
        return output == "1"
    except Exception:
        return False


def _migrate_legacy_actual_named_volumes(target_volume: str = ACTUAL_VOLUME_NAME) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {"migrated": [], "skipped": []}
    _ensure_compose_volume(target_volume)

    target_has_payload = _volume_has_actual_payload(target_volume)
    for legacy_volume in ACTUAL_LEGACY_VOLUME_NAMES:
        if legacy_volume == target_volume:
            continue
        if not _volume_exists(legacy_volume):
            continue
        if not _volume_has_actual_payload(legacy_volume):
            result["skipped"].append(f"{legacy_volume} (empty)")
            continue
        if target_has_payload:
            result["skipped"].append(f"{legacy_volume} (target already has data)")
            continue
        _run_volume_copy(legacy_volume, target_volume)
        target_has_payload = True
        result["migrated"].append(f"{legacy_volume} -> {target_volume}")
    return result


def _storage_read_json(storage: dict[str, Any], relative_path: str) -> dict[str, Any]:
    if storage.get("mode") == "bind":
        target = Path(storage["path"]) / relative_path
        if not target.exists():
            return {}
        return load_json(target)

    output = _run_volume_helper(
        str(storage["name"]),
        (
            "import json, sys; "
            "from pathlib import Path; "
            "path = Path('/data') / sys.argv[1]; "
            "sys.stdout.write(path.read_text(encoding='utf-8') if path.exists() else '{}')"
        ),
        args=[relative_path],
    ).strip()
    if not output:
        return {}
    return json.loads(output)


def _storage_write_json(storage: dict[str, Any], relative_path: str, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, indent=2) + "\n"
    if storage.get("mode") == "bind":
        target = Path(storage["path"]) / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return

    _run_volume_helper(
        str(storage["name"]),
        (
            "import sys; "
            "from pathlib import Path; "
            "path = Path('/data') / sys.argv[1]; "
            "path.parent.mkdir(parents=True, exist_ok=True); "
            "path.write_text(sys.stdin.read(), encoding='utf-8')"
        ),
        args=[relative_path],
        stdin_text=text,
    )


def _storage_sync_runtime_shared_files(storage: dict[str, Any]) -> None:
    if storage.get("mode") == "bind":
        data_dir = Path(storage["path"])
        data_dir.mkdir(parents=True, exist_ok=True)
        if MASTER_KEY_FILE.exists():
            copy_master_key(data_dir / "private.pem")
        copy_google_token(data_dir / "gmail-oauth.json")
        return

    import base64, json as _json
    config_dir = Path(os.environ.get("SYNCBANK_CONFIG_DIR", "/syncbank-config"))
    payloads: dict[str, str] = {}
    for fname in ("private.pem", "gmail-oauth.json"):
        fpath = config_dir / fname
        if fpath.exists():
            payloads[fname] = base64.b64encode(fpath.read_bytes()).decode()
    if not payloads:
        return
    stdin_json = _json.dumps(payloads)
    _run_volume_helper(
        str(storage["name"]),
        (
            "import base64, json, sys; "
            "from pathlib import Path; "
            "data = Path('/data'); data.mkdir(parents=True, exist_ok=True); "
            "payloads = json.loads(sys.stdin.read()); "
            "[data.joinpath(k).write_bytes(base64.b64decode(v)) for k, v in payloads.items()]"
        ),
        stdin_text=stdin_json,
    )


def _storage_list_json_entries(storage: dict[str, Any], relative_dir: str, limit: int = 12) -> list[dict[str, Any]]:
    if storage.get("mode") == "bind":
        target_dir = Path(storage["path"]) / relative_dir
        if not target_dir.exists():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(target_dir.glob("*.json"))[-max(1, limit):]:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                payload = None
            entries.append({"name": path.name, "payload": payload})
        return entries

    output = _run_volume_helper(
        str(storage["name"]),
        """
import json
import sys
from pathlib import Path

root = Path("/data") / sys.argv[1]
limit = max(1, int(sys.argv[2]))
items = []
files = sorted(root.glob("*.json")) if root.exists() else []
for path in files[-limit:]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        payload = None
    items.append({"name": path.name, "payload": payload})
print(json.dumps(items))
""",
        args=[relative_dir, str(limit)],
    ).strip()
    if not output:
        return []
    return json.loads(output)


def _storage_remove_json_files(storage: dict[str, Any], relative_dir: str) -> int:
    if storage.get("mode") == "bind":
        target_dir = Path(storage["path"]) / relative_dir
        removed = 0
        if not target_dir.exists():
            return removed
        for path in target_dir.glob("*.json"):
            path.unlink()
            removed += 1
        return removed

    output = _run_volume_helper(
        str(storage["name"]),
        """
import sys
from pathlib import Path

root = Path("/data") / sys.argv[1]
removed = 0
files = list(root.glob("*.json")) if root.exists() else []
for path in files:
    path.unlink()
    removed += 1
print(removed)
""",
        args=[relative_dir],
    ).strip()
    return int(output or "0")


def _find_docker() -> str:
    """Return the docker binary path, checking common macOS locations."""
    import shutil
    found = shutil.which("docker")
    if found:
        return found
    for candidate in [
        "/usr/local/bin/docker",
        "/opt/homebrew/bin/docker",
        "/Applications/Docker.app/Contents/Resources/bin/docker",
        str(Path.home() / ".docker/bin/docker"),
    ]:
        if Path(candidate).exists():
            return candidate
    raise ValueError("Docker not found. Make sure Docker Desktop is installed and running.")


def _resolve_compose_command() -> list[str]:
    """Return the best available docker compose command."""
    docker_bin = _find_docker()
    compose_check = subprocess.run(
        [docker_bin, "compose", "version"],
        capture_output=True,
        text=True,
        cwd=str(ROOT_DIR),
    )
    if compose_check.returncode == 0:
        return [docker_bin, "compose"]

    import shutil
    legacy = shutil.which("docker-compose")
    if legacy:
        legacy_check = subprocess.run(
            [legacy, "version"],
            capture_output=True,
            text=True,
            cwd=str(ROOT_DIR),
        )
        if legacy_check.returncode == 0:
            return [legacy]

    raise ValueError("Docker Compose is not available. Install/enable Docker Compose and try again.")


def _compact_docker_error(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return "Docker command failed."
    if "unknown shorthand flag: 'd' in -d" in text:
        return "Docker Compose command failed due to CLI mismatch. Try restarting Docker Desktop and run 'docker compose up -d --remove-orphans'."
    if "permission denied while trying to connect" in text:
        return "Docker permission denied. Check Docker Desktop is running and this process can access the Docker socket."
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "Docker command failed."
    for line in lines:
        lowered = line.lower()
        if "error" in lowered or "failed" in lowered or "conflict" in lowered or "denied" in lowered:
            return line[:300]
    for line in lines:
        if re.match(r"^Container\s+.+\s+(Creating|Created|Recreate|Recreated|Starting|Started|Running)\b", line):
            continue
        return line[:300]
    return lines[0][:300]


def _detect_compose_project_name(docker_bin: str) -> str:
    # Prefer labels from running compose-managed containers.
    for container_name in ("SyncBank-wizard", "syncbank-wizard", "bank-1", "bank-2"):
        try:
            result = subprocess.run(
                [
                    docker_bin,
                    "inspect",
                    "--format",
                    '{{ index .Config.Labels "com.docker.compose.project" }}',
                    container_name,
                ],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
            )
        except Exception:
            continue
        if result.returncode != 0:
            continue
        project = str(result.stdout or "").strip()
        if project:
            return project

    # Fallback to local .env override if present.
    env_file = ROOT_DIR / ".env"
    if env_file.exists():
        try:
            env = parse_env_file(env_file)
            project = str(env.get("COMPOSE_PROJECT_NAME", "")).strip()
            if project:
                return project
        except Exception:
            pass

    return ""


def _detect_host_workspace_root(docker_bin: str) -> str:
    candidates: list[str] = []
    env_name = str(os.environ.get("WIZARD_CONTAINER_NAME", "")).strip()
    if env_name:
        candidates.append(env_name)
    candidates.extend(["SyncBank-wizard", "syncbank-wizard"])
    hostname = str(os.environ.get("HOSTNAME", "")).strip()
    if hostname:
        candidates.append(hostname)

    seen: set[str] = set()
    for container_name in candidates:
        if not container_name or container_name in seen:
            continue
        seen.add(container_name)
        try:
            result = subprocess.run(
                [
                    docker_bin,
                    "inspect",
                    "--format",
                    '{{range .Mounts}}{{if eq .Destination "/workspace"}}{{.Source}}{{end}}{{end}}',
                    container_name,
                ],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
            )
        except Exception:
            continue
        if result.returncode != 0:
            continue
        host_root = str(result.stdout or "").strip()
        if host_root:
            return host_root
    return ""


def _wizard_container_candidates() -> list[str]:
    candidates: list[str] = []
    env_name = str(os.environ.get("WIZARD_CONTAINER_NAME", "")).strip()
    if env_name:
        candidates.append(env_name)
    candidates.extend(["SyncBank-wizard", "syncbank-wizard"])
    hostname = str(os.environ.get("HOSTNAME", "")).strip()
    if hostname:
        candidates.append(hostname)
    seen: set[str] = set()
    ordered: list[str] = []
    for name in candidates:
        if not name or name in seen:
            continue
        seen.add(name)
        ordered.append(name)
    return ordered


def _detect_wizard_image(docker_bin: str) -> str:
    for container_name in _wizard_container_candidates():
        try:
            result = subprocess.run(
                [
                    docker_bin,
                    "inspect",
                    "--format",
                    "{{.Config.Image}}",
                    container_name,
                ],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
            )
        except Exception:
            continue
        if result.returncode != 0:
            continue
        image = str(result.stdout or "").strip()
        if image:
            return image
    return "syncbank-wizard:local"


def _is_transient_docker_restart_error(raw: str) -> bool:
    lowered = str(raw or "").lower()
    markers = (
        "error while stopping",
        "is already in progress",
        "container is restarting",
        "cannot stop container",
        "context canceled",
        "has already been started",
    )
    return any(marker in lowered for marker in markers)


def _docker_restart_via_helper_compose(
    docker_bin: str,
    project_name: str,
    target_services: list[str],
) -> dict[str, Any]:
    host_root = _detect_host_workspace_root(docker_bin)
    if not host_root:
        raise ValueError("Cannot resolve host workspace path for compose fallback.")

    cmd = [
        docker_bin,
        "run",
        "--rm",
        "-v",
        "/var/run/docker.sock:/var/run/docker.sock",
        "-v",
        f"{host_root}:{host_root}",
        "-w",
        host_root,
        "docker:27-cli",
        "compose",
    ]
    if project_name:
        cmd.extend(["--project-name", project_name])
    cmd.extend(["up", "-d", "--remove-orphans", *target_services])

    last_raw = ""
    for attempt in range(3):
        result = subprocess.run(
            cmd,
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return {
                "ok": True,
                "output": result.stdout.strip(),
                "services": target_services,
                "compose_project": project_name,
                "fallback": "docker-run-compose",
                "host_root": host_root,
            }
        last_raw = (result.stderr or "") + "\n" + (result.stdout or "")
        if attempt < 2 and _is_transient_docker_restart_error(last_raw):
            time.sleep(1 + attempt)
            continue
        raise ValueError(_compact_docker_error(last_raw))

    raise ValueError(_compact_docker_error(last_raw))


def docker_restart() -> dict[str, Any]:
    if not COMPOSE_FILE.exists():
        raise ValueError("docker-compose.yml not found. Generate the config first.")
    docker_bin = _find_docker()
    compose_cmd = _resolve_compose_command()
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    # Restart sync workers only. Actual has a dedicated start/reset path and may
    # currently run as a standalone container outside compose.
    target_services = re.findall(r"^  (bank-\d+):", compose_text, re.MULTILINE)
    if not target_services:
        all_services = re.findall(r"^  ([A-Za-z0-9._-]+):\s*$", compose_text, re.MULTILINE)
        target_services = [svc for svc in all_services if svc != "syncbank-wizard"]

    cmd = [*compose_cmd, "up", "-d", "--remove-orphans", *target_services]
    env = os.environ.copy()
    project_name = _detect_compose_project_name(docker_bin)
    if project_name:
        env["COMPOSE_PROJECT_NAME"] = project_name
    last_raw = ""
    for attempt in range(3):
        result = subprocess.run(
            cmd,
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            env=env,
        )
        if result.returncode == 0:
            return {
                "ok": True,
                "output": result.stdout.strip(),
                "services": target_services,
                "compose_project": project_name,
            }

        raw_error = (result.stderr or "") + "\n" + (result.stdout or "")
        last_raw = raw_error
        lowered = raw_error.lower()
        if "mounts denied" in lowered or "is not shared from the host" in lowered:
            return _docker_restart_via_helper_compose(docker_bin, project_name, target_services)
        if attempt < 2 and _is_transient_docker_restart_error(raw_error):
            time.sleep(1 + attempt)
            continue
        raise ValueError(_compact_docker_error(raw_error))

    raise ValueError(_compact_docker_error(last_raw))


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if not text:
        return False
    return text not in {"0", "false", "no", "off"}


def _actual_port_from_url(raw_url: str, default_port: int = 5006) -> int:
    raw = str(raw_url or "").strip()
    if not raw:
        return default_port
    if raw.isdigit():
        port = int(raw)
        return port if 1 <= port <= 65535 else default_port
    candidate = raw if "://" in raw else f"http://{raw}"
    try:
        parsed = urlparse(candidate)
        port = parsed.port
    except Exception:
        port = None
    if port is None:
        match = re.search(r":(\d+)", raw)
        if match:
            try:
                port = int(match.group(1))
            except Exception:
                port = None
    if not isinstance(port, int) or not (1 <= port <= 65535):
        return default_port
    return port


def _build_local_actual_url(port: int) -> str:
    safe_port = port if 1 <= int(port) <= 65535 else 5006
    return f"http://localhost:{safe_port}"


def _actual_probe_candidates(port: int) -> list[str]:
    candidates = [
        _build_local_actual_url(port),
        f"http://host.docker.internal:{port}",
        "http://actual-budget:5006",
    ]
    out: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        key = item.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _actual_existing_host_port(docker_bin: str) -> int | None:
    try:
        inspect_result = subprocess.run(
            [docker_bin, "inspect", "syncbank-actual-budget"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
        )
    except Exception:
        return None
    if inspect_result.returncode != 0:
        return None
    try:
        payload = json.loads(inspect_result.stdout or "[]")
        if not isinstance(payload, list) or not payload:
            return None
        bindings = (((payload[0] or {}).get("HostConfig") or {}).get("PortBindings") or {})
        entry = bindings.get("5006/tcp") or []
        if not isinstance(entry, list) or not entry:
            return None
        host_port = str((entry[0] or {}).get("HostPort", "")).strip()
        if host_port.isdigit():
            port_num = int(host_port)
            if 1 <= port_num <= 65535:
                return port_num
    except Exception:
        return None
    return None


def actual_start_service(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    desired_port = _actual_port_from_url(str(payload.get("actual_url", "")), default_port=5006)
    force_recreate = _as_bool(payload.get("force_recreate", False))
    refresh_image = _as_bool(payload.get("refresh_image", True))

    docker_bin = _find_docker()
    actual_url = _build_local_actual_url(desired_port)
    actual_image = ACTUAL_IMAGE
    actual_bind_mount = ACTUAL_DATA_ROOT.resolve()

    image_inspect = subprocess.run(
        [docker_bin, "image", "inspect", actual_image],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    image_present = image_inspect.returncode == 0
    first_install = not image_present

    def _prepare_actual_bind_mount() -> None:
        _migrate_legacy_actual_data_layout()
        _migrate_legacy_actual_named_volumes(ACTUAL_VOLUME_NAME)
        _ensure_compose_volume(ACTUAL_VOLUME_NAME)
        actual_bind_mount.mkdir(parents=True, exist_ok=True)

    def _start_or_run_actual_container() -> dict[str, Any]:
        def _run_actual(include_pull: bool = True) -> subprocess.CompletedProcess:
            cmd = [docker_bin, "run"]
            if include_pull:
                cmd.append("--pull=always")
            cmd.extend([
                "-d",
                "--name",
                "syncbank-actual-budget",
                "--restart",
                "unless-stopped",
                "--network",
                "sync-bank",
                "--network-alias",
                "actual-budget",
                "--label",
                "com.docker.compose.project=sync-bank",
                "--label",
                "com.docker.compose.service=actual-budget",
                "-p",
                f"{desired_port}:5006",
                "-v", f"{ACTUAL_VOLUME_NAME}:/data",
            ])
            cmd.append(actual_image)
            return subprocess.run(cmd, cwd=str(ROOT_DIR), capture_output=True, text=True)

        def _is_mounts_denied(raw: str) -> bool:
            lowered = str(raw or "").lower()
            return "mounts denied" in lowered or "is not shared from the host" in lowered

        def _is_name_conflict(raw: str) -> bool:
            lowered = str(raw or "").lower()
            return "container name" in lowered and "syncbank-actual-budget" in lowered and "already in use" in lowered

        def _remove_existing_actual_container() -> None:
            rm_result = subprocess.run(
                [docker_bin, "rm", "-f", "syncbank-actual-budget"],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
            )
            if rm_result.returncode != 0:
                lowered = str(rm_result.stderr or rm_result.stdout or "").lower()
                if "no such container" not in lowered:
                    raise ValueError(_compact_docker_error(rm_result.stderr or rm_result.stdout))

        def _run_actual_with_recovery(include_pull: bool = True) -> subprocess.CompletedProcess:
            run_result = _run_actual(include_pull=include_pull)
            raw_error = (run_result.stderr or run_result.stdout or "").strip()
            if run_result.returncode != 0 and include_pull and "unknown flag: --pull" in raw_error.lower():
                run_result = _run_actual(include_pull=False)
                raw_error = (run_result.stderr or run_result.stdout or "").strip()
            if run_result.returncode != 0 and _is_name_conflict(raw_error):
                _remove_existing_actual_container()
                run_result = _run_actual(include_pull=False)
            return run_result

        def _run_fresh_container() -> tuple[subprocess.CompletedProcess, str]:
            run_result = _run_actual_with_recovery(include_pull=True)
            return run_result, "named-volume"

        inspect_result = subprocess.run(
            [docker_bin, "inspect", "syncbank-actual-budget"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
        )
        if inspect_result.returncode == 0:
            current_host_port = _actual_existing_host_port(docker_bin)
            should_recreate = force_recreate or refresh_image or (
                current_host_port is not None and current_host_port != desired_port
            )
            if should_recreate:
                rm_result = subprocess.run(
                    [docker_bin, "rm", "-f", "syncbank-actual-budget"],
                    cwd=str(ROOT_DIR),
                    capture_output=True,
                    text=True,
                )
                if rm_result.returncode != 0:
                    raise ValueError(_compact_docker_error(rm_result.stderr or rm_result.stdout))
                run_result, storage_mode = _run_fresh_container()
                if run_result.returncode != 0:
                    raise ValueError(_compact_docker_error(run_result.stderr or run_result.stdout))
                return {
                    "ok": True,
                    "output": run_result.stdout.strip(),
                    "mode": "docker-recreate",
                    "first_install": first_install,
                    "storage_mode": storage_mode,
                    "recreated": True,
                }

            start_result = subprocess.run(
                [docker_bin, "start", "syncbank-actual-budget"],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
            )
            if start_result.returncode != 0:
                combined = (start_result.stderr or start_result.stdout or "").strip()
                lowered = combined.lower()
                if _is_mounts_denied(combined):
                    rm_result = subprocess.run(
                        [docker_bin, "rm", "-f", "syncbank-actual-budget"],
                        cwd=str(ROOT_DIR),
                        capture_output=True,
                        text=True,
                    )
                    if rm_result.returncode != 0:
                        raise ValueError(_compact_docker_error(rm_result.stderr or rm_result.stdout))
                    run_result, storage_mode = _run_fresh_container()
                    if run_result.returncode != 0:
                        raise ValueError(_compact_docker_error(run_result.stderr or run_result.stdout))
                    return {
                        "ok": True,
                        "output": run_result.stdout.strip(),
                        "mode": "docker-run",
                        "first_install": first_install,
                        "storage_mode": storage_mode,
                        "recreated": True,
                    }
                if "already running" not in lowered:
                    raise ValueError(_compact_docker_error(combined))
            return {
                "ok": True,
                "output": (start_result.stdout or "").strip(),
                "mode": "docker-start",
                "first_install": first_install,
                "storage_mode": "named-volume",
                "recreated": False,
            }

        run_result, storage_mode = _run_fresh_container()
        if run_result.returncode != 0:
            raise ValueError(_compact_docker_error(run_result.stderr or run_result.stdout))
        return {
            "ok": True,
            "output": run_result.stdout.strip(),
            "mode": "docker-run",
            "first_install": first_install,
            "storage_mode": storage_mode,
            "recreated": False,
        }

    compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else ""
    has_actual_service = bool(re.search(r"^  actual-budget:\s*$", compose_text, re.MULTILINE))
    if has_actual_service and desired_port == 5006:
        try:
            compose_cmd = _resolve_compose_command()
            if refresh_image:
                subprocess.run(
                    [*compose_cmd, "pull", "actual-budget"],
                    cwd=str(ROOT_DIR),
                    capture_output=True,
                    text=True,
                )
            up_args = [*compose_cmd, "up", "-d"]
            if force_recreate or refresh_image:
                up_args.append("--force-recreate")
            up_args.append("actual-budget")
            result = subprocess.run(
                up_args,
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                ready = actual_wait_ready(60 if first_install else 25, port=desired_port)
                return {
                    "ok": True,
                    "output": result.stdout.strip(),
                    "mode": "compose-up",
                    "ready": ready,
                    "url": actual_url,
                    "first_install": first_install,
                    "storage_mode": "named-volume",
                    "recreated": False,
                }
        except Exception:
            pass

    started = _start_or_run_actual_container()
    ready = actual_wait_ready(60 if bool(started.get("first_install")) else 25, port=desired_port)
    started["ready"] = ready
    started["url"] = actual_url
    started["port"] = desired_port
    return started


def actual_reset_service(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    delete_data = _as_bool(payload.get("delete_data", True))
    target_port = _actual_port_from_url(str(payload.get("actual_url", "")), default_port=5006)
    docker_bin = _find_docker()
    notes: list[str] = []
    rm_result = subprocess.run(
        [docker_bin, "rm", "-f", "syncbank-actual-budget"],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
    )
    if rm_result.returncode == 0:
        notes.append("Actual container removed.")
    else:
        lowered = str(rm_result.stderr or rm_result.stdout or "").lower()
        if "no such container" in lowered:
            notes.append("No existing Actual container found.")
        else:
            raise ValueError(_compact_docker_error(rm_result.stderr or rm_result.stdout))

    if delete_data:
        for data_dir in (ACTUAL_DATA_ROOT, LEGACY_ACTUAL_DATA_ROOT):
            if data_dir.exists():
                shutil.rmtree(data_dir, ignore_errors=True)
                notes.append(f"Actual data folder removed: {_display_path(data_dir)}.")
        for actual_volume_name in (ACTUAL_VOLUME_NAME, *ACTUAL_LEGACY_VOLUME_NAMES):
            vol_result = subprocess.run(
                [docker_bin, "volume", "rm", actual_volume_name],
                cwd=str(ROOT_DIR),
                capture_output=True,
                text=True,
            )
            if vol_result.returncode == 0:
                notes.append(f"Actual Docker volume removed: {actual_volume_name}.")

    return {
        "ok": True,
        "message": " ".join(notes).strip() or "Actual reset complete.",
        "url": _build_local_actual_url(target_port),
    }


def reset_app_data() -> dict[str, Any]:
    script_path = ROOT_DIR / "scripts" / "reset.sh"
    if not script_path.exists():
        script_path = ROOT_DIR / "reset.sh"
    if not script_path.exists():
        raise ValueError("Reset script not found.")
    # Clear server-side drafts immediately so stale UI payloads cannot be reused.
    for draft_file in (UI_DRAFT_FILE, DRAFT_FILE):
        try:
            if draft_file.exists():
                draft_file.unlink()
        except Exception:
            pass

    env = os.environ.copy()
    env["SYNCBANK_KEEP_WIZARD_RUNNING"] = "1"
    result = subprocess.run(
        ["bash", str(script_path)],
        cwd=str(ROOT_DIR),
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        raise ValueError(_compact_docker_error((result.stderr or "") + "\n" + (result.stdout or "")))

    return {
        "ok": True,
        "message": (
            "Reset complete. Local app data was cleared and only the wizard container remains running."
        ),
    }


def actual_is_ready(port: int = 5006) -> bool:
    """True when Actual HTTP server responds on at least one known endpoint."""
    for url in _actual_probe_candidates(port):
        try:
            requests.get(url, timeout=2, allow_redirects=False)
            return True
        except Exception:
            continue
    return False


def _actual_container_is_running() -> bool:
    docker_bin = _find_docker()
    try:
        result = subprocess.run(
            [docker_bin, "inspect", "-f", "{{.State.Status}}", "syncbank-actual-budget"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
        )
    except Exception:
        return False
    return result.returncode == 0 and (result.stdout or "").strip().lower() == "running"


def actual_wait_ready(wait_seconds: int = 0, port: int = 5006) -> bool:
    """Wait up to wait_seconds for Actual to become HTTP-reachable."""
    wait = max(0, min(int(wait_seconds), 120))
    started_at = time.time()
    deadline = time.time() + wait
    running_streak = 0
    while True:
        if actual_is_ready(port=port):
            return True
        if _actual_container_is_running():
            running_streak += 1
            if running_streak >= 3 and (time.time() - started_at) >= 5:
                return True
        else:
            running_streak = 0
        if time.time() >= deadline:
            return False
        time.sleep(1.0)


def actual_ready_status(payload: dict[str, Any]) -> dict[str, Any]:
    wait_seconds = int(payload.get("wait_seconds", 0) or 0)
    port = _actual_port_from_url(str(payload.get("actual_url", "")), default_port=5006)
    return {
        "ok": True,
        "ready": actual_wait_ready(wait_seconds, port=port),
        "url": _build_local_actual_url(port),
        "port": port,
    }


def _normalize_actual_url(raw_url: str) -> str:
    return _build_local_actual_url(_actual_port_from_url(raw_url, default_port=5006))


def _actual_client_urls(raw_url: str) -> list[str]:
    """Return candidate URLs that the wizard container can use to reach Actual."""
    normalized = _normalize_actual_url(raw_url)
    candidate = str(raw_url or "").strip()
    parsed = None
    if candidate:
        if "://" not in candidate:
            candidate = f"http://{candidate}"
        try:
            parsed = urlparse(candidate)
        except Exception:
            parsed = None

    scheme = "http"
    host = "localhost"
    port = _actual_port_from_url(raw_url, default_port=5006)
    if parsed:
        if parsed.scheme in {"http", "https"}:
            scheme = parsed.scheme
        if parsed.hostname:
            host = parsed.hostname
        if isinstance(parsed.port, int) and 1 <= parsed.port <= 65535:
            port = parsed.port

    primary = f"{scheme}://{host}:{port}"
    urls = [primary, normalized]
    local_hosts = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
    if host.lower() in local_hosts:
        urls.append(f"{scheme}://host.docker.internal:{port}")
        # Extra fallback when the Actual container is reachable by name on 5006.
        urls.append("http://actual-budget:5006")

    deduped: list[str] = []
    seen: set[str] = set()
    for item in urls:
        key = item.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def actual_discover_files(payload: dict[str, Any]) -> dict[str, Any]:
    input_url = str(payload.get("actual_url", ""))
    display_url = _normalize_actual_url(input_url)
    urls = _actual_client_urls(input_url)
    password = str(payload.get("actual_password", "")).strip()
    current_sync_id = str(payload.get("actual_sync_id", "")).strip()
    auto_create_if_empty = _as_bool(payload.get("auto_create_if_empty", False))
    budget_name = str(payload.get("budget_name", "SyncBank")).strip() or "SyncBank"

    if not urls:
        raise ValueError("Actual URL is required.")
    if not password:
        raise ValueError("Actual password is required.")

    try:
        from actual import Actual
    except Exception as exc:
        raise ValueError(f"Actual library is not available in wizard environment: {exc}")

    def _extract_files(items: Any) -> list[dict[str, str]]:
        extracted: list[dict[str, str]] = []
        raw_items = items
        if isinstance(raw_items, dict):
            raw_items = raw_items.get("data", [])
        if not isinstance(raw_items, list):
            raw_items = []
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
            # Actual Sync ID shown in UI maps to group_id; fallback to file_id for compatibility.
            sync_id = group_id or file_id
            if not sync_id:
                continue
            try:
                if int(deleted or 0):
                    continue
            except Exception:
                pass
            extracted.append({"sync_id": sync_id, "name": name or sync_id})
        return extracted

    files: list[dict[str, str]] = []
    created_budget = False
    last_error: Exception | None = None
    used_url = display_url
    for url in urls:
        try:
            with Actual(
                base_url=url,
                password=password,
                bootstrap=auto_create_if_empty,
                data_dir=str(DATA_DIR / "actual-cache"),
            ) as actual:
                listed = actual.list_user_files()
                files = _extract_files(getattr(listed, "data", listed))
                if auto_create_if_empty and not files:
                    create_budget = getattr(actual, "create_budget", None)
                    upload_budget = getattr(actual, "upload_budget", None)
                    if not callable(create_budget) or not callable(upload_budget):
                        raise ValueError("Automatic first budget creation is not supported by the installed Actual library.")
                    create_budget(budget_name)
                    upload_budget()
                    created_budget = True
                    listed = actual.list_user_files()
                    files = _extract_files(getattr(listed, "data", listed))
                used_url = url
                last_error = None
                break
        except (requests.exceptions.ConnectionError, ConnectionError) as exc:
            last_error = exc
            continue
        except Exception as exc:
            err = str(exc).lower()
            if "password" in err or "auth" in err or "401" in err:
                raise ValueError("Wrong Actual password.")
            if "bootstrap" in err:
                raise ValueError("Actual is not initialized yet. Set password in Actual, then retry.")
            last_error = exc
            continue

    if last_error is not None:
        raise ValueError(f"Can't reach Actual at {display_url}. Make sure it is running.")

    selected_sync_id = ""
    auto_selected = False
    if current_sync_id and any(f.get("sync_id") == current_sync_id for f in files):
        selected_sync_id = current_sync_id
    elif len(files) == 1:
        selected_sync_id = files[0]["sync_id"]
        auto_selected = True

    if not files:
        message = (
            "No budget files found yet. Open Actual once and create a budget, then retry."
            if not auto_create_if_empty
            else "No budget files available after setup. Open Actual and create one manually, then retry."
        )
    elif created_budget:
        message = "First budget created automatically. Sync ID selected."
    elif auto_selected:
        message = "Detected one Actual file. Sync ID selected automatically."
    else:
        message = "Multiple Actual files found. Select the correct one."

    return {
        "ok": True,
        "actual_url": display_url,
        "used_actual_url": used_url,
        "files": files,
        "selected_sync_id": selected_sync_id,
        "auto_selected": auto_selected,
        "created_budget": created_budget,
        "message": message,
    }


def _collect_actual_account_names_for_provisioning() -> list[str]:
    names: list[str] = []
    seen: set[str] = set()

    draft = load_json(DRAFT_FILE) if DRAFT_FILE.exists() else {}
    banks = draft.get("banks", []) if isinstance(draft, dict) else []
    if not banks:
        saved = load_saved_setup(ROOT_DIR) or {}
        banks = saved.get("banks", []) if isinstance(saved, dict) else []

    for bank in banks:
        raw = (
            str(bank.get("custom_label", "")).strip()
            or str(bank.get("resolved_actual_account", "")).strip()
            or str(bank.get("actual_account", "")).strip()
            or str(bank.get("bank_name", "")).strip()
        )
        if not raw:
            continue
        key = raw.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(raw)
    return names


def _collect_actual_account_rename_pairs() -> list[tuple[str, str]]:
    """Return `(old_name, new_name)` pairs when a custom label replaces a legacy account name."""
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    draft = load_json(DRAFT_FILE) if DRAFT_FILE.exists() else {}
    banks = draft.get("banks", []) if isinstance(draft, dict) else []
    if not banks:
        saved = load_saved_setup(ROOT_DIR) or {}
        banks = saved.get("banks", []) if isinstance(saved, dict) else []

    for bank in banks:
        legacy_name = str(bank.get("actual_account", "")).strip()
        custom_label = str(bank.get("custom_label", "")).strip()
        if not legacy_name or not custom_label:
            continue
        if legacy_name == custom_label:
            continue
        key = (legacy_name.lower(), custom_label.lower())
        if key in seen:
            continue
        seen.add(key)
        pairs.append((legacy_name, custom_label))
    return pairs


def actual_check_connection(payload: dict[str, Any]) -> dict[str, Any]:
    input_url = str(payload.get("actual_url", ""))
    display_url = _normalize_actual_url(input_url)
    urls = _actual_client_urls(input_url)
    password = str(payload.get("actual_password", "")).strip()
    sync_id = str(payload.get("actual_sync_id", "")).strip()
    if not urls:
        raise ValueError("Actual URL is required.")
    if not password:
        raise ValueError("Actual password is required.")
    if not sync_id:
        raise ValueError("Actual Sync ID is required.")

    try:
        from actual import Actual
        from actual.queries import get_account, get_or_create_account
    except Exception as exc:
        raise ValueError(f"Actual library is not available in wizard environment: {exc}")

    ensured_accounts = 0
    renamed_accounts = 0
    failed_accounts: list[str] = []
    last_error: Exception | None = None
    used_url = display_url
    for url in urls:
        try:
            with Actual(base_url=url, password=password, file=sync_id, data_dir=str(DATA_DIR / "actual-cache")) as actual:
                # If a bank was previously linked with a legacy account name and now has
                # a custom label, rename the existing Actual account when safe.
                for old_name, new_name in _collect_actual_account_rename_pairs():
                    try:
                        old_acc = get_account(actual.session, old_name)
                        if not old_acc:
                            continue
                        if get_account(actual.session, new_name):
                            continue
                        old_acc.name = new_name
                        renamed_accounts += 1
                    except Exception:
                        # Non-blocking: provisioning below still ensures destination accounts exist.
                        pass
                for account_name in _collect_actual_account_names_for_provisioning():
                    try:
                        get_or_create_account(actual.session, account_name)
                        ensured_accounts += 1
                    except Exception:
                        failed_accounts.append(account_name)
                actual.commit()
            used_url = url
            last_error = None
            break
        except (requests.exceptions.ConnectionError, ConnectionError) as exc:
            last_error = exc
            continue
        except Exception as exc:
            err = str(exc).lower()
            if "429" in err or "too-many-requests" in err or "too_many" in err:
                raise ValueError("Too many login attempts — Actual rate-limited. Wait 30 seconds and try again.")
            if "password" in err or "auth" in err or "401" in err or "authorization" in type(exc).__name__.lower():
                raise ValueError("Wrong Actual password.")
            if "file" in err or "sync" in err or "not found" in err:
                raise ValueError("Sync ID not found. Check Actual → Settings → Advanced → Sync ID.")
            last_error = exc
            continue

    if last_error is not None:
        raise ValueError(f"Can't connect to Actual at {display_url}. Check URL and make sure it is running.")

    return {
        "ok": True,
        "actual_url": display_url,
        "used_actual_url": used_url,
        "ensured_accounts": ensured_accounts,
        "renamed_accounts": renamed_accounts,
        "failed_accounts": failed_accounts,
    }


def sync_status() -> dict[str, Any]:
    """Return sync health info: last sync, transactions per bank, running status."""
    banks_info = []

    # Read docker-compose to find bank service names
    compose_text = COMPOSE_FILE.read_text() if COMPOSE_FILE.exists() else ""
    import re as _re
    bank_services = _re.findall(r"^  (bank-\d+):", compose_text, _re.MULTILINE)
    # Fresh reset state: no persisted config/drafts yet. Hide bank cards in
    # Step 5 until setup re-creates runtime configuration.
    if not CONFIG_FILE.exists() and not DRAFT_FILE.exists():
        bank_services = []

    def _extract_timestamp(line: str) -> str | None:
        match = _re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
        return match.group(1) if match else None

    def _extract_last_error(log_lines: list[str]) -> str | None:
        saw_healthy_runtime_after = False
        for line in reversed(log_lines):
            lower_line = line.lower()
            if (
                "starting scheduler" in lower_line
                or "next scheduled sync at" in lower_line
                or "starting sync..." in lower_line
                or " done:" in lower_line
                or "no new transactions" in lower_line
            ):
                saw_healthy_runtime_after = True
                continue
            if "[ERROR]" in line:
                return line.split("[ERROR]", 1)[-1].strip() or None
            if "RuntimeError:" in line:
                if saw_healthy_runtime_after:
                    continue
                return line.split("RuntimeError:", 1)[-1].strip() or line.strip()
            if "ValueError:" in line:
                if saw_healthy_runtime_after:
                    continue
                return line.split("ValueError:", 1)[-1].strip() or line.strip()
            if "Traceback (most recent call last):" in line:
                if saw_healthy_runtime_after:
                    continue
                return "Unhandled exception in container startup"
        return None

    def _parse_recent_runs(log_lines: list[str]) -> list[dict[str, Any]]:
        runs: list[dict[str, Any]] = []
        active_run: dict[str, Any] | None = None

        for line in log_lines:
            timestamp = _extract_timestamp(line)

            if "Starting sync..." in line:
                if active_run and active_run.get("status") == "RUNNING":
                    runs.append(active_run)
                active_run = {
                    "time": timestamp,
                    "status": "RUNNING",
                    "tx": None,
                    "summary": "Sync started",
                }
                continue

            fetch_match = _re.search(r"Fetched (\d+) transactions", line)
            if fetch_match and active_run is not None:
                active_run["tx"] = int(fetch_match.group(1))

            if active_run is None:
                continue

            if "No new transactions" in line:
                active_run["status"] = "SUCCESS"
                active_run["summary"] = "No new transactions"
                active_run["tx"] = 0 if active_run.get("tx") is None else active_run.get("tx")
                if timestamp:
                    active_run["time"] = timestamp
                runs.append(active_run)
                active_run = None
                continue

            done_match = _re.search(r"Done:\s*(.+)$", line)
            if done_match:
                summary = done_match.group(1).strip()
                active_run["status"] = "SUCCESS"
                active_run["summary"] = summary
                if active_run.get("tx") is None:
                    added_match = _re.search(r"(\d+)\s+added", summary)
                    if added_match:
                        active_run["tx"] = int(added_match.group(1))
                if timestamp:
                    active_run["time"] = timestamp
                runs.append(active_run)
                active_run = None
                continue

            if "[ERROR]" in line:
                active_run["status"] = "ERROR"
                active_run["summary"] = line.split("[ERROR]", 1)[-1].strip() or "Sync failed"
                if timestamp:
                    active_run["time"] = timestamp
                runs.append(active_run)
                active_run = None

        if active_run is not None:
            runs.append(active_run)

        if runs:
            return runs[-12:]
        return []

    def _recent_fetch_cache_runs(
        service_name: str,
        sync_timezone: str,
        limit: int = 12,
        cleared_after_utc: dt.datetime | None = None,
    ) -> list[dict[str, Any]]:
        try:
            storage = _get_bank_runtime_storage(service_name, compose_text)
            entries = _storage_list_json_entries(storage, "fetch_cache", limit=limit)
            if not entries:
                return []

            try:
                target_tz = ZoneInfo(normalize_timezone_value(sync_timezone))
            except Exception:
                target_tz = dt.timezone.utc

            runs: list[dict[str, Any]] = []
            for entry in entries[-max(1, limit):]:
                display_time: str | None = None
                fetched_utc: dt.datetime | None = None
                file_name = str(entry.get("name", "")).strip()
                ts_match = _re.match(r"^(\d{8})_(\d{6})", file_name)
                if ts_match:
                    fetched_local = dt.datetime.strptime(
                        ts_match.group(1) + ts_match.group(2),
                        "%Y%m%d%H%M%S",
                    ).replace(tzinfo=target_tz)
                    fetched_utc = fetched_local.astimezone(dt.timezone.utc)
                    display_time = fetched_local.strftime("%Y-%m-%d %H:%M:%S")
                if cleared_after_utc is not None:
                    if fetched_utc is None:
                        continue
                    if fetched_utc < cleared_after_utc:
                        continue

                tx_count: int | None = None
                try:
                    payload = entry.get("payload")
                    if isinstance(payload.get("count"), int):
                        tx_count = int(payload.get("count"))
                    elif isinstance(payload.get("transactions"), list):
                        tx_count = len(payload.get("transactions"))
                except Exception:
                    tx_count = None

                runs.append({
                    "time": display_time,
                    "status": "SUCCESS",
                    "tx": tx_count,
                    "summary": "Recovered from fetch cache",
                    "file": file_name,
                })
            return runs
        except Exception:
            return []

    def _merge_recent_runs(
        log_runs: list[dict[str, Any]],
        cache_runs: list[dict[str, Any]],
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        merged: dict[tuple[str, str], dict[str, Any]] = {}

        for run in cache_runs:
            key = (
                str(run.get("time") or ""),
                str(run.get("status") or ""),
            )
            merged[key] = dict(run)

        for run in log_runs:
            key = (
                str(run.get("time") or ""),
                str(run.get("status") or ""),
            )
            merged[key] = dict(run)

        def _sort_key(run: dict[str, Any]) -> tuple[float, str]:
            time_text = str(run.get("time") or "").strip()
            if time_text:
                try:
                    parsed = dt.datetime.fromisoformat(time_text.replace("Z", "+00:00"))
                    return (parsed.timestamp(), time_text)
                except Exception:
                    pass
            return (0.0, time_text)

        combined = sorted(merged.values(), key=_sort_key)
        return combined[-max(1, limit):]

    def _status_badge(
        status: str,
        error_message: str | None,
        latest_run: dict[str, Any] | None,
        runtime_ready: bool,
    ) -> tuple[str, str, str]:
        state = str(status or "unknown").strip().lower()
        latest_status = str((latest_run or {}).get("status", "")).upper()
        if state == "running":
            if not runtime_ready:
                return ("needs_reconnect", "Needs reconnect", "warning")
            if latest_status == "ERROR" or (error_message and latest_status != "SUCCESS"):
                return ("degraded", "Degraded", "warning")
            return ("connected", "Connected", "success")
        if state == "restarting":
            return ("restarting", "Restarting", "warning")
        if state in {"exited", "dead", "stopped", "created", "removing"}:
            return ("stopped", "Stopped", "error")
        return ("unknown", "Unknown", "neutral")

    def _compute_next_sync_for_status(
        sync_daily_time: str | None,
        sync_interval_hours: int | None,
        sync_timezone: str,
    ) -> str | None:
        if not sync_interval_hours:
            return None
        try:
            tz = ZoneInfo(normalize_timezone_value(sync_timezone))
        except Exception:
            tz = dt.timezone.utc
        now = dt.datetime.now(tz)
        if sync_daily_time:
            try:
                hh, mm = sync_daily_time.split(":", 1)
                anchor = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
                if anchor > now:
                    anchor -= dt.timedelta(hours=sync_interval_hours)
                next_run = anchor + dt.timedelta(hours=sync_interval_hours)
                while next_run <= now:
                    next_run += dt.timedelta(hours=sync_interval_hours)
                return next_run.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                pass
        return (now + dt.timedelta(hours=sync_interval_hours)).strftime("%Y-%m-%d %H:%M:%S")

    docker_bin = _find_docker()
    for svc in bank_services:
        container_name = _service_container_name(svc, compose_text)
        info: dict[str, Any] = {
            "name": svc,
            "service_name": svc,
            "container_name": container_name,
            "status": "unknown",
            "last_sync": None,
            "transactions": None,
            "error": None,
        }
        # Parse only this service block to avoid cross-service regex matches.
        block_match = _re.search(
            rf"^  {_re.escape(svc)}:\n(.*?)(?=^  bank-\d+:|^  actual-budget:|\Z)",
            compose_text,
            _re.MULTILINE | _re.DOTALL,
        )
        block = block_match.group(1) if block_match else ""
        label_match = _re.search(r'^\s+BANK_LABEL:\s*"([^"]*)"', block, _re.MULTILINE)
        bank_match = _re.search(r'^\s+EB_BANK_NAME:\s*"([^"]*)"', block, _re.MULTILINE)
        country_match = _re.search(r'^\s+EB_BANK_COUNTRY:\s*"([^"]*)"', block, _re.MULTILINE)
        account_match = _re.search(r'^\s+ACTUAL_ACCOUNT:\s*"([^"]*)"', block, _re.MULTILINE)
        app_id_match = _re.search(r'^\s+EB_APPLICATION_ID:\s*"([^"]*)"', block, _re.MULTILINE)
        sync_daily_time_match = _re.search(r'^\s+SYNC_DAILY_TIME:\s*"([^"]*)"', block, _re.MULTILINE)
        sync_interval_match = _re.search(r'^\s+SYNC_INTERVAL_HOURS:\s*"([^"]*)"', block, _re.MULTILINE)
        sync_tz_match = _re.search(r'^\s+TZ:\s*"([^"]*)"', block, _re.MULTILINE)
        bank_label = label_match.group(1).strip() if label_match else ""
        bank_name = bank_match.group(1).strip() if bank_match else svc
        bank_country = country_match.group(1).strip().upper() if country_match else ""
        actual_account = account_match.group(1).strip() if account_match else ""
        compose_eb_application_id = app_id_match.group(1).strip() if app_id_match else ""
        sync_daily_time_raw = sync_daily_time_match.group(1).strip() if sync_daily_time_match else ""
        sync_interval_raw = sync_interval_match.group(1).strip() if sync_interval_match else ""
        sync_timezone = normalize_timezone_value(sync_tz_match.group(1).strip() if sync_tz_match else "")
        daily_time_match = _re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", sync_daily_time_raw)
        if daily_time_match:
            daily_hour = int(daily_time_match.group(1))
            daily_minute = int(daily_time_match.group(2))
            if 0 <= daily_hour <= 23 and 0 <= daily_minute <= 59:
                sync_daily_time = f"{daily_hour:02d}:{daily_minute:02d}"
            else:
                sync_daily_time = None
        else:
            sync_daily_time = None
        try:
            sync_interval_hours = int(sync_interval_raw) if sync_interval_raw else None
        except ValueError:
            sync_interval_hours = None
        # Display name priority: custom label first, otherwise bank connector name.
        info["bank_name"] = bank_name
        info["bank_country"] = bank_country
        info["sync_daily_time"] = sync_daily_time
        info["sync_interval_hours"] = sync_interval_hours
        info["sync_timezone"] = sync_timezone
        info["compose_has_eb_application_id"] = bool(compose_eb_application_id)
        info["label"] = bank_label or bank_name
        # Display should stay bank-centric when no explicit label is set.

        # Read state.json for last_sync_date and local status metadata.
        storage = _get_bank_runtime_storage(svc, compose_text)
        state_data = _storage_read_json(storage, "state.json")
        runtime_ready = bool(
            str(state_data.get("eb_session_id", "")).strip()
            and str(state_data.get("eb_account_uid", "")).strip()
        )
        info["runtime_ready"] = runtime_ready
        info["last_sync_date"] = state_data.get("last_sync_date", None)
        info["imported_refs_count"] = len(state_data.get("imported_refs", [])) if isinstance(state_data.get("imported_refs"), list) else 0

        cleared_after_utc: dt.datetime | None = None
        cleared_raw = str(state_data.get("sync_log_cleared_at", "")).strip()
        if cleared_raw:
            try:
                parsed = dt.datetime.fromisoformat(cleared_raw.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone.utc)
                cleared_after_utc = parsed.astimezone(dt.timezone.utc)
            except Exception:
                cleared_after_utc = None

        # Check container state (does not require docker compose inside wizard).
        try:
            result = subprocess.run(
                [docker_bin, "inspect", "-f", "{{.State.Status}}", container_name],
                capture_output=True, text=True, timeout=5, cwd=str(ROOT_DIR)
            )
            if result.returncode == 0:
                state = (result.stdout or "").strip().lower()
                info["status"] = state or "unknown"
            else:
                err = str(result.stderr or "").lower()
                if "no such object" in err or "no such container" in err:
                    info["status"] = "stopped"
        except Exception:
            pass

        # Get last log lines directly from container.
        log_lines: list[str] = []
        try:
            result = subprocess.run(
                [docker_bin, "logs", "--tail", "250", container_name],
                capture_output=True, text=True, timeout=10, cwd=str(ROOT_DIR)
            )
            if result.returncode == 0:
                log_lines = (result.stdout or result.stderr or "").strip().splitlines()
                if cleared_after_utc is not None:
                    try:
                        log_tz = ZoneInfo(normalize_timezone_value(sync_timezone))
                    except Exception:
                        log_tz = dt.timezone.utc
                    filtered_lines: list[str] = []
                    for line in log_lines:
                        ts_text = _extract_timestamp(line)
                        if not ts_text:
                            # Drop untimestamped lines after a manual "clear sync log".
                            # Old Python tracebacks contain stack lines without timestamps
                            # and can otherwise survive filtering forever.
                            continue
                        try:
                            line_dt = dt.datetime.strptime(ts_text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=log_tz).astimezone(dt.timezone.utc)
                            if line_dt >= cleared_after_utc:
                                filtered_lines.append(line)
                        except Exception:
                            filtered_lines.append(line)
                    log_lines = filtered_lines
                lines = log_lines
                # Find last sync info
                for line in reversed(lines):
                    if "Done:" in line:
                        info["last_sync_summary"] = line.split("Done:")[-1].strip()
                        # Extract timestamp
                        ts_match = _re.match(r".*?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
                        if ts_match:
                            info["last_sync"] = ts_match.group(1)
                        break
                    elif "Fetched" in line:
                        fetch_match = _re.search(r"Fetched (\d+) transactions", line)
                        if fetch_match:
                            info["transactions"] = int(fetch_match.group(1))
                        ts_match = _re.match(r".*?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
                        if ts_match:
                            info["last_sync"] = ts_match.group(1)
                        break
                # Find errors
                info["error"] = _extract_last_error(lines)
        except Exception:
            pass

        cache_runs = _recent_fetch_cache_runs(
            svc,
            sync_timezone,
            limit=12,
            cleared_after_utc=cleared_after_utc,
        )
        cache_meta = cache_runs[-1] if cache_runs else None

        recent_runs = _parse_recent_runs(log_lines)
        if not recent_runs and info.get("error"):
            recent_runs = [{
                "time": _extract_timestamp(next((line for line in reversed(log_lines) if "RuntimeError:" in line or "[ERROR]" in line), "")),
                "status": "ERROR",
                "tx": None,
                "summary": str(info.get("error") or "Service error"),
            }]
        recent_runs = _merge_recent_runs(recent_runs, cache_runs, limit=12)

        latest_run = recent_runs[-1] if recent_runs else None
        latest_success = next((run for run in reversed(recent_runs) if str(run.get("status", "")).upper() == "SUCCESS"), None)

        if latest_success:
            if latest_success.get("time"):
                info["last_sync"] = latest_success.get("time")
            if latest_success.get("summary"):
                info["last_sync_summary"] = latest_success.get("summary")
            if latest_success.get("tx") is not None:
                info["transactions"] = latest_success.get("tx")

        streak = 0
        for run in reversed(recent_runs):
            run_status = str(run.get("status", "")).upper()
            if run_status == "RUNNING":
                continue
            if run_status == "SUCCESS":
                streak += 1
                continue
            break

        health_code, health_label, health_tone = _status_badge(
            str(info.get("status", "unknown")),
            str(info.get("error") or "").strip() or None,
            latest_run,
            runtime_ready,
        )
        info["health"] = health_code
        info["health_label"] = health_label
        info["health_tone"] = health_tone
        info["recent_runs"] = recent_runs
        info["latest_run"] = latest_run
        info["sync_streak"] = streak

        if sync_daily_time and sync_interval_hours:
            info["sync_schedule"] = f"{sync_daily_time} then every {sync_interval_hours}h"
        elif sync_interval_hours:
            info["sync_schedule"] = f"Every {sync_interval_hours}h"
        else:
            info["sync_schedule"] = "Not set"

        info["next_sync"] = _compute_next_sync_for_status(sync_daily_time, sync_interval_hours, sync_timezone)

        if not info.get("last_sync") and cache_meta and cache_meta.get("time"):
            info["last_sync"] = str(cache_meta.get("time"))
        if info.get("transactions") is None and cache_meta and cache_meta.get("tx") is not None:
            info["transactions"] = int(cache_meta.get("tx"))
        if cache_meta and cache_meta.get("file"):
            info["latest_fetch_cache"] = str(cache_meta.get("file"))
        if not info.get("next_sync"):
            info["next_sync"] = _compute_next_sync_for_status(sync_daily_time, sync_interval_hours, sync_timezone)

        banks_info.append(info)

    return {"ok": True, "banks": banks_info}


def trigger_bank_sync(bank_name: str) -> dict[str, Any]:
    """Trigger an immediate sync for a single bank container."""
    def _format_licence_block_message(reason: str, detail: str) -> str:
        code = (reason or "").strip().lower()
        if code == "no_key":
            return "Sync blocked: no active license key. Add a key in Step 1 (Activate) or start a trial."
        if code in {"offline_grace_expired", "network_unverified"}:
            return (
                "Sync blocked: license validation could not be refreshed. "
                "Reconnect to the internet and retry."
            )
        if code == "invalid":
            return f"Sync blocked: {detail or 'license key is invalid or expired.'}"
        if code == "offline_grace":
            return (
                "Sync is running in offline grace mode. "
                f"{detail or 'Reconnect soon to refresh license validation.'}"
            )
        return f"Sync blocked: {detail or 'license is not active.'}"

    docker_bin = _find_docker()
    compose_cmd = _resolve_compose_command()
    env = os.environ.copy()
    project_name = _detect_compose_project_name(docker_bin)
    if project_name:
        env["COMPOSE_PROJECT_NAME"] = project_name
    try:
        def _run_sync_with(interpreter: str) -> subprocess.CompletedProcess:
            sync_cmd = (
                "PIP_ROOT_USER_ACTION=ignore pip install -q -r /app/requirements.txt "
                f'&& PYTHONPATH=/app {interpreter} -c "import sync; sync.run_sync()"'
            )
            run_cmd = [*compose_cmd, "exec", "-T", bank_name, "bash", "-lc", sync_cmd]
            return subprocess.run(
                run_cmd,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(ROOT_DIR),
                env=env,
            )

        result = _run_sync_with("python")
        if result.returncode != 0:
            combined = f"{result.stdout}\n{result.stderr}".lower()
            if "modulenotfounderror" in combined or "no module named" in combined:
                result = _run_sync_with("python3")

        output = "\n".join(
            line for line in [
                (result.stdout or "").strip(),
                (result.stderr or "").strip(),
            ] if line
        )

        if result.returncode != 0:
            err_text = output.lower()
            if any(token in err_text for token in ["is not running", "no such container", "not found", "container"]):
                start_result = subprocess.run(
                    [*compose_cmd, "up", "-d", bank_name],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    cwd=str(ROOT_DIR),
                    env=env,
                )
                if start_result.returncode != 0:
                    return {
                        "ok": False,
                        "message": start_result.stderr.strip() or "Failed to start container for sync.",
                    }
                result = _run_sync_with("python")
                if result.returncode != 0:
                    combined = f"{result.stdout}\n{result.stderr}".lower()
                    if "modulenotfounderror" in combined or "no module named" in combined:
                        result = _run_sync_with("python3")
                output = "\n".join(
                    line for line in [
                        (result.stdout or "").strip(),
                        (result.stderr or "").strip(),
                    ] if line
                )
            if result.returncode != 0:
                return {"ok": False, "message": output or "Sync trigger failed."}

        blocked_match = re.search(r"Sync blocked(?:\s*\[([^\]]+)\])?:\s*(.+)", output)
        if blocked_match:
            blocked_reason = (blocked_match.group(1) or "").strip()
            blocked_detail = (blocked_match.group(2) or "").strip()
            return {
                "ok": False,
                "message": _format_licence_block_message(blocked_reason, blocked_detail),
                "reason": blocked_reason or "blocked",
            }

        explicit_error_match = re.search(r"\[ERROR\]\s+(.+)$", output, re.MULTILINE)
        if explicit_error_match:
            return {"ok": False, "message": explicit_error_match.group(1).strip() or "Sync failed."}
        runtime_error_match = re.search(r"RuntimeError:\s*(.+)$", output, re.MULTILINE)
        if runtime_error_match:
            return {"ok": False, "message": runtime_error_match.group(1).strip() or "Sync failed."}
        value_error_match = re.search(r"ValueError:\s*(.+)$", output, re.MULTILINE)
        if value_error_match:
            return {"ok": False, "message": value_error_match.group(1).strip() or "Sync failed."}

        fetched_match = re.search(r"Fetched\s+(\d+)\s+transactions", output)
        done_match = re.search(r"Done:\s*(.+)$", output, re.MULTILINE)
        if fetched_match:
            fetched = int(fetched_match.group(1))
            if done_match:
                return {"ok": True, "message": f"Sync complete. Fetched {fetched}. {done_match.group(1).strip()}"}
            if "No new transactions" in output:
                return {"ok": True, "message": f"Sync complete. Fetched {fetched}. No new transactions."}
            return {"ok": True, "message": f"Sync complete. Fetched {fetched} transaction(s)."}
        if done_match:
            return {"ok": True, "message": f"Sync complete. {done_match.group(1).strip()}"}
        if "No new transactions" in output:
            return {"ok": True, "message": "Sync complete. No new transactions."}
        return {"ok": True, "message": "Sync complete."}
    except Exception as e:
        return {"ok": False, "message": str(e)}


def set_bank_sync_date(bank_name: str, date_str: str) -> dict[str, Any]:
    """Update last_sync_date in a bank's state.json and clear imported/written refs."""
    import re as _re
    # Validate date format
    try:
        dt.date.fromisoformat(date_str)
    except ValueError:
        return {"ok": False, "message": f"Invalid date format: {date_str}. Use YYYY-MM-DD."}

    compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else ""
    storage = _get_bank_runtime_storage(bank_name, compose_text)
    state = _storage_read_json(storage, "state.json")

    state["last_sync_date"] = date_str
    state.pop("imported_refs", None)
    state.pop("written_dest_refs", None)
    state.pop("pending_map", None)

    _storage_write_json(storage, "state.json", state)
    return {"ok": True, "message": f"{bank_name}: sync date set to {date_str}. Will take effect on next sync."}


def clear_bank_sync_log(bank_name: str) -> dict[str, Any]:
    """Clear sync log history for one bank (UI-level history reset)."""
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else ""
    storage = _get_bank_runtime_storage(bank_name, compose_text)

    removed_files = 0
    failed_files = 0
    try:
        removed_files = _storage_remove_json_files(storage, "fetch_cache")
    except Exception:
        failed_files += 1

    state = _storage_read_json(storage, "state.json")
    state["sync_log_cleared_at"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    _storage_write_json(storage, "state.json", state)

    details = f"Removed {removed_files} cache file(s)"
    if failed_files:
        details += f", {failed_files} failed"
    return {
        "ok": True,
        "message": f"{bank_name}: sync log cleared. {details}.",
        "removed_files": removed_files,
        "failed_files": failed_files,
        "cleared_at": state.get("sync_log_cleared_at"),
    }


def fetch_docker_logs(service: str = "all", tail: int = 100) -> dict[str, Any]:
    """Fetch raw Docker compose logs for a bank service."""
    tail = min(max(tail, 10), 500)
    docker_bin = _find_docker()
    compose_cmd = _resolve_compose_command()
    cmd = [*compose_cmd, "logs", "--no-color", f"--tail={tail}"]
    if service and service != "all":
        cmd.append(service)
    env = os.environ.copy()
    project_name = _detect_compose_project_name(docker_bin)
    if project_name:
        env["COMPOSE_PROJECT_NAME"] = project_name
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            cwd=str(ROOT_DIR),
            env=env,
        )
        output = result.stdout or result.stderr or "(no output)"
        if result.returncode != 0:
            return {"ok": False, "logs": output}
        return {"ok": True, "logs": output}
    except Exception as e:
        return {"ok": False, "logs": f"Failed to fetch logs: {e}"}


def fetch_docker_logs_last_run(service: str = "all") -> dict[str, Any]:
    """Fetch logs for only the most recent sync cycle per bank.

    For each bank container, finds its last "Starting sync..." line and
    includes all logs from that point. If filtering a single bank, returns
    just that bank's last cycle. If "all", returns each bank's last cycle.
    """
    result = fetch_docker_logs(service, 1000)
    if not result.get("ok"):
        return result
    raw = result.get("logs", "")
    lines = raw.split("\n")

    # For each bank prefix, find the line index of its LAST "Starting sync"
    bank_last_start: dict[str, int] = {}
    for i, line in enumerate(lines):
        if "Starting sync" in line:
            prefix = line.split("|")[0].strip() if "|" in line else "_"
            bank_last_start[prefix] = i

    if not bank_last_start:
        return result

    # Cut from the earliest bank's last start → includes every bank's last run
    cut = min(bank_last_start.values())

    # Now filter: only keep lines that belong to a bank's last run (i.e. at or
    # after that bank's "Starting sync" line)
    filtered: list[str] = []
    for i, line in enumerate(lines):
        if i < cut:
            continue
        prefix = line.split("|")[0].strip() if "|" in line else "_"
        bank_start = bank_last_start.get(prefix)
        if bank_start is not None and i >= bank_start:
            filtered.append(line)
        elif prefix not in bank_last_start:
            # Unknown prefix or non-bank line, include it
            filtered.append(line)

    return {"ok": True, "logs": "\n".join(filtered) if filtered else raw}


def _compose_bank_services(compose_text: str) -> list[str]:
    import re as _re
    return _re.findall(r"^  (bank-\d+):", compose_text, _re.MULTILINE)


def _service_env_value(compose_text: str, service_name: str, key: str) -> str:
    import re as _re
    block_match = _re.search(
        rf"^  {_re.escape(service_name)}:\n(.*?)(?=^  bank-\d+:|^  actual-budget:|\Z)",
        compose_text,
        _re.MULTILINE | _re.DOTALL,
    )
    block = block_match.group(1) if block_match else ""
    m = _re.search(rf'^\s+{_re.escape(key)}:\s*(?:"([^"]*)"|\'([^\']*)\'|([^\n#]+))', block, _re.MULTILINE)
    if not m:
        return ""
    return (m.group(1) or m.group(2) or m.group(3) or "").strip()


def _service_csv_host_path(compose_text: str, service_name: str) -> str:
    import re as _re
    block_match = _re.search(
        rf"^  {_re.escape(service_name)}:\n(.*?)(?=^  bank-\d+:|^  actual-budget:|\Z)",
        compose_text,
        _re.MULTILINE | _re.DOTALL,
    )
    block = block_match.group(1) if block_match else ""
    m = _re.search(r'^\s+-\s*"([^"]+):/csv"\s*$', block, _re.MULTILINE)
    if not m:
        return ""
    return str(m.group(1) or "").strip()


def _host_path_exists_for_diagnostics(path_value: str) -> bool | None:
    import re as _re
    value = str(path_value or "").strip()
    if not value:
        return False
    if _re.match(r"^[A-Za-z]:[\\/]", value):
        return None
    if value.startswith("\\\\"):
        return None
    try:
        return Path(value).exists()
    except Exception:
        return False


def _format_debug_report_payload(
    *,
    ok: bool,
    status: str,
    title: str,
    root_cause: str,
    fix_suggestion: str,
    checks: list[dict[str, Any]],
    logs: str,
) -> dict[str, Any]:
    return {
        "ok": ok,
        "status": status,
        "title": title,
        "root_cause": root_cause,
        "fix_suggestion": fix_suggestion,
        "checks": checks,
        "logs": logs,
    }


def _clean_debug_log_line(line: str) -> str:
    text = str(line or "").strip()
    text = re.sub(r"^[^|]+?\|\s*", "", text)
    text = re.sub(
        r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2},\d+\s+\[(?:INFO|WARNING|ERROR)\]\s*",
        "",
        text,
    )
    return " ".join(text.split())


def _collect_recent_destination_issues(raw_logs: str) -> tuple[dict[str, str], str]:
    issue_map: dict[str, str] = {}
    latest_issue = ""
    patterns = {
        "actual": ("actual budget connection failed",),
        "notion": ("notion upsert failed",),
        "airtable": ("airtable write failed",),
        "google_sheets": ("google sheets write failed",),
        "csv": ("csv write failed",),
    }
    for line in str(raw_logs or "").splitlines():
        lowered = line.lower()
        for destination, tokens in patterns.items():
            if any(token in lowered for token in tokens):
                cleaned = _clean_debug_log_line(line)
                issue_map[destination] = cleaned
                latest_issue = cleaned
    return issue_map, latest_issue


def _collect_recent_push_issues(raw_logs: str) -> list[str]:
    issues: list[str] = []
    error_tokens = (
        "push: failed to read from",
        "push: cannot open actual budget",
        "push: error writing",
        "push: notion is not configured",
        "push: airtable is not configured",
        "push: google sheets is not configured",
        "push: csv is not configured",
        "push: csv file not found",
        "too-many-requests",
        "429",
    )
    for line in str(raw_logs or "").splitlines():
        lowered = line.lower()
        if "[error] push:" in lowered or any(token in lowered for token in error_tokens):
            issues.append(_clean_debug_log_line(line))
    return issues


def _normalize_push_period(period: str) -> str:
    value = str(period or "").strip().lower()
    return value if value in {"all", "30d", "2m", "3m"} else "all"


def fetch_destination_debug(target: str = "all", tail: int = 160) -> dict[str, Any]:
    compose_path = ROOT_DIR / "docker-compose.yml"
    if not compose_path.exists():
        return _format_debug_report_payload(
            ok=False,
            status="error",
            title="Destination debug",
            root_cause="docker-compose.yml not found.",
            fix_suggestion="Generate config first from the wizard, then restart sync.",
            checks=[],
            logs="",
        )

    compose_text = compose_path.read_text(encoding="utf-8")
    bank_services = _compose_bank_services(compose_text)
    first_bank = bank_services[0] if bank_services else ""
    docker_bin = _find_docker()
    checks: list[dict[str, Any]] = []

    def _container_running(container_name: str) -> bool:
        if not container_name:
            return False
        try:
            inspect = subprocess.run(
                [docker_bin, "inspect", "-f", "{{.State.Running}}", container_name],
                capture_output=True, text=True, timeout=6, cwd=str(ROOT_DIR),
            )
            return inspect.returncode == 0 and inspect.stdout.strip().lower() == "true"
        except Exception:
            return False

    actual_container = _service_container_name("actual-budget", compose_text)
    actual_ok = _container_running(actual_container)
    notion_enabled = bool(_service_env_value(compose_text, first_bank, "NOTION_API_KEY")) and bool(_service_env_value(compose_text, first_bank, "NOTION_DATABASE_ID"))
    airtable_enabled = bool(_service_env_value(compose_text, first_bank, "AIRTABLE_ACCESS_TOKEN")) and bool(_service_env_value(compose_text, first_bank, "AIRTABLE_BASE_ID")) and bool(_service_env_value(compose_text, first_bank, "AIRTABLE_TABLE_ID"))
    sheets_enabled = bool(_service_env_value(compose_text, first_bank, "SHEETS_SPREADSHEET_ID"))
    csv_file = _service_env_value(compose_text, first_bank, "CSV_FILE")
    csv_host_path = _service_csv_host_path(compose_text, first_bank)
    csv_enabled = bool(csv_file)
    csv_path_ok = True
    csv_path_reason = ""
    if csv_enabled:
        if not csv_host_path:
            csv_path_ok = False
            csv_path_reason = "CSV enabled but /csv bind mount is missing."
        else:
            csv_exists = _host_path_exists_for_diagnostics(csv_host_path)
            if csv_exists is False:
                csv_path_ok = False
                csv_path_reason = f"CSV host path not found: {csv_host_path}"
            elif csv_exists is None:
                csv_path_reason = "CSV host path check skipped (host-specific path)."

    checks_all = [
        {"destination": "actual", "status": "ok" if actual_ok else "error", "note": "Actual container running" if actual_ok else "Actual container not running"},
        {"destination": "notion", "status": "ok" if notion_enabled else "off", "note": "Notion configured" if notion_enabled else "Notion not configured"},
        {"destination": "airtable", "status": "ok" if airtable_enabled else "off", "note": "Airtable configured" if airtable_enabled else "Airtable not configured"},
        {"destination": "google_sheets", "status": "ok" if sheets_enabled else "off", "note": "Google Sheets configured" if sheets_enabled else "Google Sheets not configured"},
        {"destination": "csv", "status": "ok" if (csv_enabled and csv_path_ok) else ("error" if csv_enabled else "off"), "note": "CSV path ready" if (csv_enabled and csv_path_ok) else (csv_path_reason or "CSV not configured")},
    ]
    raw = fetch_docker_logs("all", tail)
    raw_logs = str(raw.get("logs", ""))
    recent_issues, latest_issue = _collect_recent_destination_issues(raw_logs)

    for row in checks_all:
        destination = str(row.get("destination", "")).strip()
        issue = recent_issues.get(destination)
        if issue and row.get("status") != "off":
            row["status"] = "error"
            row["note"] = issue

    checks = checks_all if target == "all" else [c for c in checks_all if c.get("destination") == target]
    error_checks = [c for c in checks if c.get("status") == "error"]
    if latest_issue and (target == "all" or recent_issues.get(target)):
        root_cause = latest_issue
        fix = "Fix the destination credentials, permissions, or field mapping, then retry sync."
        status = "error"
        ok = False
    elif error_checks:
        root_cause = error_checks[0].get("note") or "Destination configuration error detected."
        fix = "Fix the destination path or config, then Save and Apply + restart sync."
        status = "error"
        ok = False
    else:
        root_cause = "No destination configuration errors detected."
        fix = "If writes still fail, inspect raw logs for API/auth/schema errors."
        status = "ok"
        ok = True

    filtered_lines = [
        ln for ln in raw_logs.splitlines()
        if any(token in ln.lower() for token in ("notion", "airtable", "sheets", "csv", "push", "error", "traceback", "warning"))
    ]
    logs = "\n".join(filtered_lines[-200:]) if filtered_lines else raw_logs
    return _format_debug_report_payload(
        ok=ok,
        status=status,
        title="Destination debug",
        root_cause=root_cause,
        fix_suggestion=fix,
        checks=checks,
        logs=logs,
    )


def fetch_push_debug(service: str = "all", tail: int = 160) -> dict[str, Any]:
    compose_path = ROOT_DIR / "docker-compose.yml"
    if not compose_path.exists():
        return _format_debug_report_payload(
            ok=False,
            status="error",
            title="Push transactions debug",
            root_cause="docker-compose.yml not found.",
            fix_suggestion="Generate config first from the wizard.",
            checks=[],
            logs="",
        )
    compose_text = compose_path.read_text(encoding="utf-8")
    bank_services = _compose_bank_services(compose_text)
    if service != "all":
        bank_services = [svc for svc in bank_services if svc == service]

    checks: list[dict[str, Any]] = []
    for svc in bank_services:
        container_name = _service_container_name(svc, compose_text)
        running = False
        try:
            docker_bin = _find_docker()
            inspect = subprocess.run(
                [docker_bin, "inspect", "-f", "{{.State.Running}}", container_name],
                capture_output=True, text=True, timeout=6, cwd=str(ROOT_DIR),
            )
            running = inspect.returncode == 0 and inspect.stdout.strip().lower() == "true"
        except Exception:
            running = False
        checks.append({
            "bank": svc,
            "container": container_name,
            "running": running,
        })

    raw = fetch_docker_logs(service, tail)
    raw_logs = str(raw.get("logs", ""))
    push_issues = _collect_recent_push_issues(raw_logs)
    push_lines = [
        ln for ln in raw_logs.splitlines()
        if any(token in ln.lower() for token in ("push:", "push done:", "--push-from", "--push-to", "too-many-requests", "429", "traceback", "error"))
    ]
    logs = "\n".join(push_lines[-200:]) if push_lines else raw_logs

    stopped = [c for c in checks if not c.get("running")]
    if stopped:
        root_cause = f"{stopped[0]['bank']} container is not running."
        fix = "Restart sync containers, then retry push."
        status = "warning"
        ok = False
    elif push_issues:
        root_cause = push_issues[-1]
        fix = "Fix the source or destination error shown above, then retry push."
        status = "error"
        ok = False
    else:
        root_cause = "Push runtime looks available."
        fix = "If push still fails, inspect raw logs for source/destination validation errors."
        status = "ok"
        ok = True

    return _format_debug_report_payload(
        ok=ok,
        status=status,
        title="Push transactions debug",
        root_cause=root_cause,
        fix_suggestion=fix,
        checks=checks,
        logs=logs,
    )


def fetch_wizard_compose_debug(tail: int = 200) -> dict[str, Any]:
    compose_path = ROOT_DIR / "docker-compose.yml"
    if not compose_path.exists():
        return _format_debug_report_payload(
            ok=False,
            status="error",
            title="Wizard/Compose debug",
            root_cause="docker-compose.yml not found.",
            fix_suggestion="Generate config from wizard and retry.",
            checks=[],
            logs="",
        )
    compose_text = compose_path.read_text(encoding="utf-8")
    checks: list[dict[str, Any]] = []
    bank_services = _compose_bank_services(compose_text)
    required_services = ["syncbank-wizard", "actual-budget"] + bank_services
    for svc in required_services:
        present = f"  {svc}:" in compose_text
        checks.append({"service": svc, "present": present})

    wizard_cfg = _service_env_value(compose_text, "syncbank-wizard", "SYNCBANK_CONFIG_DIR_HOST")
    app_host = _service_env_value(compose_text, "syncbank-wizard", "SYNCBANK_APP_HOST_PATH")
    if wizard_cfg:
        checks.append({"path": "SYNCBANK_CONFIG_DIR_HOST", "exists": Path(wizard_cfg).exists(), "value": wizard_cfg})
    if app_host:
        checks.append({"path": "SYNCBANK_APP_HOST_PATH", "exists": Path(app_host).exists(), "value": app_host})
    for svc in bank_services:
        csv_host = _service_csv_host_path(compose_text, svc)
        if csv_host:
            csv_exists = _host_path_exists_for_diagnostics(csv_host)
            row: dict[str, Any] = {"path": f"{svc}:/csv", "value": csv_host}
            if csv_exists is None:
                row["exists"] = "unknown"
                row["note"] = "Host-specific path check skipped."
            else:
                row["exists"] = csv_exists
            checks.append(row)

    bad = [c for c in checks if c.get("present") is False or c.get("exists") is False]
    if bad:
        root = f"Compose/runtime mismatch: {bad[0]}"
        fix = "Fix missing service/path, then Save and Apply + restart containers."
        status = "error"
        ok = False
    else:
        root = "Compose structure and key host paths look valid."
        fix = "If runtime still fails, inspect Raw logs for container-specific errors."
        status = "ok"
        ok = True

    raw = fetch_docker_logs("all", tail)
    logs = str(raw.get("logs", ""))
    return _format_debug_report_payload(
        ok=ok,
        status=status,
        title="Wizard/Compose debug",
        root_cause=root,
        fix_suggestion=fix,
        checks=checks,
        logs=logs,
    )


def backfill_from_actual() -> dict[str, Any]:
    """Run sync.py --backfill for each configured bank container.

    Backfill always reads from Actual Budget and writes to configured
    destinations (Notion/Sheets/CSV), matching the main sync implementation.
    """
    compose_path = ROOT_DIR / "docker-compose.yml"
    if not compose_path.exists():
        return {"ok": False, "message": "docker-compose.yml not found. Generate config first."}

    import re as _re

    compose_text = compose_path.read_text(encoding="utf-8")
    bank_services = _re.findall(r"^  (bank-\d+):", compose_text, _re.MULTILINE)
    if not bank_services:
        return {"ok": False, "message": "No bank services found in docker-compose.yml."}

    docker_bin = _find_docker()
    results: list[dict[str, Any]] = []
    running_count = 0

    for svc in bank_services:
        container_name = _service_container_name(svc, compose_text)
        try:
            inspect = subprocess.run(
                [docker_bin, "inspect", "-f", "{{.State.Running}}", container_name],
                capture_output=True,
                text=True,
                timeout=10,
                cwd=str(ROOT_DIR),
            )
            is_running = inspect.returncode == 0 and inspect.stdout.strip().lower() == "true"
        except Exception:
            is_running = False

        if not is_running:
            results.append({"bank": svc, "ok": True, "summary": "Skipped (container not running)"})
            continue

        running_count += 1
        try:
            sync_py_content = (APP_DIR / "sync.py").read_text(encoding="utf-8")
            result = subprocess.run(
                [docker_bin, "exec", "-i", container_name, "bash", "-c",
                 "cat > /tmp/sync_push.py && PIP_ROOT_USER_ACTION=ignore pip install -q -r /app/requirements.txt && PYTHONPATH=/app python3 /tmp/sync_push.py --backfill"],
                input=sync_py_content,
                capture_output=True,
                text=True,
                timeout=600,
                cwd=str(ROOT_DIR),
            )
            output = (result.stdout + result.stderr).strip()
            rate_limited = "Too Many Requests" in output or "rate_limited" in output
            notion_failed = "Notion upsert failed" in output
            summary = next(
                (line for line in reversed(output.splitlines()) if "Backfill done:" in line),
                output[-300:] if output else ("Backfill completed." if result.returncode == 0 else "No output"),
            )
            ok = result.returncode == 0
            if rate_limited:
                ok = False
                summary = "Notion API rate-limited (HTTP 429). Wait a few minutes and retry."
            elif notion_failed:
                ok = False
                summary = "Notion write failed for one or more transactions. Check logs and retry."
            results.append({"bank": svc, "ok": ok, "summary": summary})
        except subprocess.TimeoutExpired:
            results.append({"bank": svc, "ok": False, "summary": "Timed out after 600s"})
        except Exception as e:
            results.append({"bank": svc, "ok": False, "summary": str(e)})

    if running_count == 0:
        return {
            "ok": False,
            "message": "No running bank containers found. Click 'Restart sync' first.",
            "details": results,
        }

    all_ok = all(r["ok"] for r in results)
    msg = " | ".join(f"{r['bank']}: {r['summary']}" for r in results)
    return {"ok": all_ok, "message": msg, "details": results}


def push_transactions(from_dest: str, to_dest: str, period: str = "all") -> dict[str, Any]:
    """Run sync.py --push-from=X --push-to=Y for each running bank container."""
    from_dest = str(from_dest or "").strip().lower()
    to_dest = str(to_dest or "").strip().lower()
    period = _normalize_push_period(period)
    compose_path = ROOT_DIR / "docker-compose.yml"
    if not compose_path.exists():
        return {"ok": False, "message": "docker-compose.yml not found. Generate config first."}

    import re as _re
    compose_text = compose_path.read_text(encoding="utf-8")
    bank_services = _re.findall(r"^  (bank-\d+):", compose_text, _re.MULTILINE)
    if not bank_services:
        return {"ok": False, "message": "No bank services found in docker-compose.yml."}

    def _service_label(service_name: str) -> str:
        block_match = _re.search(
            rf"^  {_re.escape(service_name)}:\n(.*?)(?=^  bank-\d+:|^  actual-budget:|\Z)",
            compose_text,
            _re.MULTILINE | _re.DOTALL,
        )
        block = block_match.group(1) if block_match else ""
        for key in ("ACTUAL_ACCOUNT", "BANK_LABEL"):
            m = _re.search(rf'^\s+{key}:\s*(?:"([^"]*)"|\'([^\']*)\'|([^\n#]+))', block, _re.MULTILINE)
            if not m:
                continue
            value = (m.group(1) or m.group(2) or m.group(3) or "").strip()
            if value:
                return value
        return service_name

    def _parse_push_counts(summary_line: str) -> tuple[int, int, int, int] | None:
        """Parse Push done summary line.

        Returns tuple: (written, updated_existing, skipped, errors)
        """
        m = _re.search(
            r"Push done:\s*(\d+)\s+written,\s*(\d+)\s+updated existing,\s*(\d+)\s+skipped.*?,\s*(\d+)\s+errors",
            summary_line,
        )
        if m:
            return tuple(int(m.group(i)) for i in range(1, 5))
        # Backward compatibility with older runtime format
        m = _re.search(
            r"Push done:\s*(\d+)\s+written,\s*(\d+)\s+skipped.*?,\s*(\d+)\s+errors",
            summary_line,
        )
        if m:
            written = int(m.group(1))
            skipped = int(m.group(2))
            errors = int(m.group(3))
            return (written, 0, skipped, errors)
        return None

    def _parse_push_read_count(full_output: str) -> int:
        matches = _re.findall(r"Push:\s*read\s*(\d+)\s+transactions\s+from", full_output or "")
        if not matches:
            return 0
        return int(matches[-1])

    def _parse_push_no_ref_count(full_output: str) -> int:
        matches = _re.findall(r"Push:\s*(\d+)\s+transactions\s+skipped\s+—\s+no entry reference", full_output or "")
        if not matches:
            return 0
        return int(matches[-1])

    docker_bin = _find_docker()
    results: list[dict[str, Any]] = []
    running_count = 0
    actual_rate_limited = False
    shared_source_processed = False

    for svc in bank_services:
        if from_dest in {"airtable", "csv", "sheets"} and shared_source_processed:
            results.append({
                "bank": svc,
                "name": _service_label(svc),
                "ok": True,
                "summary": f"Skipped ({from_dest} source already processed by another running bank container).",
            })
            continue
        if to_dest == "actual" and actual_rate_limited:
            results.append({
                "bank": svc,
                "name": _service_label(svc),
                "ok": False,
                "summary": "Skipped due to Actual login rate limit from previous bank attempt.",
            })
            continue
        display_name = _service_label(svc)
        container_name = _service_container_name(svc, compose_text)
        try:
            inspect = subprocess.run(
                [docker_bin, "inspect", "-f", "{{.State.Running}}", container_name],
                capture_output=True, text=True, timeout=10, cwd=str(ROOT_DIR),
            )
            is_running = inspect.returncode == 0 and inspect.stdout.strip().lower() == "true"
        except Exception:
            is_running = False

        if not is_running:
            results.append({"bank": svc, "name": display_name, "ok": True, "summary": "Skipped (container not running)"})
            continue

        running_count += 1
        try:
            # Pipe the host sync.py directly to bypass macOS Docker bind-mount cache
            sync_py_content = (APP_DIR / "sync.py").read_text(encoding="utf-8")
            result = subprocess.run(
                [docker_bin, "exec", "-i", container_name, "bash", "-c",
                 f"cat > /tmp/sync_push.py && PIP_ROOT_USER_ACTION=ignore pip install -q -r /app/requirements.txt && PYTHONPATH=/app python3 /tmp/sync_push.py --push-from={from_dest} --push-to={to_dest} --push-period={period}"],
                input=sync_py_content,
                capture_output=True, text=True, timeout=240, cwd=str(ROOT_DIR),
            )
            output = (result.stdout + result.stderr).strip()
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            summary = next((line for line in reversed(lines) if "Push done:" in line), "")
            if not summary:
                summary = next(
                    (line for line in reversed(lines) if "[ERROR] Push:" in line or "ERROR] Push:" in line),
                    "",
                )
            if not summary:
                summary = lines[-1] if lines else ("Push completed." if result.returncode == 0 else "No output")
            counts = _parse_push_counts(summary)
            # Treat parsed "Push done ... 0 errors" as success even when the
            # shell return code is non-zero (e.g. wrapper/pip noise after run).
            ok = result.returncode == 0
            if counts is not None and counts[3] == 0:
                ok = True
            result_item: dict[str, Any] = {"bank": svc, "name": display_name, "ok": ok, "summary": summary}
            if counts:
                result_item["written"] = counts[0]
                result_item["updated_existing"] = counts[1]
                result_item["skipped"] = counts[2]
                result_item["errors"] = counts[3]
            elif not ok:
                # Ensure total error counter reflects hard failures even when
                # the sync script exits before emitting a "Push done" summary.
                result_item["errors"] = 1
            result_item["source_read"] = _parse_push_read_count(output)
            result_item["skipped_no_ref"] = _parse_push_no_ref_count(output)
            results.append(result_item)
            lowered_output = output.lower()
            if from_dest in {"airtable", "csv", "sheets"}:
                shared_source_processed = True
            if to_dest == "actual" and ("too-many-requests" in lowered_output or "429 too many requests" in lowered_output):
                actual_rate_limited = True
        except subprocess.TimeoutExpired:
            results.append({"bank": svc, "name": display_name, "ok": False, "summary": "Timed out after 240s"})
        except Exception as e:
            results.append({"bank": svc, "name": display_name, "ok": False, "summary": str(e)})

    if running_count == 0:
        return {"ok": False, "message": "No running bank containers found.", "details": results}

    all_ok = all(r["ok"] for r in results)
    total_written = sum(int(r.get("written", 0)) for r in results)
    total_updated = sum(int(r.get("updated_existing", 0)) for r in results)
    total_skipped = sum(int(r.get("skipped", 0)) for r in results)
    total_source_read = sum(int(r.get("source_read", 0)) for r in results)
    total_skipped_no_ref = sum(int(r.get("skipped_no_ref", 0)) for r in results)
    total_errors = sum(int(r.get("errors", 0)) for r in results)
    msg = f"{total_written} new, {total_updated} updated, {total_skipped} skipped - Read {total_source_read} from source"
    if total_errors > 0:
        msg += f" - {total_errors} errors"
    if total_skipped_no_ref > 0:
        msg += f" - {total_skipped_no_ref} skipped without Entry Reference"
    if not all_ok:
        first_failure = next((r for r in results if not r.get("ok")), None)
        if first_failure:
            failure_summary = str(first_failure.get("summary", "")).strip().replace("\n", " ")
            if failure_summary:
                msg += f" - {failure_summary[:220]}"
    return {"ok": all_ok, "message": msg, "details": results}


def cleanup_duplicates() -> dict[str, Any]:
    """Delete duplicate entries from Notion and Google Sheets.

    Root cause of duplicates: pending transactions were written with
    ext_id="fallback:..." and when confirmed they were written again with
    ext_id="ref:...", producing two entries for the same transaction.

    Strategy:
    - Notion: archive pages whose External ID starts with "fallback:" AND a
      confirmed page with the same (date, amount, payee, notes) exists.
    - Sheets: delete rows whose Reference is empty AND a row with the same
      (date, amount, description) and a non-empty Reference exists.
    Both operations run inside each bank container via docker exec.
    """
    compose_path = ROOT_DIR / "docker-compose.yml"
    if not compose_path.exists():
        return {"ok": False, "message": "docker-compose.yml not found."}

    import re as _re
    compose_text = compose_path.read_text(encoding="utf-8")
    bank_services = _re.findall(r"^  (bank-\d+):", compose_text, _re.MULTILINE)
    if not bank_services:
        return {"ok": False, "message": "No bank services found in docker-compose.yml."}

    cleanup_script = r"""
import os, sys, logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("cleanup")

NOTION_API_KEY     = os.environ.get("NOTION_API_KEY", "")
NOTION_DATABASE_ID = os.environ.get("NOTION_DATABASE_ID", "")
NOTION_VERSION     = "2022-06-28"
NOTION_PROP_EXTERNAL_ID = os.environ.get("NOTION_PROP_EXTERNAL_ID", "")
NOTION_PROP_DATE   = os.environ.get("NOTION_PROP_DATE", "")
NOTION_PROP_AMOUNT = os.environ.get("NOTION_PROP_AMOUNT", "")
NOTION_PROP_PAYEE  = os.environ.get("NOTION_PROP_PAYEE", "")
NOTION_PROP_NOTES  = os.environ.get("NOTION_PROP_NOTES", "")

sys.path.insert(0, "/app")
try:
    from sheets_sync import _get_access_token, _api_get, _api_batch_update, sheets_enabled
    SHEETS_ENABLED = sheets_enabled()
    SHEETS_SPREADSHEET_ID = os.environ.get("SHEETS_SPREADSHEET_ID", "")
except Exception as e:
    SHEETS_ENABLED = False
    log.warning("Sheets not available: %s", e)

notion_deleted = sheets_deleted = 0

# ── Notion cleanup ────────────────────────────────────────────────────
if NOTION_API_KEY and NOTION_DATABASE_ID and NOTION_PROP_EXTERNAL_ID:
    try:
        import requests as _req
        headers = {
            "Authorization": f"Bearer {NOTION_API_KEY}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }
        db_id = NOTION_DATABASE_ID.replace("-", "")

        # Fetch all pages (paginate)
        pages = []
        start_cursor = None
        while True:
            body = {"page_size": 100}
            if start_cursor:
                body["start_cursor"] = start_cursor
            r = _req.post(f"https://api.notion.com/v1/databases/{db_id}/query",
                          headers=headers, json=body, timeout=30)
            r.raise_for_status()
            data = r.json()
            pages.extend(data.get("results", []))
            if not data.get("has_more"):
                break
            start_cursor = data.get("next_cursor")

        log.info("Notion: fetched %d pages total", len(pages))

        def _get_text(props, prop_name):
            if not prop_name or prop_name not in props:
                return ""
            p = props[prop_name]
            rt = p.get("rich_text", [])
            if rt:
                return rt[0].get("plain_text", "")
            t = p.get("title", [])
            if t:
                return t[0].get("plain_text", "")
            return ""

        def _get_date(props, prop_name):
            if not prop_name or prop_name not in props:
                return ""
            d = props[prop_name].get("date") or {}
            return d.get("start", "")

        def _get_number(props, prop_name):
            if not prop_name or prop_name not in props:
                return ""
            return str(props[prop_name].get("number", ""))

        # Build sets for dedup detection:
        # ── Step 1: strip "ref:" prefix from entries that still have it ──
        # (written by old sync before the prefix was removed)
        notion_updated = 0
        pages_to_strip = [(p["id"], _get_text(p.get("properties",{}), NOTION_PROP_EXTERNAL_ID)[4:])
                          for p in pages
                          if _get_text(p.get("properties",{}), NOTION_PROP_EXTERNAL_ID).startswith("ref:")]

        for page_id, raw_ref in pages_to_strip:
            r = _req.patch(f"https://api.notion.com/v1/pages/{page_id}",
                           headers=headers,
                           json={"properties": {NOTION_PROP_EXTERNAL_ID: {"rich_text": [{"type": "text", "text": {"content": raw_ref}}]}}},
                           timeout=20)
            if r.ok:
                notion_updated += 1
                log.info("Notion: stripped ref: prefix → %s", raw_ref[:50])
            else:
                log.warning("Notion: failed to strip prefix on %s: %s", page_id, r.text[:200])

        log.info("Notion: updated %d entries (removed ref: prefix)", notion_updated)

        # Re-read pages after update so the rest of the logic sees the new values
        if notion_updated > 0:
            pages = []
            start_cursor = None
            while True:
                body = {"page_size": 100}
                if start_cursor:
                    body["start_cursor"] = start_cursor
                r = _req.post(f"https://api.notion.com/v1/databases/{db_id}/query",
                              headers=headers, json=body, timeout=30)
                r.raise_for_status()
                data = r.json()
                pages.extend(data.get("results", []))
                if not data.get("has_more"):
                    break
                start_cursor = data.get("next_cursor")

        # ── Step 2: build confirmed sets from clean (non-fallback) entries ──
        confirmed_refs = set()     # raw IDs that are confirmed
        confirmed_fallbacks = set()  # fallback keys for confirmed entries
        raw_ref_to_pages = {}      # raw_ref → list of page_ids (for exact-duplicate detection)

        for page in pages:
            props = page.get("properties", {})
            ext_id = _get_text(props, NOTION_PROP_EXTERNAL_ID)
            if ext_id and not ext_id.startswith("fallback:"):
                # This is a confirmed entry (raw transaction ID)
                confirmed_refs.add(ext_id)
                date_s = _get_date(props, NOTION_PROP_DATE)
                amount = _get_number(props, NOTION_PROP_AMOUNT)
                payee  = _get_text(props, NOTION_PROP_PAYEE)
                notes  = _get_text(props, NOTION_PROP_NOTES)
                confirmed_fallbacks.add(f"fallback:{date_s}|{amount}|{payee}|{notes}")
                raw_ref_to_pages.setdefault(ext_id, []).append(page)

        log.info("Notion: %d confirmed transactions, %d with exact duplicates",
                 len(confirmed_refs), sum(1 for v in raw_ref_to_pages.values() if len(v) > 1))

        # ── Step 3: archive duplicates ──
        # Type A — "fallback:..." entries where a confirmed raw-ID entry exists
        for page in pages:
            props = page.get("properties", {})
            ext_id = _get_text(props, NOTION_PROP_EXTERNAL_ID)
            should_archive = False
            reason = ""
            if ext_id.startswith("fallback:") and ext_id in confirmed_fallbacks:
                should_archive = True
                reason = "pending duplicate (confirmed version exists)"
            if should_archive:
                r = _req.patch(f"https://api.notion.com/v1/pages/{page['id']}",
                               headers=headers, json={"archived": True}, timeout=20)
                if r.ok:
                    notion_deleted += 1
                    log.info("Notion: archived (%s) ext_id=%s", reason, ext_id[:60])
                else:
                    log.warning("Notion: failed to archive %s: %s", page["id"], r.text[:200])

        # Type B — exact raw-ID duplicates (same ID, two pages)
        # Keep the one with a date populated; archive the sparse one
        for raw_ref, dup_pages in raw_ref_to_pages.items():
            if len(dup_pages) < 2:
                continue
            has_date = lambda p: bool(_get_date(p.get("properties", {}), NOTION_PROP_DATE))
            full = [p for p in dup_pages if has_date(p)]
            sparse = [p for p in dup_pages if not has_date(p)]
            # If all have dates, keep the most recently created, archive the rest
            if not sparse:
                sparse = sorted(dup_pages, key=lambda p: p.get("created_time",""))[:-1]
            for page in sparse:
                r = _req.patch(f"https://api.notion.com/v1/pages/{page['id']}",
                               headers=headers, json={"archived": True}, timeout=20)
                if r.ok:
                    notion_deleted += 1
                    log.info("Notion: archived exact-duplicate page for ref=%s", raw_ref[:50])
                else:
                    log.warning("Notion: failed to archive duplicate %s", page["id"])

    except Exception as e:
        log.error("Notion cleanup error: %s", e)
else:
    log.info("Notion not configured — skipping")

# ── Sheets cleanup ────────────────────────────────────────────────────
if SHEETS_ENABLED and SHEETS_SPREADSHEET_ID:
    try:
        token = _get_access_token()
        data = _api_get(token, SHEETS_SPREADSHEET_ID, "A2:H")
        rows_data = data.get("values", [])
        log.info("Sheets: fetched %d data rows", len(rows_data))

        # Build set of (date, amount, desc) for rows with a non-empty Reference
        confirmed_keys = set()
        for row in rows_data:
            ref = row[7].strip() if len(row) > 7 else ""
            if ref:
                date_s  = row[0].strip() if len(row) > 0 else ""
                amount  = row[2].strip() if len(row) > 2 else ""
                desc    = row[1].strip() if len(row) > 1 else ""
                confirmed_keys.add(f"{date_s}|{amount}|{desc}")

        # Find row indices (1-based, skip header = row 1) to delete
        # Rows with empty Reference that match a confirmed key
        rows_to_delete = []
        for i, row in enumerate(rows_data):
            ref = row[7].strip() if len(row) > 7 else ""
            if not ref:
                date_s  = row[0].strip() if len(row) > 0 else ""
                amount  = row[2].strip() if len(row) > 2 else ""
                desc    = row[1].strip() if len(row) > 1 else ""
                if f"{date_s}|{amount}|{desc}" in confirmed_keys:
                    rows_to_delete.append(i + 1)  # +1 for header, 0-based sheet index = i+1

        log.info("Sheets: %d duplicate rows to delete", len(rows_to_delete))

        # Delete in reverse order so indices stay valid
        for sheet_row_idx in sorted(rows_to_delete, reverse=True):
            _api_batch_update(token, SHEETS_SPREADSHEET_ID, [{
                "deleteDimension": {
                    "range": {
                        "sheetId": 0,
                        "dimension": "ROWS",
                        "startIndex": sheet_row_idx,   # 0-based: row 1 = header, data starts at 1
                        "endIndex": sheet_row_idx + 1,
                    }
                }
            }])
            sheets_deleted += 1

    except Exception as e:
        log.error("Sheets cleanup error: %s", e)
else:
    log.info("Sheets not configured — skipping")

log.info("Cleanup done: %d Notion pages archived, %d Sheets rows deleted", notion_deleted, sheets_deleted)
"""

    results = []
    for svc in bank_services:
        try:
            result = subprocess.run(
                ["docker", "exec", "-i", svc, "python3", "-"],
                input=cleanup_script,
                capture_output=True, text=True, timeout=180, cwd=str(ROOT_DIR)
            )
            output = (result.stdout + result.stderr).strip()
            summary = next(
                (l for l in reversed(output.splitlines()) if "Cleanup done" in l),
                output[-300:] if output else "No output"
            )
            results.append({"bank": svc, "ok": result.returncode == 0, "summary": summary})
        except subprocess.TimeoutExpired:
            results.append({"bank": svc, "ok": False, "summary": "Timed out after 180s"})
        except Exception as e:
            results.append({"bank": svc, "ok": False, "summary": str(e)})

    all_ok = all(r["ok"] for r in results)
    msg = " | ".join(f"{r['bank']}: {r['summary']}" for r in results)
    return {"ok": all_ok, "message": msg, "details": results}


def resync_transactions() -> dict[str, Any]:
    """Reset last_sync_date in all bank state files and restart containers.

    This forces a full re-fetch on the next sync cycle so new destinations
    (e.g. Google Sheets) receive previously imported transactions.
    """
    reset_count = 0
    state_entries: list[tuple[dict[str, Any], str]] = []

    compose_text = COMPOSE_FILE.read_text(encoding="utf-8") if COMPOSE_FILE.exists() else ""
    bank_services = _list_bank_services_from_compose(compose_text)
    for svc in bank_services:
        state_entries.append((_get_bank_runtime_storage(svc, compose_text), "state.json"))

    # Backward-compatible fallback if compose parsing found nothing
    if not state_entries:
        legacy_candidates = [ROOT_DIR / "data" / "state.json"]
        legacy_candidates.extend(BANK_DATA_ROOT.glob("bank-*/state.json"))
        legacy_candidates.extend(LEGACY_BANK_DATA_ROOT.glob("bank-*/state.json"))
        legacy_candidates.extend(ROOT_DIR.glob("data-bank-*/state.json"))
        seen: set[Path] = set()
        for candidate in legacy_candidates:
            if candidate.exists() and candidate not in seen:
                state_entries.append((_bind_storage(candidate.parent), "state.json"))
                seen.add(candidate)

    for storage, relative_path in state_entries:
        try:
            state = _storage_read_json(storage, relative_path)
            if "last_sync_date" in state:
                state.pop("last_sync_date")
                _storage_write_json(storage, relative_path, state)
                reset_count += 1
        except Exception:
            pass
    # Restart containers so they pick up the reset state
    try:
        docker_restart()
    except Exception:
        pass
    if reset_count > 0:
        msg = f"Re-syncing {reset_count} bank(s) — old transactions will be sent to all destinations shortly."
    else:
        msg = "All banks are already up to date. Nothing to re-sync."
    return {"ok": True, "message": msg}


# ─── Self-update helpers ──────────────────────────────────────────────

UPDATE_MANIFEST_URL = os.environ.get(
    "SYNCBANK_MANIFEST_URL", "https://syncbank.app/releases/latest.json"
)
BETA_MANIFEST_URL = "https://beta.syncbank.app/releases/beta.json"


def _is_beta_enrolled() -> bool:
    try:
        config = load_json(CONFIG_FILE) if CONFIG_FILE.exists() else {}
        return bool(config.get("beta_enrolled"))
    except Exception:
        return False


def _active_manifest_url() -> str:
    if _is_beta_enrolled():
        return BETA_MANIFEST_URL
    return UPDATE_MANIFEST_URL


def get_beta_status() -> dict[str, Any]:
    try:
        config = load_json(CONFIG_FILE) if CONFIG_FILE.exists() else {}
        return {"enrolled": bool(config.get("beta_enrolled"))}
    except Exception:
        return {"enrolled": False}


def _machine_fingerprint() -> str:
    import hashlib
    parts = []
    try:
        parts.append(open("/etc/hostname").read().strip())
    except Exception:
        pass
    try:
        parts.append(open("/proc/sys/kernel/random/boot_id").read().strip())
    except Exception:
        pass
    raw = ":".join(parts) or "unknown"
    return hashlib.sha256(raw.encode()).hexdigest()


def beta_enroll(payload: dict[str, Any]) -> dict[str, Any]:
    import threading
    email = str(payload.get("email", "")).strip()
    if not email or "@" not in email:
        raise ValueError("Valid email required.")
    fingerprint = _machine_fingerprint()
    config = load_json(CONFIG_FILE) if CONFIG_FILE.exists() else {}
    config["beta_enrolled"] = True
    config["beta_email"] = email
    config["beta_fingerprint"] = fingerprint
    save_json(CONFIG_FILE, config)
    def _post_server() -> None:
        try:
            requests.post(
                "https://syncbank.app/api/beta/enroll",
                json={"email": email, "fingerprint": fingerprint},
                timeout=5,
            )
        except Exception:
            pass
    threading.Thread(target=_post_server, daemon=True).start()
    return {"ok": True}


def beta_unenroll() -> dict[str, Any]:
    config = load_json(CONFIG_FILE) if CONFIG_FILE.exists() else {}
    config["beta_enrolled"] = False
    config.pop("beta_email", None)
    save_json(CONFIG_FILE, config)
    return {"ok": True}


def check_for_update() -> dict[str, Any]:
    manifest_url = _active_manifest_url()
    try:
        resp = requests.get(manifest_url, timeout=10)
        if resp.status_code in (403, 404):
            return {
                "ok": True,
                "current": APP_VERSION,
                "latest": APP_VERSION,
                "update_available": False,
                "beta_enrolled": _is_beta_enrolled(),
            }
        resp.raise_for_status()
        data = resp.json()
        latest = str(data.get("version", "")).strip()
        current = APP_VERSION
        return {
            "ok": True,
            "current": current,
            "latest": latest,
            "update_available": bool(latest and latest != current),
            "zip_url": str(data.get("zip_url", "")),
            "checksum": str(data.get("checksum", "")),
            "beta_enrolled": _is_beta_enrolled(),
        }
    except requests.RequestException as exc:
        return {"ok": False, "error": str(exc), "current": APP_VERSION, "beta_enrolled": _is_beta_enrolled()}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "current": APP_VERSION, "beta_enrolled": _is_beta_enrolled()}


def self_update(payload: dict[str, Any]) -> dict[str, Any]:
    import hashlib
    import shutil
    import threading
    import zipfile

    zip_url = str(payload.get("zip_url", "")).strip()
    checksum = str(payload.get("checksum", "")).strip()
    if not zip_url:
        raise ValueError("zip_url is required.")

    tmp_zip = Path("/tmp/syncbank-update.zip")
    resp = requests.get(zip_url, timeout=120, stream=True)
    resp.raise_for_status()
    with open(tmp_zip, "wb") as f:
        for chunk in resp.iter_content(8192):
            f.write(chunk)

    if checksum.startswith("sha256:"):
        expected = checksum[7:]
        actual = hashlib.sha256(tmp_zip.read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError("Checksum mismatch — download may be corrupted.")

    extract_dir = Path("/tmp/syncbank-update-extracted")
    shutil.rmtree(extract_dir, ignore_errors=True)
    with zipfile.ZipFile(tmp_zip) as zf:
        zf.extractall(extract_dir)

    extracted = sorted(extract_dir.iterdir())
    src = extracted[0] if extracted else extract_dir

    workspace = Path("/workspace")
    preserve = {"data", ".env", ".wrangler"}
    for item in src.iterdir():
        if item.name in preserve:
            continue
        dst = workspace / item.name
        if item.is_dir():
            shutil.copytree(item, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dst)

    # Regenerate compose from persisted config so updates migrate runtime
    # structure changes (e.g. wizard extra_hosts) for existing installs.
    try:
        subprocess.run(
            ["python", "-u", "app/setup_wizard.py", "--write-compose-only", "--no-browser"],
            cwd=str(workspace),
            check=True,
            timeout=120,
        )
    except Exception:
        # Keep update non-blocking: runtime can still start with bundled compose.
        pass

    # Clear beta enrollment when installing a stable release.
    zip_url = str(payload.get("zip_url", ""))
    if "-beta" not in zip_url:
        try:
            config = load_json(CONFIG_FILE) if CONFIG_FILE.exists() else {}
            config["beta_enrolled"] = False
            config.pop("beta_email", None)
            save_json(CONFIG_FILE, config)
        except Exception:
            pass

    def _restart() -> None:
        import time
        time.sleep(1)
        os._exit(0)

    threading.Thread(target=_restart, daemon=True).start()
    return {"ok": True}


# ─── Airtable + Notion API helpers ───────────────────────────────────

AIRTABLE_API = "https://api.airtable.com/v0"
AIRTABLE_FIELD_SPECS: list[dict[str, Any]] = [
    {
        "key": "airtable_field_title",
        "env": "AIRTABLE_FIELD_TITLE",
        "default": "Transaction",
        "label": "Transaction name",
        "required": True,
        "create_type": "singleLineText",
    },
    {
        "key": "airtable_field_amount",
        "env": "AIRTABLE_FIELD_AMOUNT",
        "default": "Amount",
        "label": "Amount",
        "required": True,
        "create_type": "number",
    },
    {
        "key": "airtable_field_date",
        "env": "AIRTABLE_FIELD_DATE",
        "default": "Date",
        "label": "Date",
        "required": True,
        "create_type": "date",
    },
    {
        "key": "airtable_field_account",
        "env": "AIRTABLE_FIELD_ACCOUNT",
        "default": "Account",
        "label": "Account",
        "required": False,
        "create_type": "singleLineText",
    },
    {
        "key": "airtable_field_currency",
        "env": "AIRTABLE_FIELD_CURRENCY",
        "default": "Currency",
        "label": "Currency",
        "required": False,
        "create_type": "singleLineText",
    },
    {
        "key": "airtable_field_payee",
        "env": "AIRTABLE_FIELD_PAYEE",
        "default": "Payee",
        "label": "Payee",
        "required": False,
        "create_type": "singleLineText",
    },
    {
        "key": "airtable_field_notes",
        "env": "AIRTABLE_FIELD_NOTES",
        "default": "Notes",
        "label": "Notes",
        "required": False,
        "create_type": "multilineText",
    },
    {
        "key": "airtable_field_status",
        "env": "AIRTABLE_FIELD_STATUS",
        "default": "Status",
        "label": "Status",
        "required": False,
        "create_type": "singleLineText",
    },
    {
        "key": "airtable_field_cleared",
        "env": "AIRTABLE_FIELD_CLEARED",
        "default": "Cleared",
        "label": "Cleared",
        "required": False,
        "create_type": "checkbox",
    },
    {
        "key": "airtable_field_entry_ref",
        "env": "AIRTABLE_FIELD_ENTRY_REF",
        "default": "Entry Reference",
        "label": "Entry Reference",
        "required": True,
        "create_type": "singleLineText",
    },
]


def _airtable_headers(api_key: str, *, include_json: bool = False) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    if include_json:
        headers["Content-Type"] = "application/json"
    return headers


def _airtable_error_message(resp: requests.Response, fallback: str) -> str:
    try:
        payload = resp.json()
    except Exception:
        return fallback
    error = payload.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or fallback)
    if isinstance(error, str) and error.strip():
        return error.strip()
    return fallback


def _airtable_request(
    method: str,
    url: str,
    api_key: str,
    *,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = 15,
) -> requests.Response:
    return requests.request(
        method,
        url,
        headers=_airtable_headers(api_key, include_json=payload is not None),
        params=params,
        json=payload,
        timeout=timeout,
    )


def _airtable_list_bases(api_key: str) -> list[dict[str, str]]:
    bases: list[dict[str, str]] = []
    offset: str | None = None
    while True:
        params = {"offset": offset} if offset else None
        resp = _airtable_request("GET", f"{AIRTABLE_API}/meta/bases", api_key, params=params, timeout=20)
        if resp.status_code == 401:
            raise ValueError("Invalid Airtable personal access token.")
        if resp.status_code == 403:
            raise ValueError("Token cannot list Airtable bases. Add schema.bases:read and confirm base access.")
        resp.raise_for_status()
        data = resp.json()
        for base in data.get("bases", []) or []:
            bases.append({
                "id": str(base.get("id", "")).strip(),
                "name": str(base.get("name", "")).strip() or "Untitled base",
                "permissionLevel": str(base.get("permissionLevel", "")).strip(),
            })
        offset = data.get("offset")
        if not offset:
            break
    bases.sort(key=lambda item: item["name"].lower())
    return bases


def _airtable_list_tables(api_key: str, base_id: str) -> list[dict[str, Any]]:
    resp = _airtable_request("GET", f"{AIRTABLE_API}/meta/bases/{base_id}/tables", api_key, timeout=20)
    if resp.status_code == 401:
        raise ValueError("Invalid Airtable personal access token.")
    if resp.status_code == 403:
        raise ValueError("Token cannot read this Airtable base. Add schema.bases:read and base access.")
    if resp.status_code == 404:
        raise ValueError("Airtable base not found. Check the selected base and token access.")
    resp.raise_for_status()
    data = resp.json()
    tables: list[dict[str, Any]] = []
    for table in data.get("tables", []) or []:
        table_fields = table.get("fields", []) or []
        tables.append({
            "id": str(table.get("id", "")).strip(),
            "name": str(table.get("name", "")).strip() or "Untitled table",
            "primaryFieldId": str(table.get("primaryFieldId", "")).strip(),
            "fields": copy.deepcopy(table_fields),
        })
    tables.sort(key=lambda item: item["name"].lower())
    return tables


def _airtable_requested_mapping(payload: dict[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for spec in AIRTABLE_FIELD_SPECS:
        raw = str(payload.get(spec["key"], "")).strip()
        mapping[spec["key"]] = raw or str(spec["default"])
    return mapping


def _airtable_find_table(tables: list[dict[str, Any]], table_id: str) -> dict[str, Any] | None:
    table_lookup = str(table_id or "").strip()
    if not table_lookup:
        return None
    table_lookup_lower = table_lookup.lower()
    for table in tables:
        if str(table.get("id", "")).strip() == table_lookup:
            return table
        if str(table.get("name", "")).strip().lower() == table_lookup_lower:
            return table
    return None


def _airtable_field_lookup(table: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    fields = table.get("fields", []) or []
    by_id = {
        str(field.get("id", "")).strip(): field
        for field in fields
        if str(field.get("id", "")).strip()
    }
    by_name = {
        str(field.get("name", "")).strip().lower(): field
        for field in fields
        if str(field.get("name", "")).strip()
    }
    return by_id, by_name


def _airtable_find_field(table: dict[str, Any], field_value: str) -> dict[str, Any] | None:
    lookup = str(field_value or "").strip()
    if not lookup:
        return None
    by_id, by_name = _airtable_field_lookup(table)
    return by_id.get(lookup) or by_name.get(lookup.lower())


def _airtable_primary_field(table: dict[str, Any]) -> dict[str, Any] | None:
    primary_id = str(table.get("primaryFieldId", "")).strip()
    if not primary_id:
        return None
    by_id, _ = _airtable_field_lookup(table)
    return by_id.get(primary_id)


def _airtable_can_auto_create(field_value: str) -> bool:
    lookup = str(field_value or "").strip()
    if not lookup:
        return False
    return not re.fullmatch(r"fld[a-zA-Z0-9]+", lookup)


def _airtable_field_is_readonly(field: dict[str, Any] | None) -> bool:
    if not isinstance(field, dict):
        return False
    return str(field.get("type", "")).strip() in _AIRTABLE_READONLY_FIELD_TYPES


_AIRTABLE_FIELD_DEFAULT_OPTIONS: dict[str, Any] = {
    "number": {"precision": 8},
    "date": {"dateFormat": {"name": "iso"}},
    "checkbox": {"icon": "check", "color": "greenBright"},
}

_AIRTABLE_READONLY_FIELD_TYPES = {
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

_AIRTABLE_CONFIG_KEY_TO_ENV = {
    "airtable_access_token": "AIRTABLE_ACCESS_TOKEN",
    "airtable_base_id": "AIRTABLE_BASE_ID",
    "airtable_table_id": "AIRTABLE_TABLE_ID",
    "airtable_field_title": "AIRTABLE_FIELD_TITLE",
    "airtable_field_amount": "AIRTABLE_FIELD_AMOUNT",
    "airtable_field_date": "AIRTABLE_FIELD_DATE",
    "airtable_field_account": "AIRTABLE_FIELD_ACCOUNT",
    "airtable_field_currency": "AIRTABLE_FIELD_CURRENCY",
    "airtable_field_payee": "AIRTABLE_FIELD_PAYEE",
    "airtable_field_notes": "AIRTABLE_FIELD_NOTES",
    "airtable_field_status": "AIRTABLE_FIELD_STATUS",
    "airtable_field_cleared": "AIRTABLE_FIELD_CLEARED",
    "airtable_field_entry_ref": "AIRTABLE_FIELD_ENTRY_REF",
}


def _airtable_create_field(
    api_key: str,
    base_id: str,
    table_id: str,
    *,
    field_name: str,
    field_type: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": field_name,
        "type": field_type,
        "description": "Created by SyncBank",
    }
    if field_type in _AIRTABLE_FIELD_DEFAULT_OPTIONS:
        payload["options"] = _AIRTABLE_FIELD_DEFAULT_OPTIONS[field_type]
    resp = _airtable_request(
        "POST",
        f"{AIRTABLE_API}/meta/bases/{base_id}/tables/{table_id}/fields",
        api_key,
        payload=payload,
        timeout=20,
    )
    if resp.status_code == 401:
        raise ValueError("Invalid Airtable personal access token.")
    if resp.status_code == 403:
        raise ValueError(
            f"Couldn't create Airtable field '{field_name}'. Add schema.bases:write to the token, then retry."
        )
    if resp.status_code == 404:
        raise ValueError(f"Couldn't create Airtable field '{field_name}' because the selected table was not found.")
    if resp.status_code >= 400:
        raise ValueError(_airtable_error_message(resp, f"Couldn't create Airtable field '{field_name}'."))
    return resp.json()


def airtable_list_bases(payload: dict[str, Any]) -> dict[str, Any]:
    api_key = str(payload.get("airtable_access_token", "")).strip()
    if not api_key:
        raise ValueError("Airtable personal access token is required.")
    return {"ok": True, "bases": _airtable_list_bases(api_key)}


def airtable_list_tables(payload: dict[str, Any]) -> dict[str, Any]:
    api_key = str(payload.get("airtable_access_token", "")).strip()
    base_id = str(payload.get("airtable_base_id", "")).strip()
    if not api_key:
        raise ValueError("Airtable personal access token is required.")
    if not base_id:
        raise ValueError("Airtable Base ID is required.")
    tables = _airtable_list_tables(api_key, base_id)
    return {
        "ok": True,
        "tables": [
            {
                "id": table["id"],
                "name": table["name"],
                "primaryFieldId": table.get("primaryFieldId", ""),
            }
            for table in tables
        ],
    }


def airtable_validate(payload: dict[str, Any]) -> dict[str, Any]:
    api_key = str(payload.get("airtable_access_token", "")).strip()
    base_id = str(payload.get("airtable_base_id", "")).strip()
    table_id = str(payload.get("airtable_table_id", "")).strip()
    create_missing_defaults = bool(payload.get("create_missing_defaults", False))
    if not api_key:
        raise ValueError("Airtable personal access token is required.")
    if not base_id:
        raise ValueError("Airtable Base ID is required.")
    if not table_id:
        raise ValueError("Airtable Table ID is required.")

    bases = _airtable_list_bases(api_key)
    base = next((item for item in bases if item["id"] == base_id), None)
    tables = _airtable_list_tables(api_key, base_id)
    table = _airtable_find_table(tables, table_id)
    if not table:
        raise ValueError("Airtable table not found. Choose it from Browse tables or check token access.")

    requested_mapping = _airtable_requested_mapping(payload)
    resolved_mapping = dict(requested_mapping)
    created_fields: list[dict[str, str]] = []
    warnings: list[str] = []
    readonly_invalid_keys: set[str] = set()

    # Auto-configure rule: use primary field only as initial default.
    # Never override an explicit user mapping.
    primary_field = _airtable_primary_field(table)
    if primary_field and not _airtable_field_is_readonly(primary_field):
        primary_name = str(primary_field.get("name", "")).strip()
        if primary_name:
            requested_title_raw = str(requested_mapping.get("airtable_field_title", "")).strip()
            requested_title = requested_title_raw.lower()
            auto_candidates = {"", "transaction", "transaction name"}
            if requested_title in auto_candidates:
                resolved_mapping["airtable_field_title"] = primary_name
                if requested_title not in {"", primary_name.lower()}:
                    warning = f"Transaction name uses primary field '{primary_name}'."
                    if warning not in warnings:
                        warnings.append(warning)

    for spec in AIRTABLE_FIELD_SPECS:
        requested_value = str(requested_mapping.get(spec["key"], "")).strip()
        if not requested_value:
            continue
        matched = _airtable_find_field(table, requested_value)
        if matched:
            matched_type = str(matched.get("type", "")).strip()
            if matched_type in _AIRTABLE_READONLY_FIELD_TYPES:
                fallback_field = _airtable_find_field(table, str(spec["label"]))
                if fallback_field and not _airtable_field_is_readonly(fallback_field):
                    fallback_name = str(fallback_field.get("name", spec["label"])).strip()
                    resolved_mapping[spec["key"]] = fallback_name
                    warning = (
                        f"{spec['label']} field '{str(matched.get('name', requested_value)).strip()}' "
                        f"is read-only ({matched_type}). Using writable field '{fallback_name}' instead."
                    )
                    if warning not in warnings:
                        warnings.append(warning)
                    continue

                if create_missing_defaults:
                    try:
                        created = _airtable_create_field(
                            api_key,
                            base_id,
                            str(table.get("id", "")).strip(),
                            field_name=str(spec["label"]),
                            field_type=str(spec["create_type"]),
                        )
                        table_fields = table.setdefault("fields", [])
                        table_fields.append(created)
                        created_name = str(created.get("name", spec["label"])).strip()
                        created_fields.append({
                            "key": str(spec["key"]),
                            "label": str(spec["label"]),
                            "name": created_name,
                        })
                        resolved_mapping[spec["key"]] = created_name
                        warning = (
                            f"{spec['label']} field '{str(matched.get('name', requested_value)).strip()}' "
                            f"is read-only ({matched_type}). Created writable field '{created_name}' instead."
                        )
                        if warning not in warnings:
                            warnings.append(warning)
                        continue
                    except ValueError as exc:
                        warnings.append(str(exc))

                warning = f"{spec['label']} field '{str(matched.get('name', requested_value)).strip()}' is read-only ({matched_type})."
                if warning not in warnings:
                    warnings.append(warning)
                if bool(spec["required"]):
                    readonly_invalid_keys.add(str(spec["key"]))
                    continue
                resolved_mapping[spec["key"]] = ""
                continue
            if not re.fullmatch(r"fld[a-zA-Z0-9]+", requested_value):
                resolved_mapping[spec["key"]] = str(matched.get("name", requested_value)).strip()
            continue
        if create_missing_defaults and _airtable_can_auto_create(requested_value):
            try:
                created = _airtable_create_field(
                    api_key,
                    base_id,
                    str(table.get("id", "")).strip(),
                    field_name=requested_value,
                    field_type=str(spec["create_type"]),
                )
                table_fields = table.setdefault("fields", [])
                table_fields.append(created)
                created_fields.append({
                    "key": str(spec["key"]),
                    "label": str(spec["label"]),
                    "name": str(created.get("name", requested_value)).strip(),
                })
            except ValueError as exc:
                warnings.append(str(exc))

    schema: list[dict[str, str]] = []
    missing_fields: list[dict[str, str]] = []
    missing_required_fields: list[dict[str, str]] = []
    for field in table.get("fields", []) or []:
        schema.append({
            "name": str(field.get("name", "")).strip(),
            "type": str(field.get("type", "")).strip() or "unknown",
            "id": str(field.get("id", "")).strip(),
        })
    schema.sort(key=lambda item: item["name"].lower())

    for spec in AIRTABLE_FIELD_SPECS:
        current_value = str(resolved_mapping.get(spec["key"], "")).strip()
        if str(spec["key"]) in readonly_invalid_keys:
            missing_entry = {
                "key": str(spec["key"]),
                "label": str(spec["label"]),
                "value": current_value,
            }
            missing_fields.append(missing_entry)
            if bool(spec["required"]):
                missing_required_fields.append(missing_entry)
            continue
        matched = _airtable_find_field(table, current_value) if current_value else None
        if matched:
            continue
        missing_entry = {
            "key": str(spec["key"]),
            "label": str(spec["label"]),
            "value": current_value,
        }
        missing_fields.append(missing_entry)
        if bool(spec["required"]):
            missing_required_fields.append(missing_entry)

    return {
        "ok": True,
        "base_title": (base or {}).get("name", "") if isinstance(base, dict) else "",
        "table_title": str(table.get("name", "")).strip(),
        "schema": schema,
        "mapping": resolved_mapping,
        "created_fields": created_fields,
        "missing_fields": missing_fields,
        "missing_required_fields": missing_required_fields,
        "all_required_fields_ok": len(missing_required_fields) == 0,
        "warnings": warnings,
    }


# ─── Notion API helpers ──────────────────────────────────────────────

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
_NOTION_DATABASE_SEARCH_CACHE: dict[str, dict[str, Any]] = {}
_NOTION_DATABASE_SEARCH_CACHE_TTL_SECONDS = 180

def _get_required_notion_properties() -> dict[str, str]:
    """Build the expected property name→type map from env vars, mirroring sync.py.

    Each property name can be overridden via NOTION_PROP_* env vars so that
    validation works against the user's actual database column names.
    Properties whose env var is set to an empty string are disabled and skipped.
    """
    account_type = os.environ.get("NOTION_PROP_ACCOUNT_TYPE", "select").lower()
    if account_type not in ("rich_text", "select", "relation"):
        account_type = "select"

    candidates: list[tuple[str, str, str]] = [
        # (env_var, default_name, expected_type)
        ("NOTION_PROP_TITLE",      "Transaction",     "title"),
        ("NOTION_PROP_EXTERNAL_ID","",                "rich_text"),
        ("NOTION_PROP_DATE",       "Date",            "date"),
        ("NOTION_PROP_AMOUNT",     "Amount",          "number"),
        ("NOTION_PROP_CURRENCY",   "Currency",        "select"),
        ("NOTION_PROP_PAYEE",      "",                "rich_text"),
        ("NOTION_PROP_NOTES",      "Notes",           "rich_text"),
        ("NOTION_PROP_STATUS",     "",                "select"),
        ("NOTION_PROP_ACCOUNT",    "Account",         account_type),
        ("NOTION_PROP_CLEARED",    "",                "checkbox"),
        ("NOTION_PROP_ENTRY_REF",  "Transaction-ID",  "rich_text"),
    ]

    result: dict[str, str] = {}
    for env_var, default_name, expected_type in candidates:
        name = os.environ.get(env_var, default_name)
        if name:  # skip disabled (empty string) properties
            result[name] = expected_type
    return result


def _notion_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def notion_validate(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate Notion API key + database ID by fetching the database object."""
    api_key = str(payload.get("notion_api_key", "")).strip()
    database_id = str(payload.get("notion_database_id", "")).strip()
    if not api_key:
        raise ValueError("Notion API key is required.")
    if not database_id:
        raise ValueError("Notion Database ID is required.")

    resp = requests.get(
        f"{NOTION_API}/databases/{database_id}",
        headers=_notion_headers(api_key),
        timeout=15,
    )
    if resp.status_code == 401:
        raise ValueError("Invalid Notion API key. Make sure the integration token is correct.")
    if resp.status_code == 404:
        raise ValueError("Database not found. Share the database with your Notion integration first.")
    resp.raise_for_status()
    db = resp.json()

    # Extract property schema
    properties = db.get("properties", {})
    schema: list[dict[str, str]] = []
    for name, prop in properties.items():
        schema.append({
            "name": name,
            "type": prop.get("type", "unknown"),
            "id": prop.get("id", ""),
        })
    schema.sort(key=lambda p: p["name"].lower())

    # Check which required properties are present / missing
    required = _get_required_notion_properties()
    mapping_status: list[dict[str, Any]] = []
    for req_name, req_type in required.items():
        found = properties.get(req_name)
        if found:
            actual_type = found.get("type", "")
            # Account property accepts rich_text, select, or relation
            account_prop_name = os.environ.get("NOTION_PROP_ACCOUNT", "Account")
            ok = actual_type == req_type or (req_name == account_prop_name and actual_type in ("rich_text", "select", "relation"))
            mapping_status.append({
                "name": req_name,
                "expected_type": req_type,
                "actual_type": actual_type,
                "present": True,
                "ok": ok,
            })
        else:
            mapping_status.append({
                "name": req_name,
                "expected_type": req_type,
                "actual_type": "",
                "present": False,
                "ok": False,
            })

    # Include the current configured mapping so the UI can pre-populate dropdowns
    _mapping_keys = [
        "NOTION_PROP_TITLE", "NOTION_PROP_EXTERNAL_ID", "NOTION_PROP_DATE",
        "NOTION_PROP_AMOUNT", "NOTION_PROP_CURRENCY", "NOTION_PROP_PAYEE",
        "NOTION_PROP_NOTES", "NOTION_PROP_STATUS", "NOTION_PROP_ACCOUNT",
        "NOTION_PROP_ACCOUNT_TYPE", "NOTION_PROP_CLEARED", "NOTION_PROP_ENTRY_REF",
    ]
    current_mapping = {k: os.environ.get(k, "") for k in _mapping_keys}
    current_bank_accounts_db_id = str(os.environ.get("NOTION_BANK_ACCOUNTS_DB_ID", "")).strip()
    try:
        current_bank_account_map = json.loads(os.environ.get("NOTION_BANK_ACCOUNT_MAP", "{}"))
        if not isinstance(current_bank_account_map, dict):
            current_bank_account_map = {}
    except json.JSONDecodeError:
        current_bank_account_map = {}

    return {
        "ok": True,
        "database_title": _extract_title(db),
        "database_url": db.get("url", ""),
        "schema": schema,
        "mapping_status": mapping_status,
        "all_properties_ok": all(m["ok"] for m in mapping_status),
        "current_mapping": current_mapping,
        "current_bank_accounts_db_id": current_bank_accounts_db_id,
        "current_bank_account_map": current_bank_account_map,
    }


_NOTION_MAPPING_KEYS = frozenset({
    "NOTION_PROP_TITLE", "NOTION_PROP_EXTERNAL_ID", "NOTION_PROP_DATE",
    "NOTION_PROP_AMOUNT", "NOTION_PROP_CURRENCY", "NOTION_PROP_PAYEE",
    "NOTION_PROP_NOTES", "NOTION_PROP_STATUS", "NOTION_PROP_ACCOUNT",
    "NOTION_PROP_ACCOUNT_TYPE", "NOTION_PROP_CLEARED", "NOTION_PROP_ENTRY_REF",
    "NOTION_NOTES_FROM", "NOTION_BANK_ACCOUNTS_DB_ID", "NOTION_BANK_ACCOUNT_MAP",
})


def _yaml_val(value: str) -> str:
    """Return a safely-quoted YAML scalar for an environment variable value.
    Uses single-quote notation when the value contains double quotes (e.g. JSON),
    escaping any internal single quotes by doubling them.
    Otherwise wraps in double quotes.
    """
    if '"' in value:
        return "'" + value.replace("'", "''") + "'"
    return '"' + value + '"'


def _update_compose_notion_props(mapping: dict[str, str]) -> list[str]:
    """Rewrite NOTION_PROP_* lines in docker-compose files. Returns list of changed filenames.
    Keys already present in a block are updated in-place; keys missing from a block are
    inserted at the end of THAT block — so all service blocks stay perfectly in sync.
    """
    prop_re = re.compile(r'^(\s*)(NOTION_PROP_\w+|NOTION_NOTES_FROM|NOTION_BANK_\w+):(.*)')
    updated: list[str] = []
    for compose_path in (LOCAL_COMPOSE_FILE, LEGACY_COMPOSE_FILE):
        if not compose_path.exists():
            continue
        lines = compose_path.read_text().splitlines(keepends=True)
        changed = False

        # First pass: collect block boundaries and per-block key sets
        # A "block" = a contiguous run of NOTION_PROP_* lines
        # Each entry: {"start": int, "end": int, "keys": set, "indent": str}
        blocks: list[dict] = []
        current_block: dict | None = None

        for i, line in enumerate(lines):
            m = prop_re.match(line)
            if m:
                indent, key = m.group(1), m.group(2)
                if current_block is None:
                    current_block = {"start": i, "end": i, "keys": set(), "indent": indent}
                current_block["end"] = i
                current_block["keys"].add(key)
            else:
                if current_block is not None:
                    blocks.append(current_block)
                    current_block = None
        if current_block is not None:
            blocks.append(current_block)

        # Second pass: build new_lines, updating in-place and inserting per-block
        new_lines: list[str] = list(lines)
        offset = 0  # tracks cumulative insertions to keep indices accurate

        for block in blocks:
            block_keys = block["keys"]
            indent = block["indent"]

            # Update existing lines in this block
            for i in range(block["start"], block["end"] + 1):
                ni = i + offset
                m = prop_re.match(new_lines[ni])
                if m and m.group(2) in mapping:
                    key = m.group(2)
                    new_line = f'{indent}{key}: {_yaml_val(mapping[key])}\n'
                    if new_line != new_lines[ni]:
                        new_lines[ni] = new_line
                        changed = True

            # Insert keys missing from this block, right after its last line
            missing_in_block = sorted(k for k in mapping if k not in block_keys)
            if missing_in_block:
                insert_at = block["end"] + 1 + offset
                for j, k in enumerate(missing_in_block):
                    new_lines.insert(insert_at + j, f'{indent}{k}: {_yaml_val(mapping[k])}\n')
                offset += len(missing_in_block)
                changed = True

        if changed:
            compose_path.write_text("".join(new_lines))
            updated.append(compose_path.name)
    return updated


def _update_env_files_notion_props(mapping: dict[str, str]) -> list[str]:
    """Update NOTION_PROP_* in all .env.bank-* (or .env) files. Returns list of updated filenames."""
    env_re = re.compile(r'^(NOTION_PROP_\w+|NOTION_NOTES_FROM|NOTION_BANK_\w+)=')
    env_files = sorted(ROOT_DIR.glob(".env.bank-*"))
    if not env_files:
        single = ROOT_DIR / ".env"
        if single.exists():
            env_files = [single]
    updated: list[str] = []
    for env_path in env_files:
        lines = env_path.read_text().splitlines(keepends=True)
        new_lines: list[str] = []
        changed = False
        written_keys: set[str] = set()
        last_notion_idx = -1

        for line in lines:
            m = env_re.match(line)
            if m:
                key = m.group(1)
                last_notion_idx = len(new_lines)
                if key in mapping:
                    new_line = f'{key}={quote_env(mapping[key])}\n'
                    written_keys.add(key)
                    if new_line != line:
                        changed = True
                        line = new_line
            new_lines.append(line)

        # Insert missing keys
        missing = sorted(k for k in mapping if k not in written_keys)
        if missing:
            insert_at = (last_notion_idx + 1) if last_notion_idx >= 0 else len(new_lines)
            for j, k in enumerate(missing):
                new_lines.insert(insert_at + j, f'{k}={quote_env(mapping[k])}\n')
            changed = True

        if changed:
            env_path.write_text("".join(new_lines))
            updated.append(env_path.name)
    return updated


def _update_compose_airtable_props(mapping: dict[str, str]) -> list[str]:
    prop_re = re.compile(
        r'^(\s*)(AIRTABLE_ACCESS_TOKEN|AIRTABLE_BASE_ID|AIRTABLE_TABLE_ID|AIRTABLE_FIELD_\w+):(.*)'
    )
    updated: list[str] = []
    for compose_path in (LOCAL_COMPOSE_FILE, LEGACY_COMPOSE_FILE):
        if not compose_path.exists():
            continue
        lines = compose_path.read_text().splitlines(keepends=True)
        changed = False

        new_lines: list[str] = []
        in_env_block = False
        env_indent = ""
        block_keys: set[str] = set()

        def flush_missing_keys() -> None:
            nonlocal changed, block_keys, env_indent
            missing = [key for key in mapping if key not in block_keys]
            if not missing or not env_indent:
                return
            for key in missing:
                new_lines.append(f"{env_indent}{key}: {_yaml_val(mapping[key])}\n")
            changed = True
            block_keys = set()

        for line in lines:
            env_match = re.match(r"^(\s*)environment:\s*$", line)
            prop_match = prop_re.match(line)
            if env_match:
                if in_env_block:
                    flush_missing_keys()
                in_env_block = True
                env_indent = env_match.group(1) + "  "
                block_keys = set()
                new_lines.append(line)
                continue
            if in_env_block and prop_match:
                indent, key = prop_match.group(1), prop_match.group(2)
                block_keys.add(key)
                if key in mapping:
                    new_line = f"{indent}{key}: {_yaml_val(mapping[key])}\n"
                    if new_line != line:
                        line = new_line
                        changed = True
                new_lines.append(line)
                continue
            if in_env_block and re.match(r"^\s*[A-Za-z0-9_-]+:\s*$", line):
                flush_missing_keys()
                in_env_block = False
                env_indent = ""
            new_lines.append(line)

        if in_env_block:
            flush_missing_keys()

        if changed:
            compose_path.write_text("".join(new_lines))
            updated.append(compose_path.name)
    return updated


def _update_env_files_airtable_props(mapping: dict[str, str]) -> list[str]:
    env_re = re.compile(r'^(AIRTABLE_ACCESS_TOKEN|AIRTABLE_BASE_ID|AIRTABLE_TABLE_ID|AIRTABLE_FIELD_\w+)=')
    env_files = sorted(ROOT_DIR.glob(".env.bank-*"))
    if not env_files:
        single = ROOT_DIR / ".env"
        if single.exists():
            env_files = [single]
    updated: list[str] = []
    for env_path in env_files:
        lines = env_path.read_text().splitlines(keepends=True)
        new_lines: list[str] = []
        changed = False
        written_keys: set[str] = set()
        last_airtable_idx = -1

        for line in lines:
            m = env_re.match(line)
            if m:
                key = m.group(1)
                last_airtable_idx = len(new_lines)
                if key in mapping:
                    new_line = f'{key}={quote_env(mapping[key])}\n'
                    written_keys.add(key)
                    if new_line != line:
                        changed = True
                        line = new_line
            new_lines.append(line)

        missing = [key for key in mapping if key not in written_keys]
        if missing:
            insert_at = (last_airtable_idx + 1) if last_airtable_idx >= 0 else len(new_lines)
            for offset, key in enumerate(missing):
                new_lines.insert(insert_at + offset, f'{key}={quote_env(mapping[key])}\n')
            changed = True

        if changed:
            env_path.write_text("".join(new_lines))
            updated.append(env_path.name)
    return updated


def airtable_save_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    validated = airtable_validate(payload)
    mapping = validated.get("mapping", {})
    if not isinstance(mapping, dict):
        raise ValueError("Resolved Airtable mapping is missing.")
    if validated.get("missing_required_fields"):
        raise ValueError("Airtable mapping is incomplete.")

    clean: dict[str, str] = {}
    for key in _AIRTABLE_CONFIG_KEY_TO_ENV:
        value = payload.get(key, mapping.get(key, ""))
        clean[key] = str(value or "").strip()
    for key, value in mapping.items():
        if key in clean:
            clean[key] = str(value or "").strip()

    env_mapping = {
        env_key: clean.get(config_key, "")
        for config_key, env_key in _AIRTABLE_CONFIG_KEY_TO_ENV.items()
    }

    for env_key, env_value in env_mapping.items():
        os.environ[env_key] = env_value

    ui_draft = load_ui_draft()
    if not isinstance(ui_draft, dict):
        ui_draft = {}
    ui_draft.update(clean)
    save_ui_draft(ui_draft)

    saved = load_saved_setup(ROOT_DIR) or {"common_config": {}, "banks": []}
    common = recover_common_config(saved.get("common_config", {}) if isinstance(saved, dict) else {})
    for key, value in clean.items():
        common[key] = value
    save_saved_config({
        "common_config": common,
        "banks": (saved.get("banks", []) if isinstance(saved, dict) else []),
    })

    updated_files = _update_compose_airtable_props(env_mapping)
    updated_files.extend(_update_env_files_airtable_props(env_mapping))

    return {
        "ok": True,
        "base_title": validated.get("base_title", ""),
        "table_title": validated.get("table_title", ""),
        "schema": validated.get("schema", []),
        "mapping": mapping,
        "created_fields": validated.get("created_fields", []),
        "missing_fields": validated.get("missing_fields", []),
        "missing_required_fields": validated.get("missing_required_fields", []),
        "all_required_fields_ok": validated.get("all_required_fields_ok", False),
        "warnings": validated.get("warnings", []),
        "updated_files": updated_files,
    }


def notion_save_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist NOTION_PROP_* mapping to ALL config files: docker-compose + .env.bank-*."""
    mapping = payload.get("mapping", {})
    if not isinstance(mapping, dict):
        raise ValueError("mapping must be an object.")
    # Sanitise: only known keys, string values
    clean: dict[str, str] = {
        k: str(v) for k, v in mapping.items() if k in _NOTION_MAPPING_KEYS
    }
    # Update runtime env so the wizard validator sees new values immediately
    for k, v in clean.items():
        os.environ[k] = v
    # Persist to ALL config files
    updated_files = _update_compose_notion_props(clean)
    updated_files.extend(_update_env_files_notion_props(clean))
    return {"ok": True, "updated_files": updated_files}


def notion_bank_account_pages(payload: dict[str, Any]) -> dict[str, Any]:
    """Query all pages from the Bank Accounts database and return their titles."""
    api_key = str(payload.get("notion_api_key", "")).strip()
    db_id = str(payload.get("bank_accounts_db_id", "")).strip()
    if not api_key:
        raise ValueError("Notion API key is required.")
    if not db_id:
        raise ValueError("Bank Accounts Database ID is required.")

    headers = _notion_headers(api_key)
    pages: list[dict[str, str]] = []
    start_cursor: str | None = None

    while True:
        body: dict[str, Any] = {"page_size": 100}
        if start_cursor:
            body["start_cursor"] = start_cursor
        resp = requests.post(
            f"{NOTION_API}/databases/{db_id}/query",
            headers=headers, json=body, timeout=15,
        )
        if resp.status_code == 401:
            raise ValueError("Invalid Notion API key.")
        if resp.status_code == 404:
            raise ValueError("Bank Accounts database not found. Share it with your integration first.")
        resp.raise_for_status()
        data = resp.json()
        for item in data.get("results", []):
            pages.append({
                "id": item.get("id", ""),
                "title": _extract_page_title(item),
            })
        if not data.get("has_more"):
            break
        start_cursor = data.get("next_cursor")

    return {"ok": True, "pages": pages}


def notion_save_bank_account_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    """Save Bank Accounts relation mapping to env/compose files."""
    db_id = str(payload.get("bank_accounts_db_id", "")).strip()
    account_map = payload.get("bank_account_map", {})

    extra_env = {
        "NOTION_BANK_ACCOUNTS_DB_ID": db_id,
        "NOTION_BANK_ACCOUNT_MAP": json.dumps(account_map, ensure_ascii=False),
        "NOTION_PROP_ACCOUNT_TYPE": "relation",
    }

    # Update compose files
    updated_files = _update_compose_notion_props(extra_env)
    updated_files.extend(_update_env_files_notion_props(extra_env))

    # Also set in current process env so the wizard reflects changes
    for k, v in extra_env.items():
        os.environ[k] = v

    return {"ok": True, "updated_files": updated_files}


def notion_search_databases(payload: dict[str, Any]) -> dict[str, Any]:
    """List databases the integration can access (for picking a template)."""
    api_key = str(payload.get("notion_api_key", "")).strip()
    if not api_key:
        raise ValueError("Notion API key is required.")
    now_ts = time.time()
    cached = _NOTION_DATABASE_SEARCH_CACHE.get(api_key)
    if cached and (now_ts - float(cached.get("ts", 0.0))) < _NOTION_DATABASE_SEARCH_CACHE_TTL_SECONDS:
        return {"ok": True, "databases": list(cached.get("databases", [])), "cached": True}
    databases: list[dict[str, str]] = []
    start_cursor: str | None = None

    while True:
        body: dict[str, Any] = {
            "filter": {"value": "database", "property": "object"},
            "page_size": 100,
        }
        if start_cursor:
            body["start_cursor"] = start_cursor

        resp = requests.post(
            f"{NOTION_API}/search",
            headers=_notion_headers(api_key),
            json=body,
            timeout=15,
        )
        if resp.status_code == 401:
            raise ValueError("Invalid Notion API key.")
        resp.raise_for_status()

        data = resp.json()
        for item in data.get("results", []):
            databases.append({
                "id": item.get("id", ""),
                "title": _extract_title(item),
                "url": item.get("url", ""),
            })

        if not data.get("has_more"):
            break
        start_cursor = data.get("next_cursor")

    _NOTION_DATABASE_SEARCH_CACHE[api_key] = {
        "ts": now_ts,
        "databases": list(databases),
    }
    return {"ok": True, "databases": databases}


def notion_duplicate_template(payload: dict[str, Any]) -> dict[str, Any]:
    """Duplicate a template database by creating a new DB with the same properties."""
    api_key = str(payload.get("notion_api_key", "")).strip()
    template_id = str(payload.get("template_database_id", "")).strip()
    new_title = str(payload.get("new_title", "SyncBank Transactions")).strip()
    if not api_key:
        raise ValueError("Notion API key is required.")
    if not template_id:
        raise ValueError("Template database ID is required.")

    # Fetch template schema
    resp = requests.get(
        f"{NOTION_API}/databases/{template_id}",
        headers=_notion_headers(api_key),
        timeout=15,
    )
    if resp.status_code == 401:
        raise ValueError("Invalid Notion API key.")
    if resp.status_code == 404:
        raise ValueError("Template database not found.")
    resp.raise_for_status()
    template_db = resp.json()

    # Get parent — we create the new DB in the same parent page
    parent = template_db.get("parent", {})

    # Build property definitions for the new database
    # We replicate properties, but Notion API only allows creating some types
    new_properties: dict[str, Any] = {}
    for name, prop in template_db.get("properties", {}).items():
        prop_type = prop.get("type", "")
        if prop_type == "title":
            new_properties[name] = {"title": {}}
        elif prop_type == "rich_text":
            new_properties[name] = {"rich_text": {}}
        elif prop_type == "number":
            fmt = prop.get("number", {}).get("format", "number")
            new_properties[name] = {"number": {"format": fmt}}
        elif prop_type == "select":
            options = [{"name": o["name"], "color": o.get("color", "default")} for o in prop.get("select", {}).get("options", [])]
            new_properties[name] = {"select": {"options": options}}
        elif prop_type == "multi_select":
            options = [{"name": o["name"], "color": o.get("color", "default")} for o in prop.get("multi_select", {}).get("options", [])]
            new_properties[name] = {"multi_select": {"options": options}}
        elif prop_type == "date":
            new_properties[name] = {"date": {}}
        elif prop_type == "checkbox":
            new_properties[name] = {"checkbox": {}}
        elif prop_type == "url":
            new_properties[name] = {"url": {}}
        elif prop_type == "email":
            new_properties[name] = {"email": {}}
        elif prop_type == "phone_number":
            new_properties[name] = {"phone_number": {}}
        # Skip formula, rollup, relation, created_time, etc. — those can't be trivially duplicated

    create_payload: dict[str, Any] = {
        "parent": parent,
        "title": [{"type": "text", "text": {"content": new_title}}],
        "properties": new_properties,
    }

    resp = requests.post(
        f"{NOTION_API}/databases",
        headers=_notion_headers(api_key),
        json=create_payload,
        timeout=15,
    )
    if resp.status_code == 400:
        error_msg = resp.json().get("message", "Failed to create database.")
        raise ValueError(f"Notion error: {error_msg}")
    resp.raise_for_status()
    new_db = resp.json()

    return {
        "ok": True,
        "database_id": new_db.get("id", ""),
        "database_title": _extract_title(new_db),
        "database_url": new_db.get("url", ""),
    }


def notion_create_template(payload: dict[str, Any]) -> dict[str, Any]:
    """Create a fresh database with all the required SyncBank properties."""
    api_key = str(payload.get("notion_api_key", "")).strip()
    parent_page_id = str(payload.get("parent_page_id", "")).strip()
    new_title = str(payload.get("title", "SyncBank Transactions")).strip()
    account_type = str(payload.get("account_type", "select")).strip().lower()
    if account_type not in ("rich_text", "select"):
        account_type = "select"
    if not api_key:
        raise ValueError("Notion API key is required.")
    if not parent_page_id:
        raise ValueError("Parent page ID is required (the page where the new database will live).")

    properties: dict[str, Any] = {
        "Transaction": {"title": {}},
        "Date": {"date": {}},
        "Amount": {"number": {"format": "number"}},
        "Currency": {"select": {"options": []}},
        "Notes": {"rich_text": {}},
        "Transaction-ID": {"rich_text": {}},
    }
    if account_type == "select":
        properties["Account"] = {"select": {"options": []}}
    else:
        properties["Account"] = {"rich_text": {}}

    resp = requests.post(
        f"{NOTION_API}/databases",
        headers=_notion_headers(api_key),
        json={
            "parent": {"type": "page_id", "page_id": parent_page_id},
            "title": [{"type": "text", "text": {"content": new_title}}],
            "properties": properties,
        },
        timeout=15,
    )
    if resp.status_code == 400:
        error_msg = resp.json().get("message", "Failed to create database.")
        raise ValueError(f"Notion error: {error_msg}")
    if resp.status_code == 401:
        raise ValueError("Invalid Notion API key.")
    resp.raise_for_status()
    new_db = resp.json()

    return {
        "ok": True,
        "database_id": new_db.get("id", ""),
        "database_title": _extract_title(new_db),
        "database_url": new_db.get("url", ""),
    }


def _extract_title(db: dict[str, Any]) -> str:
    title_parts = db.get("title", [])
    if isinstance(title_parts, list):
        return "".join(t.get("plain_text", "") for t in title_parts).strip() or "Untitled"
    return "Untitled"


def _extract_page_title(page: dict[str, Any]) -> str:
    """Extract the title from a Notion page object (looks in properties for a title-type prop)."""
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            parts = prop.get("title", [])
            if isinstance(parts, list):
                return "".join(t.get("plain_text", "") for t in parts).strip() or "Untitled"
    return "Untitled"


# ─── Google Sheets helpers ───────────────────────────────────────────

def sheets_status() -> dict[str, Any]:
    """Return current Google Sheets config status (uses the stored Google OAuth token)."""
    from gmail_auth import load_google_oauth_token
    token_data = load_google_oauth_token(GOOGLE_TOKEN_FILE)
    email = str((token_data or {}).get("email", "")).strip()
    connected = bool(token_data and email)
    draft = load_json(DRAFT_FILE) or {}
    common = draft.get("common_config", {})
    spreadsheet_id = common.get("sheets_spreadsheet_id", "")
    return {
        "connected": connected,
        "email": email,
        "spreadsheet_id": spreadsheet_id,
    }


def open_folder_in_os(payload: dict[str, Any]) -> dict[str, Any]:
    folder_raw = str(payload.get("folder", "")).strip()
    if not folder_raw:
        return {"ok": False, "error": "Folder path is required."}

    folder = Path(folder_raw).expanduser()
    try:
        if folder.exists() and folder.is_file():
            folder = folder.parent
        folder.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return {"ok": False, "error": f"Cannot access folder: {exc}"}

    helper_bases = [
        "http://host.docker.internal:3041",
        "http://gateway.docker.internal:3041",
    ]
    for helper_base in helper_bases:
        try:
            health = requests.get(f"{helper_base}/api/health", timeout=(1.2, 1.2))
            if health.status_code >= 400:
                continue
            helper_resp = requests.post(
                f"{helper_base}/api/open-folder",
                json={"folder": str(folder)},
                timeout=(1.2, 10),
            )
            if helper_resp.status_code >= 400:
                continue
            helper_payload = helper_resp.json()
            if helper_payload.get("ok"):
                return {"ok": True, "folder": str(folder), "source": "host-helper"}
        except Exception:
            continue

    try:
        if sys.platform == "darwin":
            cmd = [shutil.which("open") or "open", str(folder)]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif os.name == "nt":
            os.startfile(str(folder))  # type: ignore[attr-defined]
        else:
            opener = shutil.which("xdg-open") or shutil.which("gio")
            if not opener:
                return {"ok": False, "error": f"Folder ready at {folder} (no system opener found)."}
            cmd = [opener, str(folder)] if opener.endswith("xdg-open") else [opener, "open", str(folder)]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        return {"ok": False, "error": f"Could not open folder: {exc}"}

    return {"ok": True, "folder": str(folder)}


class WizardHandler(BaseHTTPRequestHandler):
    server_version = f"SyncBankSetupWizard/{APP_VERSION}"

    def do_GET(self) -> None:  # noqa: N802
        req_path = urlparse(self.path).path

        # ── Licence routes ────────────────────────────────────────────────────
        if req_path in {"/licence", "/license", "/trial"}:
            self._send_html(LICENCE_HTML_FILE.read_text(encoding="utf-8"))
            return
        if req_path == "/api/licence/info":
            self._send_json(_licence.get_activation_info())
            return
        if req_path == "/api/licence/state":
            self._send_json(_licence.get_runtime_state())
            return
        # ─────────────────────────────────────────────────────────────────────

        if req_path in {"/", "/index.html"}:
            self._send_html(HTML_FILE.read_text(encoding="utf-8"))
            return
        if req_path == "/api/detect-url":
            self._send_json({"url": detect_request_base_url(self)})
            return
        if req_path == "/api/status":
            self._send_json(build_status())
            return
        if req_path == "/api/ui-draft":
            self._send_json(load_ui_draft())
            return
        if req_path == "/api/bank/sessions":
            self._send_json(bank_sessions_status())
            return
        if req_path == "/api/sheets/status":
            self._send_json(sheets_status())
            return
        if req_path == "/api/sync-status":
            self._send_json(sync_status())
            return
        if req_path == "/api/pick-folder":
            # Preferred path in Docker mode: proxy to host helper so native picker
            # opens on the host desktop while wizard runtime stays containerized.
            helper_bases = [
                "http://host.docker.internal:3041",
                "http://gateway.docker.internal:3041",
            ]
            for helper_base in helper_bases:
                try:
                    health = requests.get(f"{helper_base}/api/health", timeout=(1.2, 1.2))
                    if health.status_code >= 400:
                        continue
                except Exception:
                    continue
                try:
                    helper_resp = requests.get(f"{helper_base}/api/pick-folder", timeout=(1.2, 180))
                    if helper_resp.status_code >= 400:
                        continue
                    helper_payload = helper_resp.json()
                    if helper_payload.get("ok") and helper_payload.get("folder"):
                        self._send_json({
                            "ok": True,
                            "folder": str(helper_payload.get("folder", "")).strip(),
                            "message": "Folder selected via host picker.",
                            "source": "host-helper",
                        })
                        return
                    helper_error = str(helper_payload.get("error", "")).strip()
                    if helper_error:
                        self._send_json({
                            "ok": False,
                            "error": helper_error,
                            "source": "host-helper",
                        })
                        return
                except Exception:
                    continue

            picker_cmd = shutil.which("osascript")
            if not picker_cmd:
                default_dir = BANK_DATA_ROOT / "csv"
                try:
                    default_dir.mkdir(parents=True, exist_ok=True)
                except Exception:
                    pass
                self._send_json({
                    "ok": True,
                    "folder": str(default_dir),
                    "manual": True,
                    "message": f"Native folder picker is not available in Docker. Using default folder {default_dir}.",
                })
                return
            try:
                result = subprocess.run(
                    [picker_cmd, "-e", "POSIX path of (choose folder with prompt \"Choose where to save transactions.csv\")"],
                    capture_output=True, text=True, timeout=60
                )
                if result.returncode == 0:
                    folder = result.stdout.strip().rstrip("/")
                    if folder:
                        self._send_json({"ok": True, "folder": folder})
                    else:
                        self._send_json({
                            "ok": False,
                            "error": "No folder selected.",
                            "manual": True,
                        })
                else:
                    stderr_text = str(result.stderr or "").strip()
                    self._send_json({
                        "ok": False,
                        "error": stderr_text or "No folder selected.",
                        "manual": True,
                    })
            except Exception as e:
                self._send_json({
                    "ok": False,
                    "error": str(e),
                    "manual": True,
                })
            return
        if req_path == "/api/csv-default-folder":
            try:
                default_dir = _default_desktop_path_from_install_root()
                self._send_json({
                    "ok": True,
                    "folder": str(default_dir),
                })
            except Exception as exc:
                self._send_json({
                    "ok": False,
                    "error": str(exc),
                }, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if req_path.startswith("/api/logs"):
            params = self._query_params()
            svc = str(params.get("bank", ["all"])[0])
            mode = str(params.get("mode", [""])[0])
            scope = str(params.get("scope", ["sync"])[0]).strip().lower()
            if scope == "destinations":
                tail = int(params.get("lines", ["160"])[0])
                self._send_json(fetch_destination_debug(svc, tail))
                return
            if scope == "push":
                tail = int(params.get("lines", ["160"])[0])
                self._send_json(fetch_push_debug(svc, tail))
                return
            if scope == "wizard-compose":
                tail = int(params.get("lines", ["200"])[0])
                self._send_json(fetch_wizard_compose_debug(tail))
                return
            if mode == "last-run":
                self._send_json(fetch_docker_logs_last_run(svc))
            else:
                tail = int(params.get("lines", ["100"])[0])
                self._send_json(fetch_docker_logs(svc, tail))
            return
        if req_path == "/syncbank-renewals.ics" and REMINDER_FILE.exists():
            self._send_calendar(REMINDER_FILE.read_text(encoding="utf-8"))
            return
        if req_path.startswith("/oauth/google/callback"):
            params = self._query_params()
            code = str(params.get("code", [""])[0]).strip()
            state = str(params.get("state", [""])[0]).strip()
            if not code or not state:
                self._send_html("<html><body><p>Google auth failed. Missing code or state.</p></body></html>")
                return
            try:
                email = complete_google_auth(self.server.server_address[1], code, state)
                self._send_html(
                    "<html><body><p>"
                    f"Google connected as {email}. You can close this tab and return to the wizard."
                    "</p></body></html>"
                )
            except Exception as exc:  # pragma: no cover
                self._send_html(f"<html><body><p>Google auth failed: {exc}</p></body></html>")
            return
        if req_path.startswith("/oauth/bank/callback"):
            params = self._query_params()
            code = str(params.get("code", [""])[0]).strip()
            state = str(params.get("state", [""])[0]).strip()
            redirect_url = f"{detect_request_base_url(self)}{self.path}"
            # Always bounce straight back to the wizard app route; this avoids
            # showing an intermediate callback UI page.
            callback_value = quote(redirect_url, safe="")
            location = f"/?bb_callback_url={callback_value}"
            if not code or not state:
                location = "/?bb_callback_error=missing_code_or_state"
            else:
                try:
                    result = complete_bank_callback_direct(code, state)
                    if result.get("auto_selected_from_count", 0) > 1:
                        location = "/?bb_callback_saved=1&bb_callback_auto_selected=1"
                    else:
                        location = "/?bb_callback_saved=1"
                except Exception:
                    # Fallback to client-side callback handling for compatibility.
                    location = f"/?bb_callback_url={callback_value}"
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.end_headers()
            return
        if self.path == "/api/check-update":
            self._send_json(check_for_update())
            return
        if self.path == "/api/beta/status":
            self._send_json(get_beta_status())
            return

        # Serve static image assets from root or wizard/ directory
        from urllib.parse import unquote

        asset_path = unquote(req_path)
        suffix = Path(asset_path).suffix.lower()
        if asset_path.startswith("/") and suffix in {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif"}:
            rel = asset_path.lstrip("/")
            candidates = [
                ROOT_DIR / rel,
                APP_DIR / rel,
                APP_DIR / "wizard" / rel,
            ]
            if rel.startswith("wizard/"):
                # Also support explicit /wizard/... URLs
                candidates.insert(0, APP_DIR / rel)

            asset = next((p for p in candidates if p.exists() and p.is_file()), None)
            if asset:
                content_type = {
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".webp": "image/webp",
                    ".svg": "image/svg+xml",
                    ".gif": "image/gif",
                }.get(suffix, "application/octet-stream")
                data = asset.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.end_headers()
                self.wfile.write(data)
                return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        try:
            if self.path == "/api/aspsps":
                payload = self._read_json()
                self._send_json({"options": list_bank_options(payload)})
                return
            if self.path == "/api/ui-draft":
                payload = self._read_json()
                save_ui_draft(payload if isinstance(payload, dict) else {})
                self._send_json({"ok": True})
                return
            if self.path == "/api/google-auth/start":
                self._read_json()
                self._send_json(start_google_auth(self.server.server_address[1]))
                return
            if self.path == "/api/google-auth/configure":
                payload = self._read_json()
                self._send_json(configure_google_auth(payload))
                return
            if self.path == "/api/google-auth/clear":
                self._read_json()
                self._send_json(clear_google_auth_files())
                return
            if self.path == "/api/setup/prepare":
                payload = self._read_json()
                self._send_json(prepare_setup(payload))
                return
            if self.path == "/api/setup/start-bank-auth":
                payload = self._read_json()
                bank_index = int(payload.get("bank_index", "0"))
                self._send_json(start_bank_auth(bank_index))
                return
            if self.path == "/api/setup/complete-bank-auth":
                payload = self._read_json()
                redirect_url = str(payload.get("redirect_url", "")).strip()
                if not redirect_url:
                    raise ValueError("Paste the full redirect URL from Enable Banking.")
                self._send_json(complete_bank_auth(redirect_url))
                return
            if self.path == "/api/setup/select-bank-account":
                payload = self._read_json()
                account_index = int(payload.get("account_index", "0"))
                self._send_json(select_bank_account(account_index))
                return
            if self.path == "/api/bank/start-auth":
                self._send_json(bank_start_auth(self._read_json()))
                return
            if self.path == "/api/bank/complete-auth":
                self._send_json(bank_complete_auth(self._read_json()))
                return
            if self.path == "/api/bank/select-account":
                self._send_json(bank_select_account_inline(self._read_json()))
                return
            if self.path == "/api/bank/remove":
                self._send_json(remove_configured_bank(self._read_json()))
                return
            if self.path == "/api/bank/reauth/start":
                self._send_json(bank_reauth_start(self._read_json()))
                return
            if self.path == "/api/bank/reauth/complete":
                self._send_json(bank_reauth_complete(self._read_json()))
                return
            if self.path == "/api/bank/reauth/select-account":
                self._send_json(bank_reauth_select_account(self._read_json()))
                return
            if self.path == "/api/generate-compose":
                self._send_json(generate_compose(self._read_json()))
                return
            if self.path == "/api/setup/clear-draft":
                self._send_json(clear_draft())
                return
            if self.path == "/api/setup/save-common":
                self._send_json(save_common_overrides(self._read_json()))
                return
            if self.path == "/api/open-folder":
                self._send_json(open_folder_in_os(self._read_json()))
                return
            if self.path == "/api/docker-restart":
                self._send_json(docker_restart())
                return
            if self.path == "/api/actual/start":
                self._send_json(actual_start_service(self._read_json()))
                return
            if self.path == "/api/actual/ready":
                self._send_json(actual_ready_status(self._read_json()))
                return
            if self.path == "/api/actual/reset":
                self._send_json(actual_reset_service(self._read_json()))
                return
            if self.path == "/api/app/reset":
                self._read_json()
                self._send_json(reset_app_data())
                return
            if self.path == "/api/actual/discover":
                self._send_json(actual_discover_files(self._read_json()))
                return
            if self.path == "/api/actual/check":
                self._send_json(actual_check_connection(self._read_json()))
                return
            if self.path == "/api/smtp/test":
                self._send_json(send_smtp_test_email(self._read_json()))
                return
            if self.path == "/api/backfill":
                self._send_json(backfill_from_actual())
                return
            if self.path == "/api/bank/trigger-sync":
                body = self._read_json()
                bank = str(body.get("bank", ""))
                if not bank:
                    self._send_json({"ok": False, "message": "Missing 'bank' parameter"})
                    return
                self._send_json(trigger_bank_sync(bank))
                return
            if self.path == "/api/bank/set-sync-date":
                body = self._read_json()
                bank = str(body.get("bank", ""))
                date = str(body.get("date", ""))
                if not bank or not date:
                    self._send_json({"ok": False, "message": "Missing 'bank' or 'date' parameter"})
                    return
                self._send_json(set_bank_sync_date(bank, date))
                return
            if self.path == "/api/bank/clear-sync-log":
                body = self._read_json()
                bank = str(body.get("bank", ""))
                if not bank:
                    self._send_json({"ok": False, "message": "Missing 'bank' parameter"})
                    return
                self._send_json(clear_bank_sync_log(bank))
                return
            if self.path == "/api/push":
                body = self._read_json()
                from_dest = str(body.get("from", "actual"))
                to_dest   = str(body.get("to", ""))
                period    = str(body.get("period", "all"))
                if not to_dest:
                    self._send_json({"ok": False, "message": "Missing 'to' parameter"})
                    return
                self._send_json(push_transactions(from_dest, to_dest, period))
                return
            if self.path == "/api/airtable/bases":
                self._send_json(airtable_list_bases(self._read_json()))
                return
            if self.path == "/api/airtable/tables":
                self._send_json(airtable_list_tables(self._read_json()))
                return
            if self.path == "/api/airtable/validate":
                self._send_json(airtable_validate(self._read_json()))
                return
            if self.path == "/api/airtable/save-mapping":
                self._send_json(airtable_save_mapping(self._read_json()))
                return
            if self.path == "/api/notion/validate":
                self._send_json(notion_validate(self._read_json()))
                return
            if self.path == "/api/notion/search-databases":
                self._send_json(notion_search_databases(self._read_json()))
                return
            if self.path == "/api/notion/duplicate-template":
                self._send_json(notion_duplicate_template(self._read_json()))
                return
            if self.path == "/api/notion/create-template":
                self._send_json(notion_create_template(self._read_json()))
                return
            if self.path == "/api/notion/save-mapping":
                self._send_json(notion_save_mapping(self._read_json()))
                return
            if self.path == "/api/notion/bank-accounts/pages":
                self._send_json(notion_bank_account_pages(self._read_json()))
                return
            if self.path == "/api/notion/bank-accounts/save-mapping":
                self._send_json(notion_save_bank_account_mapping(self._read_json()))
                return
            if self.path == "/api/licence/activate":
                payload = self._read_json()
                key = str(payload.get("license_key", "")).strip()
                self._send_json(_licence.activate(key))
                return
            if self.path == "/api/licence/deactivate":
                self._read_json()
                self._send_json(_licence.deactivate())
                return
            if self.path == "/api/licence/trial-request":
                payload = self._read_json()
                email = str(payload.get("email", "")).strip()
                self._send_json(_licence.request_trial(email))
                return

            if self.path == "/api/beta/enroll":
                self._send_json(beta_enroll(self._read_json()))
                return
            if self.path == "/api/beta/unenroll":
                self._read_json()
                self._send_json(beta_unenroll())
                return
            if self.path == "/api/self-update":
                self._send_json(self_update(self._read_json()))
                return

            self.send_error(HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except requests.RequestException as exc:
            status_code = HTTPStatus.BAD_GATEWAY
            if isinstance(exc, requests.HTTPError):
                upstream_status = int(getattr(exc.response, "status_code", 0) or 0)
                if 400 <= upstream_status < 500:
                    status_code = HTTPStatus.BAD_REQUEST
            self._send_json({"error": _friendly_request_exception_message(exc)}, status=status_code)
        except Exception as exc:  # pragma: no cover
            self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b"{}"
        return json.loads(body.decode("utf-8"))

    def _query_params(self) -> dict[str, list[str]]:
        from urllib.parse import parse_qs, urlparse

        return parse_qs(urlparse(self.path).query)

    def _redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.end_headers()

    def _send_html(self, html: str) -> None:
        data = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_calendar(self, calendar_text: str) -> None:
        data = calendar_text.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/calendar; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="syncbank-renewals.ics"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the SyncBank setup wizard.")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface for the wizard server (default: 127.0.0.1).",
    )
    parser.add_argument("--port", type=int, default=3030, help="Local port for the wizard UI.")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not auto-open the wizard in your browser.",
    )
    parser.add_argument(
        "--write-compose-only",
        action="store_true",
        help="Regenerate docker-compose.yml from the persisted SyncBank config and exit.",
    )
    return parser.parse_args()


def migrate_legacy_bank_data_layout() -> dict[str, list[str]]:
    """Migrate legacy data folders to Data/bank-* when needed.

    Safe and idempotent:
    - Moves `data-bank-N` directories to the config-root `Data/bank-N`.
    - Moves legacy repo `Data/bank-N` directories into the config root.
    - Moves old single-bank files (`data/state.json`, `data/gmail-oauth.json`)
      to the config-root `Data/bank-1/`.
    - Leaves `data/private.pem` in place (shared master key path).
    """
    result: dict[str, list[str]] = {"moved": [], "skipped": []}
    BANK_DATA_ROOT.mkdir(parents=True, exist_ok=True)

    if LEGACY_BANK_DATA_ROOT.exists():
        for old_dir in sorted(LEGACY_BANK_DATA_ROOT.glob("bank-*")):
            if not old_dir.is_dir():
                continue
            target_dir = BANK_DATA_ROOT / old_dir.name
            if target_dir.exists():
                result["skipped"].append(f"{old_dir.name} (target exists)")
                continue
            try:
                old_dir.rename(target_dir)
                result["moved"].append(f"{old_dir.name} -> {_display_path(target_dir)}")
            except Exception as exc:
                result["skipped"].append(f"{old_dir.name} ({exc})")

    for old_dir in sorted(ROOT_DIR.glob("data-bank-*")):
        m = re.match(r"^data-bank-(\d+)$", old_dir.name)
        if not m:
            continue
        target_dir = BANK_DATA_ROOT / f"bank-{m.group(1)}"
        if target_dir.exists():
            result["skipped"].append(f"{old_dir.name} (target exists)")
            continue
        try:
            old_dir.rename(target_dir)
            result["moved"].append(f"{old_dir.name} -> {_display_path(target_dir)}")
        except Exception as exc:
            result["skipped"].append(f"{old_dir.name} ({exc})")

    old_single = ROOT_DIR / "data"
    bank1 = BANK_DATA_ROOT / "bank-1"
    for filename in ("state.json", "gmail-oauth.json"):
        src = old_single / filename
        dst = bank1 / filename
        if not src.exists():
            continue
        if dst.exists():
            result["skipped"].append(f"data/{filename} (target exists)")
            continue
        try:
            bank1.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            result["moved"].append(f"data/{filename} -> {_display_path(dst)}")
        except Exception as exc:
            result["skipped"].append(f"data/{filename} ({exc})")

    return result


def main() -> None:
    try:
        migration = migrate_legacy_bank_data_layout()
    except Exception as exc:
        migration = {"moved": [], "skipped": [f"migration skipped: {exc}"]}
    try:
        actual_migration = _migrate_legacy_actual_data_layout()
        migration["moved"].extend(actual_migration.get("moved", []))
        migration["skipped"].extend(actual_migration.get("skipped", []))
    except Exception as exc:
        migration["skipped"].append(f"actual migration skipped: {exc}")
    _load_notion_props_from_compose()   # seed NOTION_PROP_* from docker-compose
    args = parse_args()
    if args.write_compose_only:
        result = generate_compose()
        print(f"Wrote {COMPOSE_FILE}")
        cleanup = result.get("cleanup", {}) if isinstance(result, dict) else {}
        removed = cleanup.get("removed_files", []) if isinstance(cleanup, dict) else []
        if removed:
            print("Cleaned up:")
            for item in removed:
                print(f"  removed: {item}")
        return
    bind_host = (args.host or "127.0.0.1").strip()
    browser_host = "127.0.0.1" if bind_host in {"0.0.0.0", "::"} else bind_host
    server = ThreadingHTTPServer((bind_host, args.port), WizardHandler)
    url = f"http://{browser_host}:{args.port}"

    if not args.no_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()

    if migration["moved"]:
        print("Migrated legacy bank data layout:")
        for item in migration["moved"]:
            print(f"  moved: {item}")

    print(f"SyncBank setup wizard running on {url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\\nStopping wizard.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
