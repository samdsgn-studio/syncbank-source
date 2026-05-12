#!/usr/bin/env python3
"""Google OAuth helpers for Google Sheets sync."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

GOOGLE_AUTH_BASE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_SCOPES = [
    "openid",
    "email",
    "https://www.googleapis.com/auth/spreadsheets",
]


def load_google_client_config_from_payload(raw: dict[str, Any]) -> dict[str, str] | None:
    payload = raw.get("installed") or raw.get("web") or raw
    client_id = str(payload.get("client_id", "")).strip()
    client_secret = str(payload.get("client_secret", "")).strip()
    if not client_id or not client_secret:
        return None
    return {
        "client_id": client_id,
        "client_secret": client_secret,
    }


def load_google_client_config(client_file: str | Path | None = None) -> dict[str, str] | None:
    env_client_id = str(os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")).strip()
    env_client_secret = str(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")).strip()
    if env_client_id and env_client_secret:
        return {
            "client_id": env_client_id,
            "client_secret": env_client_secret,
        }

    if not client_file:
        return None

    path = Path(client_file)
    if not path.exists():
        return None

    raw = json.loads(path.read_text())
    return load_google_client_config_from_payload(raw)


def build_google_auth_url(client_config: dict[str, str], redirect_uri: str, state: str) -> str:
    query = urlencode(
        {
            "client_id": client_config["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(GOOGLE_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
        }
    )
    return f"{GOOGLE_AUTH_BASE}?{query}"


def exchange_google_code(
    client_config: dict[str, str],
    code: str,
    redirect_uri: str,
) -> dict[str, Any]:
    response = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "client_id": client_config["client_id"],
            "client_secret": client_config["client_secret"],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def fetch_google_email(access_token: str) -> str:
    response = requests.get(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    response.raise_for_status()
    return str(response.json().get("email", "")).strip()


def save_google_oauth_token(
    token_file: str | Path,
    client_config: dict[str, str],
    refresh_token: str,
    email: str,
) -> None:
    payload = {
        "client_id": client_config["client_id"],
        "client_secret": client_config["client_secret"],
        "refresh_token": refresh_token,
        "email": email,
        "token_uri": GOOGLE_TOKEN_URL,
    }
    path = Path(token_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n")


def load_google_oauth_token(token_file: str | Path) -> dict[str, Any] | None:
    path = Path(token_file)
    if not path.exists():
        return None
    return json.loads(path.read_text())


def refresh_google_access_token(token_file: str | Path) -> tuple[str, dict[str, Any]]:
    token_data = load_google_oauth_token(token_file)
    if not token_data:
        raise RuntimeError("Google OAuth token file not found.")

    response = requests.post(
        str(token_data.get("token_uri", GOOGLE_TOKEN_URL)),
        data={
            "client_id": token_data["client_id"],
            "client_secret": token_data["client_secret"],
            "refresh_token": token_data["refresh_token"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    response.raise_for_status()
    access_token = str(response.json().get("access_token", "")).strip()
    if not access_token:
        raise RuntimeError("Google OAuth refresh did not return an access token.")
    return access_token, token_data


def gmail_auth_status(token_file: str | Path, client_file: str | Path | None = None) -> dict[str, Any]:
    token_data = load_google_oauth_token(token_file)
    return {
        "available": bool(load_google_client_config(client_file)),
        "connected": bool(token_data),
        "email": str((token_data or {}).get("email", "")).strip(),
    }
