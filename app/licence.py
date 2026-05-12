#!/usr/bin/env python3
"""License key management for SyncBank."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

import requests
from syncbank_paths import resolve_config_dir

logger = logging.getLogger(__name__)

LICENCE_BASE = "https://api.syncbank.app"

_APP_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _APP_DIR.parent
_LEGACY_DATA_DIR = _ROOT_DIR / "data"
_DATA_DIR = resolve_config_dir(_ROOT_DIR)
_LICENCE_FILE = _DATA_DIR / ".licence.json"
_DEFAULT_OFFLINE_GRACE_HOURS = 72


def _hide_licence_file() -> None:
    if not _LICENCE_FILE.exists():
        return
    if sys.platform.startswith("win"):
        try:
            import ctypes

            FILE_ATTRIBUTE_HIDDEN = 0x02
            current = ctypes.windll.kernel32.GetFileAttributesW(str(_LICENCE_FILE))
            if current != -1:
                ctypes.windll.kernel32.SetFileAttributesW(str(_LICENCE_FILE), current | FILE_ATTRIBUTE_HIDDEN)
                return
        except Exception:
            pass
    try:
        hidden_flag = getattr(stat, "UF_HIDDEN", None)
        if hidden_flag is not None and hasattr(os, "chflags"):
            os.chflags(_LICENCE_FILE, hidden_flag)
            return
    except Exception:
        pass
    try:
        subprocess.run(["chflags", "hidden", str(_LICENCE_FILE)], check=False, capture_output=True)
    except Exception:
        pass


def _ensure_storage_ready() -> None:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    if _DATA_DIR.resolve() == _LEGACY_DATA_DIR.resolve():
        legacy_file = _LEGACY_DATA_DIR / "licence.json"
        if legacy_file.exists() and not _LICENCE_FILE.exists():
            legacy_file.replace(_LICENCE_FILE)
        _hide_licence_file()
        return
    candidates = (
        _DATA_DIR / "licence.json",
        _LEGACY_DATA_DIR / "licence.json",
    )
    for legacy_file in candidates:
        if legacy_file.exists() and legacy_file != _LICENCE_FILE and not _LICENCE_FILE.exists():
            legacy_file.replace(_LICENCE_FILE)
            break
    _hide_licence_file()


_ensure_storage_ready()


def _load() -> dict:
    _ensure_storage_ready()
    if _LICENCE_FILE.exists():
        try:
            return json.loads(_LICENCE_FILE.read_text())
        except Exception:
            pass
    return {}


def _save(data: dict) -> None:
    _ensure_storage_ready()
    _LICENCE_FILE.write_text(json.dumps(data, indent=2) + "\n")
    _hide_licence_file()


def _get_fingerprint() -> str:
    data = _load()
    if data.get("machine_fingerprint"):
        return data["machine_fingerprint"]
    raw = socket.gethostname()
    fp = hashlib.sha256(raw.encode()).hexdigest()[:32]
    data["machine_fingerprint"] = fp
    _save(data)
    return fp


def get_licence_key() -> str:
    return _load().get("licence_key", "")


def _offline_grace_hours() -> int:
    raw = str(os.environ.get("SYNCBANK_LICENCE_OFFLINE_GRACE_HOURS", _DEFAULT_OFFLINE_GRACE_HOURS)).strip()
    try:
        parsed = int(raw)
    except ValueError:
        parsed = _DEFAULT_OFFLINE_GRACE_HOURS
    return max(1, parsed)


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _to_iso_utc(value: dt.datetime) -> str:
    normalized = value.astimezone(dt.timezone.utc).replace(microsecond=0)
    return normalized.isoformat().replace("+00:00", "Z")


def _parse_iso_utc(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _mark_last_validated(now: dt.datetime | None = None) -> None:
    payload = _load()
    payload["last_validated_at"] = _to_iso_utc(now or _now_utc())
    _save(payload)


def _normalize_features(value: object) -> dict[str, bool]:
    if not isinstance(value, dict):
        return {"notion": False}
    return {
        "notion": bool(value.get("notion", False)),
    }


def _default_activation_info(*, key_present: bool = False) -> dict:
    return {
        "usage": 0,
        "limit": 2,
        "is_trial": False,
        "plan": None,
        "features": {"notion": False},
        "allows_notion": False,
        "expires_at": None,
        "is_active": key_present,
        "billing_status": None,
    }


def _get_cached_activation_info() -> dict | None:
    payload = _load()
    cached = payload.get("activation_info")
    if not isinstance(cached, dict):
        return None
    info = _default_activation_info(key_present=bool(payload.get("licence_key")))
    info.update(
        {
            "usage": cached.get("usage", info["usage"]),
            "limit": cached.get("limit", info["limit"]),
            "is_trial": bool(cached.get("is_trial", info["is_trial"])),
            "plan": cached.get("plan"),
            "features": _normalize_features(cached.get("features")),
            "allows_notion": bool(cached.get("allows_notion", False)),
            "expires_at": cached.get("expires_at"),
            "is_active": bool(cached.get("is_active", info["is_active"])),
            "billing_status": cached.get("billing_status"),
        }
    )
    if info["features"].get("notion"):
        info["allows_notion"] = True
    return info


def _cache_activation_info(info: dict) -> None:
    payload = _load()
    payload["activation_info"] = {
        "usage": int(info.get("usage", 0) or 0),
        "limit": int(info.get("limit", 2) or 2),
        "is_trial": bool(info.get("is_trial", False)),
        "plan": info.get("plan"),
        "features": _normalize_features(info.get("features")),
        "allows_notion": bool(info.get("allows_notion", False)),
        "expires_at": info.get("expires_at"),
        "is_active": bool(info.get("is_active", False)),
        "billing_status": info.get("billing_status"),
    }
    if payload["activation_info"]["features"].get("notion"):
        payload["activation_info"]["allows_notion"] = True
    _save(payload)


def _clear_activation_cache(payload: dict | None = None) -> dict:
    state = dict(payload or _load())
    state.pop("activation_info", None)
    return state


def activate(key: str) -> dict:
    fp = _get_fingerprint()
    try:
        resp = requests.post(
            f"{LICENCE_BASE}/activate",
            json={"license_key": key, "machine_fingerprint": fp},
            timeout=10,
        )
        data = resp.json()
        if resp.status_code in (200, 201) and data.get("valid"):
            d = _load()
            if d.get("licence_key") != key:
                d = _clear_activation_cache(d)
                d.pop("last_validated_at", None)
            d["licence_key"] = key
            _save(d)
            return {"valid": True, "error": None}
        if resp.status_code == 409:
            d = _load()
            if d.get("licence_key") != key:
                d = _clear_activation_cache(d)
                d.pop("last_validated_at", None)
            d["licence_key"] = key
            _save(d)
            return {"valid": True, "error": None}
        msg = data.get("error") or "Invalid licence key."
        return {"valid": False, "error": msg}
    except requests.RequestException as exc:
        logger.warning("Licence activate failed (network): %s", exc)
        return {
            "valid": False,
            "error": (
                "Licence activation requires an internet connection. "
                "Reconnect and try again."
            ),
            "offline": True,
        }


def deactivate() -> dict:
    key = get_licence_key()
    fp = _get_fingerprint()
    if not key:
        return {"success": False, "error": "No active licence to deactivate."}
    try:
        resp = requests.post(
            f"{LICENCE_BASE}/deactivate",
            json={"license_key": key, "machine_fingerprint": fp},
            timeout=10,
        )
        data = resp.json()
        if resp.status_code == 200:
            d = _load()
            d["licence_key"] = ""
            d.pop("last_validated_at", None)
            d = _clear_activation_cache(d)
            _save(d)
            return {"success": True, "error": None}
        msg = data.get("error") or "Deactivation failed."
        return {"success": False, "error": msg}
    except requests.RequestException as exc:
        logger.warning("Licence deactivate failed (network): %s", exc)
        return {"success": False, "error": str(exc)}


def validate(key: str | None = None) -> dict:
    key = key or get_licence_key()
    if not key:
        return {"valid": False, "error": "No licence key configured.", "reason": "no_key"}
    fp = _get_fingerprint()
    try:
        resp = requests.post(
            f"{LICENCE_BASE}/validate",
            json={"license_key": key, "machine_fingerprint": fp},
            timeout=10,
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("valid"):
            _mark_last_validated()
            return {"valid": True, "error": None, "reason": "active"}
        msg = data.get("error") or "Invalid licence key."
        return {"valid": False, "error": msg, "reason": "invalid"}
    except requests.RequestException as exc:
        logger.warning("Licence check failed (network): %s", exc)
        return {
            "valid": False,
            "error": (
                "Licence validation requires an internet connection. "
                "Reconnect to continue syncing."
            ),
            "offline": True,
            "reason": "network_unverified",
        }


def get_activation_info() -> dict:
    key = get_licence_key()
    if not key:
        return _default_activation_info(key_present=False)
    try:
        resp = requests.post(
            f"{LICENCE_BASE}/info",
            json={"license_key": key},
            timeout=5,
        )
        if resp.status_code == 200:
            d = resp.json()
            info = {
                "usage": d.get("activation_usage", 0),
                "limit": d.get("activation_limit", 2),
                "is_trial": d.get("is_trial", False),
                "plan": d.get("plan"),
                "features": _normalize_features(d.get("features")),
                "allows_notion": bool(d.get("allows_notion", False)),
                "expires_at": d.get("expires_at"),
                "is_active": d.get("is_active", True),
                "billing_status": d.get("billing_status"),
            }
            if info["features"].get("notion"):
                info["allows_notion"] = True
            _cache_activation_info(info)
            return info
    except Exception:
        pass
    return _default_activation_info(key_present=bool(key))


def get_runtime_state() -> dict:
    validation = validate()
    activation = get_activation_info()
    key_present = bool(get_licence_key())
    can_sync = bool(validation.get("valid"))

    return {
        "key_present": key_present,
        "licence_key": get_licence_key(),
        "can_sync": can_sync,
        "valid": can_sync,
        "reason": validation.get("reason", "unknown"),
        "error": validation.get("error"),
        "offline": bool(validation.get("offline", False)),
        "offline_grace_hours": validation.get("offline_grace_hours"),
        "offline_grace_remaining_hours": validation.get("offline_grace_remaining_hours"),
        "last_validated_at": validation.get("last_validated_at"),
        "usage": activation.get("usage", 0),
        "limit": activation.get("limit", 2),
        "is_trial": bool(activation.get("is_trial", False)),
        "plan": activation.get("plan"),
        "features": _normalize_features(activation.get("features")),
        "allows_notion": bool(activation.get("allows_notion", False)),
        "expires_at": activation.get("expires_at"),
        "is_active": bool(activation.get("is_active", False)),
        "billing_status": activation.get("billing_status"),
    }


def request_trial(email: str) -> dict:
    fp = _get_fingerprint()
    try:
        resp = requests.post(
            f"{LICENCE_BASE}/trial-request",
            json={"email": email, "machine_fingerprint": fp},
            timeout=10,
        )
        data = resp.json()
        if resp.status_code in (200, 201) and data.get("success"):
            return {"success": True, "error": None}
        msg = data.get("error") or "Failed to request trial."
        return {"success": False, "error": msg}
    except requests.RequestException as exc:
        logger.warning("Trial request failed (network): %s", exc)
        return {"success": False, "error": "Network error. Please try again."}
