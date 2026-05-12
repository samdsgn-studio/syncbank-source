"""Google Sheets destination for SyncBank transactions (OAuth)."""

from __future__ import annotations

import logging
import os
import sys

import requests as _requests

log = logging.getLogger(__name__)

SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"

# Column layout (fixed — no user mapping needed)
HEADER_ROW = [
    "Date",
    "Description",
    "Amount",
    "Currency",
    "Notes",
    "Account",
    "Entry Reference",
]


def sheets_enabled() -> bool:
    sid = os.environ.get("SHEETS_SPREADSHEET_ID", "").strip()
    return bool(sid)


def _get_access_token() -> str:
    """Get a fresh OAuth access token using the stored Google OAuth token."""
    try:
        from gmail_auth import refresh_google_access_token
    except ImportError:
        sys.path.insert(0, "/app")
        from gmail_auth import refresh_google_access_token

    token_file = os.environ.get("GOOGLE_TOKEN_FILE", "/data/gmail-oauth.json")
    access_token, _ = refresh_google_access_token(token_file)
    return access_token


def _api_get(access_token: str, spreadsheet_id: str, range_: str) -> dict:
    url = f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{range_}"
    r = _requests.get(url, headers={"Authorization": f"Bearer {access_token}"}, timeout=30)
    r.raise_for_status()
    return r.json()


def _api_put(access_token: str, spreadsheet_id: str, range_: str, values: list) -> dict:
    url = f"{SHEETS_API_BASE}/{spreadsheet_id}/values/{range_}?valueInputOption=USER_ENTERED"
    r = _requests.put(
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        json={"range": range_, "values": values},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def _api_append(access_token: str, spreadsheet_id: str, values: list) -> dict:
    # Use A1 as range — Google finds the next empty row automatically.
    url = (
        f"{SHEETS_API_BASE}/{spreadsheet_id}/values/A1:append"
        "?valueInputOption=RAW&insertDataOption=INSERT_ROWS"
    )
    r = _requests.post(
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        json={"range": "A1", "values": values},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def _api_batch_update(access_token: str, spreadsheet_id: str, req_body: list) -> dict:
    url = f"{SHEETS_API_BASE}/{spreadsheet_id}:batchUpdate"
    r = _requests.post(
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        json={"requests": req_body},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def _ensure_headers(access_token: str, spreadsheet_id: str) -> None:
    """Create bold header row if the sheet is empty."""
    try:
        data = _api_get(access_token, spreadsheet_id, "A1:G1")
        existing = data.get("values", [])
        if existing and existing[0] and existing[0][0] == HEADER_ROW[0]:
            return  # Already present
        _api_put(access_token, spreadsheet_id, "A1:G1", [HEADER_ROW])
        _api_batch_update(access_token, spreadsheet_id, [
            {
                "repeatCell": {
                    "range": {
                        "sheetId": 0,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": 7,
                    },
                    "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                    "fields": "userEnteredFormat.textFormat.bold",
                }
            }
        ])
        log.info("Created header row in Google Sheet")
    except Exception as e:
        log.warning("Failed to ensure headers: %s", e)


def _get_existing_refs(access_token: str, spreadsheet_id: str) -> set[str]:
    """Read all Entry Reference values (column G) for dedup."""
    try:
        data = _api_get(access_token, spreadsheet_id, "G2:G")
        rows = data.get("values", [])
        return {row[0].strip() for row in rows if row and row[0].strip()}
    except Exception:
        return set()


def sheets_upsert_transaction(
    date,
    amount: float,
    payee: str,
    notes: str,
    currency: str,
    account: str,
    status: str,
    entry_ref: str,
) -> str:
    """Append a transaction row to Google Sheets if not already present.

    Returns:
        ``appended`` — new row written
        ``skipped`` — row with same entry reference already present
        ``failed``  — not configured or API error
    """
    if not sheets_enabled():
        return "failed"

    spreadsheet_id = os.environ.get("SHEETS_SPREADSHEET_ID", "").strip()

    try:
        access_token = _get_access_token()
        _ensure_headers(access_token, spreadsheet_id)

        if entry_ref:
            existing_refs = _get_existing_refs(access_token, spreadsheet_id)
            if entry_ref in existing_refs:
                return "skipped"

        # Format date as DD/MM/YYYY for readability in Sheets
        if hasattr(date, "strftime"):
            date_str = date.strftime("%d/%m/%Y")
        else:
            date_str = str(date)

        row = [
            date_str,
            payee or "",
            float(amount),
            currency or "",
            notes or "",
            account or "",
            entry_ref or "",
        ]
        _api_append(access_token, spreadsheet_id, [row])
        return "appended"

    except Exception as e:
        log.warning("Google Sheets write failed: %s", e)
        return "failed"


def extract_spreadsheet_id(url: str) -> str:
    """Extract spreadsheet ID from a Google Sheets URL.

    Accepts:
      - https://docs.google.com/spreadsheets/d/SPREADSHEET_ID/edit#gid=0
      - https://docs.google.com/spreadsheets/d/SPREADSHEET_ID
      - Just the raw ID
    """
    import re

    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", url)
    if m:
        return m.group(1)
    if "/" not in url and len(url) > 10:
        return url.strip()
    raise ValueError(f"Could not extract spreadsheet ID from: {url}")
