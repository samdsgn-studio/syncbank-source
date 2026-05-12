#!/usr/bin/env bash
# reset.sh — Resets SyncBank to a clean distribution state.
# Stops all containers, deletes personal data, and sanitizes docker-compose.yml.

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

resolve_config_dir() {
  if [ -n "${SYNCBANK_CONFIG_DIR:-}" ]; then
    printf '%s\n' "$SYNCBANK_CONFIG_DIR"
    return
  fi

  case "$(uname -s)" in
    Darwin)
      printf '%s\n' "$HOME/Library/Application Support/SyncBank"
      ;;
    Linux)
      if [ -n "${XDG_DATA_HOME:-}" ]; then
        printf '%s\n' "$XDG_DATA_HOME/SyncBank"
      else
        printf '%s\n' "$HOME/.local/share/SyncBank"
      fi
      ;;
    MINGW*|MSYS*|CYGWIN*)
      if [ -n "${LOCALAPPDATA:-}" ]; then
        printf '%s\n' "$LOCALAPPDATA/SyncBank"
      else
        printf '%s\n' "$HOME/AppData/Local/SyncBank"
      fi
      ;;
    *)
      if [ -n "${XDG_DATA_HOME:-}" ]; then
        printf '%s\n' "$XDG_DATA_HOME/SyncBank"
      else
        printf '%s\n' "$HOME/.local/share/SyncBank"
      fi
      ;;
  esac
}

CONFIG_DIR="$(resolve_config_dir)"
KEEP_WIZARD_RUNNING="${SYNCBANK_KEEP_WIZARD_RUNNING:-0}"
LEGACY_DATA_DIR="$ROOT_DIR/data"
REMINDER_FILES=(
  "$ROOT_DIR/syncbank-renewals.ics"
  "$CONFIG_DIR/syncbank-renewals.ics"
)

echo ""
echo "🔄 SyncBank Reset"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# ── 1. Stop & remove all syncbank containers ──────────────────────────────────
echo ""
echo "🐳 Stopping containers..."

if [ "$KEEP_WIZARD_RUNNING" = "1" ]; then
  for name in syncbank-actual-budget; do
    if docker inspect "$name" &>/dev/null; then
      docker rm -f "$name" 2>/dev/null && echo "   Removed: $name" || true
    fi
  done
else
  docker compose -p sync-bank down --remove-orphans 2>/dev/null || true

  for name in SyncBank-wizard syncbank-actual-budget; do
    if docker inspect "$name" &>/dev/null; then
      docker rm -f "$name" 2>/dev/null && echo "   Removed: $name" || true
    fi
  done
fi

# Remove any bank-* containers
for cid in $(docker ps -aq --filter "name=bank-" 2>/dev/null); do
  docker rm -f "$cid" 2>/dev/null || true
done
echo "   Done."

# ── 2. DELETE — Runtime volumes ──────────────────────────────────────────────
echo ""
echo "🧱 Removing runtime Docker volumes..."

for volume in syncbank-actual-data sync-bank_syncbank-actual-data actual-data actual-budget-data; do
  docker volume rm -f "$volume" 2>/dev/null || true
done

for volume in $(docker volume ls -q --filter "name=^syncbank-bank-" 2>/dev/null); do
  docker volume rm -f "$volume" 2>/dev/null || true
done

echo "   Done."

# ── 3. DELETE — Personal data files ──────────────────────────────────────────
echo ""
echo "🗑  Removing personal data..."

cleanup_data_dir() {
  local target="$1"
  [ -d "$target" ] || return 0

  # Remove OS metadata files so config folders become truly clean on all platforms.
  rm -f  "$target"/.DS_Store "$target"/Thumbs.db "$target"/desktop.ini "$target"/.directory
  find   "$target" \( -name ".DS_Store" -o -name "Thumbs.db" -o -name "desktop.ini" -o -name ".directory" \) -delete 2>/dev/null || true

  rm -f  "$target"/bank-session-*.json
  find   "$target" -name "state.json"       -delete 2>/dev/null || true

  rm -f  "$target"/private.pem
  find   "$target" -name "private.pem"      -delete 2>/dev/null || true

  rm -f  "$target"/google-oauth-client.json
  rm -f  "$target"/gmail-oauth.json
  rm -f  "$target"/.gmail-auth-state.json
  find   "$target" -name "gmail-oauth.json" -delete 2>/dev/null || true

  rm -f  "$target"/.setup-wizard.json
  rm -f  "$target"/.wizard-ui-draft.json
  rm -f  "$target"/config.json

  rm -f  "$target"/licence.json
  rm -f  "$target"/.licence.json

  rm -rf "$target"/_removed/
  rm -rf "$target"/migration-backup/
  rm -rf "$target"/_backup/

  find   "$target" -type d -name "fetch_cache" -exec rm -rf {} + 2>/dev/null || true

  rm -rf "$target"/csv/

  rm -rf "$target"/actual-cache/
  find   "$target" -type d -name "actual-cache" -exec rm -rf {} + 2>/dev/null || true
  rm -rf "$target"/actual-data/
  rm -rf "$target"/Data/
}

