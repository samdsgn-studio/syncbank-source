#!/usr/bin/env python3
"""Reusable Enable Banking helpers for setup flows and sync runtime."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import jwt
import requests
from cryptography.hazmat.primitives.serialization import load_pem_private_key

EB_API = "https://api.enablebanking.com"
DEFAULT_REDIRECT_URL = "https://enablebanking.com/"


def load_private_key(key_file: str | Path):
    key_data = Path(key_file).read_bytes()
    return load_pem_private_key(key_data, password=None)


def make_headers(app_id: str, key_file: str | Path) -> dict[str, str]:
    key = load_private_key(key_file)
    now = int(time.time())
    payload = {
        "iss": "enablebanking.com",
        "aud": "api.enablebanking.com",
        "iat": now,
        "exp": now + 3600,
        "jti": str(uuid.uuid4()),
        "sub": app_id,
    }
    token = jwt.encode(payload, key, algorithm="RS256", headers={"kid": app_id})
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def fetch_aspsps(
    app_id: str,
    key_file: str | Path,
    country: str | None = None,
    psu_type: str | None = None,
    service: str = "AIS",
) -> list[dict[str, Any]]:
    params: dict[str, str] = {"service": service}
    if country:
        params["country"] = country
    if psu_type:
        params["psu_type"] = psu_type

    response = requests.get(
        f"{EB_API}/aspsps",
        params=params,
        headers=make_headers(app_id, key_file),
        timeout=30,
    )
    response.raise_for_status()
    return response.json().get("aspsps", [])


def request_authorisation(
    app_id: str,
    key_file: str | Path,
    bank_name: str,
    bank_country: str,
    psu_type: str = "personal",
    redirect_url: str = DEFAULT_REDIRECT_URL,
    state: str | None = None,
    valid_days: int = 180,
) -> dict[str, str]:
    valid_until = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ",
        time.gmtime(time.time() + valid_days * 24 * 3600),
    )
    state_token = str(state or "").strip() or str(uuid.uuid4())
    body = {
        "access": {"valid_until": valid_until},
        "aspsp": {"name": bank_name, "country": bank_country},
        "state": state_token,
        "redirect_url": redirect_url,
        "psu_type": psu_type,
    }
    response = requests.post(
        f"{EB_API}/auth",
        json=body,
        headers=make_headers(app_id, key_file),
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    return {
        "auth_url": data["url"],
        "state": state_token,
        "valid_until": valid_until,
        "redirect_url": redirect_url,
    }


def parse_redirect_result(redirect_url: str) -> tuple[str, str]:
    params = parse_qs(urlparse(redirect_url).query)
    if "code" not in params or "state" not in params:
        raise ValueError("Missing code/state in redirect URL.")
    return params["code"][0], params["state"][0]


def exchange_code(
    app_id: str,
    key_file: str | Path,
    code: str,
    state: str,
) -> dict[str, Any]:
    response = requests.post(
        f"{EB_API}/sessions",
        json={"code": code, "state": state},
        headers=make_headers(app_id, key_file),
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def resolve_account_uid(account: dict[str, Any]) -> str:
    uid = account.get("uid") or account.get("account_uid") or account.get("resource_id")
    if not uid:
        raise ValueError("Could not determine account UID.")
    return uid


def summarize_accounts(accounts: list[dict[str, Any]]) -> list[dict[str, str]]:
    summaries: list[dict[str, str]] = []
    for index, account in enumerate(accounts):
        account_id = account.get("account_id") or {}
        summaries.append(
            {
                "index": str(index),
                "uid": resolve_account_uid(account),
                "name": account.get("name", f"Account {index + 1}"),
                "iban": account_id.get("iban", ""),
            }
        )
    return summaries


def save_state_file(
    state_file: str | Path,
    session_id: str,
    valid_until: str,
    account_uid: str,
    extra_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    path = Path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    state: dict[str, Any] = {}
    if path.exists():
        state = json.loads(path.read_text())
    state["eb_session_id"] = session_id
    state["eb_session_expiry"] = valid_until
    state["eb_account_uid"] = account_uid
    if extra_state:
        state.update(extra_state)
    path.write_text(json.dumps(state, indent=2) + "\n")
    return state