cleanup_data_dir "$LEGACY_DATA_DIR"
cleanup_data_dir "$CONFIG_DIR"

rm -rf "$ROOT_DIR/actual-data/user-files/"
rm -f  "$ROOT_DIR/actual-data/server-files/account.sqlite"
rm -rf "$ROOT_DIR/Data/"
rm -rf "$ROOT_DIR"/data-bank-*/

for reminder in "${REMINDER_FILES[@]}"; do
  rm -f "$reminder"
done

echo "   Done."

# ── 4. SANITIZE — docker-compose.yml ─────────────────────────────────────────
echo ""
echo "🧹 Sanitizing docker-compose.yml..."

COMPOSE_FILE="$ROOT_DIR/docker-compose.yml"

sed_in_place() {
  local expr="$1"
  local file="$2"
  if [ "$(uname -s)" = "Darwin" ]; then
    sed -i '' "$expr" "$file"
  else
    sed -i "$expr" "$file"
  fi
}

if [ -f "$COMPOSE_FILE" ]; then
  python3 - <<'PY' "$COMPOSE_FILE"
import pathlib
import re
import sys

compose_path = pathlib.Path(sys.argv[1])
text = compose_path.read_text(encoding="utf-8")

# Normalize host CSV bind to a safe template path.
text = re.sub(
    r'^\s*-\s*".*?:/csv"\s*$',
    '      - "${SYNCBANK_CSV_HOST_PATH:-./Data/csv}:/csv"',
    text,
    flags=re.MULTILINE,
)

reset_values = {
    "ACTUAL_PASSWORD": "",
    "ACTUAL_SYNC_ID": "",
    "ACTUAL_ACCOUNT": "",
    "EB_APPLICATION_ID": "",
    "EB_BANK_NAME": "",
    "EB_BANK_COUNTRY": "",
    "BANK_LABEL": "",
    "NOTION_API_KEY": "",
    "NOTION_DATABASE_ID": "",
    "NOTION_PROP_TITLE": "Transaction",
    "NOTION_PROP_EXTERNAL_ID": "",
    "NOTION_PROP_DATE": "Date",
    "NOTION_PROP_AMOUNT": "Amount",
    "NOTION_PROP_CURRENCY": "Currency",
    "NOTION_PROP_PAYEE": "",
    "NOTION_PROP_NOTES": "Notes",
    "NOTION_NOTES_FROM": "notes",
    "NOTION_PROP_STATUS": "",
    "NOTION_PROP_ACCOUNT": "Account",
    "NOTION_PROP_ACCOUNT_TYPE": "select",
    "NOTION_PROP_CLEARED": "",
    "NOTION_PROP_ENTRY_REF": "Transaction-ID",
    "NOTION_BANK_ACCOUNTS_DB_ID": "",
    "NOTION_BANK_ACCOUNT_MAP": "{}",
    "AIRTABLE_ACCESS_TOKEN": "",
    "AIRTABLE_BASE_ID": "",
    "AIRTABLE_TABLE_ID": "",
    "AIRTABLE_FIELD_TITLE": "Name",
    "AIRTABLE_FIELD_AMOUNT": "Amount",
    "AIRTABLE_FIELD_DATE": "Date",
    "AIRTABLE_FIELD_ACCOUNT": "Account",
    "AIRTABLE_FIELD_CURRENCY": "Currency",
    "AIRTABLE_FIELD_PAYEE": "Payee",
    "AIRTABLE_FIELD_NOTES": "Notes",
    "AIRTABLE_FIELD_STATUS": "Status",
    "AIRTABLE_FIELD_CLEARED": "Cleared",
    "AIRTABLE_FIELD_ENTRY_REF": "Entry Reference",
    "SHEETS_SPREADSHEET_ID": "",
    "NOTIFY_EMAIL": "",
    "SMTP_USER": "",
    "SMTP_PASSWORD": "",
    "ACCOUNT_HOLDER_NAME": "",
}

for key, value in reset_values.items():
    text = re.sub(
        rf'^(\s*{re.escape(key)}:\s*).*$',
        rf'\1"{value}"',
        text,
        flags=re.MULTILINE,
    )

compose_path.write_text(text, encoding="utf-8")
PY

  echo "   Done."
else
  echo "   docker-compose.yml not found, skipping."
fi

# ── 5. Restart wizard only (fresh first-run state) ───────────────────────────
if [ "$KEEP_WIZARD_RUNNING" = "1" ]; then
  echo ""
  echo "🚀 Keeping current wizard container running..."
  echo "   SyncBank-wizard left running."
else
  echo ""
  echo "🚀 Starting wizard container only..."
  if docker compose -p sync-bank up -d syncbank-wizard 2>/dev/null; then
    echo "   SyncBank-wizard started."
  else
    echo "   Could not auto-start wizard. Start manually with: docker compose up -d syncbank-wizard"
  fi
fi

# ── 6. Done ───────────────────────────────────────────────────────────────────
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "✅ Reset complete. SyncBank is in a fresh state."
echo "   Wizard is running; bank and actual containers are not started."
echo ""
