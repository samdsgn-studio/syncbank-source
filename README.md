# SyncBank

Automatically sync your bank transactions to [Actual Budget](https://actualbudget.org/) using [Enable Banking](https://enablebanking.com/).

Official onboarding guide: https://syncbank.app/onboarding-guide

- Imports confirmed transactions as **cleared**
- Imports pending transactions as **uncleared** -- categorise them immediately
- When a pending transaction confirms, it is automatically matched and cleared in place (no duplicates, your category is preserved)
- Optional mirror to a Notion database (create/update per transaction)
- Renewal reminder support for expiring bank sessions

> **Why Enable Banking?** GoCardless (formerly Nordigen) stopped accepting new account registrations in July 2025. Enable Banking offers a free restricted tier that works for personal use.

---

## Requirements

- Docker and Docker Compose
- A free [Enable Banking](https://enablebanking.com/) account
- A self-hosted [Actual Budget](https://actualbudget.org/) instance

## Onboarding overview

The public onboarding flow is:

1. Create an Enable Banking account
2. Register your SyncBank API application
3. Download `private.pem` and copy the Application ID
4. Activate the application by linking your bank account on Enable Banking
5. Install SyncBank
6. Open the wizard on port `3030`
7. Activate the app, connect banks and destinations, then schedule sync

## Enable Banking setup

Before installing SyncBank, prepare your Enable Banking application exactly like the onboarding guide:

1. Sign up at [enablebanking.com](https://enablebanking.com/).
2. Create a new application.
3. Use these values:
   - Application name: `Syncbank`
   - Redirect URL: `https://syncbank.app/callback`
   - Description: `Sync your transactions inside your favorite app`
   - Privacy URL: `https://syncbank.app/privacy`
   - Terms URL: `https://syncbank.app/terms`
4. Set the application environment to `production`.
5. Download your `private.pem` and keep your Application ID ready.
6. On Enable Banking, open the application page and use **Activate by linking accounts** before you add the bank inside SyncBank.

Sandbox mode is not enough for real transaction fetches in SyncBank.

## Install options

### Recommended: terminal installer

Prefer the onboarding guide first: https://syncbank.app/onboarding-guide

macOS / Linux:

```bash
curl -fsSL syncbank.app/install.sh | bash
```

Windows:

```powershell
irm syncbank.app/install.ps1 | iex
```

What the installer does:

1. Downloads the latest release zip
2. Installs the app code
3. Preserves user config and secrets outside the code folder
4. Starts Docker with `docker compose up -d`
5. Opens `http://localhost:3030`

### Manual install (.zip)

Download the latest package from:

- `https://syncbank.app/downloads/latest.zip`

Then unzip it wherever you want and run:

```bash
docker compose up -d
```

The manual package keeps the code where you unzipped it, but runtime data still persists outside the code folder.

## Storage model

SyncBank now separates code, config, and runtime state:

- Code:
  - installer path: `~/.syncbank` on macOS/Linux
  - manual zip: wherever you unzip the package
- Persistent config / secrets:
  - macOS: `~/Library/Application Support/SyncBank`
  - Linux: `~/.local/share/SyncBank`
  - Windows: `%LOCALAPPDATA%\\SyncBank`
- Runtime transaction/cache state:
  - Docker named volumes

This means updates can replace the app code without overwriting licence files, OAuth tokens, PEM keys, or bank runtime data.

---

## Wizard setup

If you are developing locally from the repository, start the wizard from this folder:

```bash
docker compose up -d
```

This opens `http://127.0.0.1:3030` and gives you the same 5-step flow used in the public onboarding:

1. Activate the SyncBank license
2. Upload `private.pem` and add your Enable Banking Application ID
3. Enable destinations such as Actual, Notion, Airtable, Google Sheets, or CSV
4. Generate config and restart sync
5. Monitor status, logs, and future re-authorizations

Inside the wizard, the expected operator flow is:

1. Add Actual credentials and any destinations you want.
2. Add the bank inside Step 2 only after it has already been linked on Enable Banking.
3. Approve read-only access.
4. Pick the exact bank account if the connector returns multiple accounts.
5. Set your initial sync date and let SyncBank start the first fetch immediately.

The wizard keeps the primary setup minimal:

- no manual Actual account mapping in the main UI
- no SMTP username, password, or host in the wizard path
- optional Google login inside the wizard for Google Sheets sync
- the Google Sheets section can save Google OAuth client credentials locally for this install (JSON upload or client ID + secret), so they do not need to live in the repository
- renewal reminders are handled through SMTP, and the wizard still generates a local calendar reminder file as a fallback
- if `.env*` files or an existing `docker-compose.yml` already contain your SyncBank settings, the wizard preloads them from disk
- the Actual account name is generated automatically from the connected bank account name
- one bank row becomes one SyncBank service
- the bank connector list loads directly from Enable Banking, so you do not need to guess the exact bank name
- if a bank returns multiple accounts, you only pick which bank account to sync

The wizard persists config and secrets outside the repository, then regenerates `docker-compose.yml` from `config.json`.

If Google auth is configured for this install, the wizard lets you click `Continue with Google` once and then uses that Google account for Google Sheets sync. Renewal reminders are handled by SMTP from Step 1, and the result page also gives you a downloadable `syncbank-renewals.ics` file as a fallback.

To enable the Google button in the wizard, add one of these before running `python3 app/setup_wizard.py`:

- `google-oauth-client.json` in the repository root, using the standard Google OAuth desktop/web client format
- both `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` in your environment

For multiple banks, the wizard keeps numbered backend slots such as `Bank 1`, `Bank 2`, while preserving the real connector names you entered, for example `Bank 1 = Hello Bank`.

### Optional: stable public callback URL

If you want one fixed redirect URL for all users (instead of per-user localhost callback), deploy the Cloudflare Worker in [`app/callback/`](app/callback/README.md) and set:

```env
EB_PUBLIC_REDIRECT_URL=https://syncbank.app/callback
```

With `EB_PUBLIC_REDIRECT_URL` configured, the wizard uses that public callback as the primary redirect (Klartion-style), while embedding each user's local callback URL in `state`.

Then restart the wizard container:

```bash
docker restart SyncBank-wizard
```

Keep using the manual setup below if you want an embedded Actual Budget service or lower-level control over the compose file.

---

## Manual setup

### 1. Create an Enable Banking application

1. Sign up at [enablebanking.com](https://enablebanking.com/)
2. Go to **Applications** and create a new application in `production` mode
3. Set callback URL to `https://syncbank.app/callback`
4. Download your **private key** (`private.pem`)
5. Note your **Application ID** (a UUID shown on the dashboard)

### 2. Clone this repo

```bash
git clone https://github.com/samdsgn-studio/syncbank-app.git
cd syncbank-app
```

### 3. Add your private key

```bash
mkdir -p "$HOME/Library/Application Support/SyncBank"   # macOS
cp /path/to/your/private.pem "$HOME/Library/Application Support/SyncBank/private.pem"
```

On Linux, use `~/.local/share/SyncBank/private.pem`. On Windows, use `%LOCALAPPDATA%\\SyncBank\\private.pem`.

### 4. Authorise your bank account

Install the dependencies and run the setup script:

```bash
pip install requests PyJWT cryptography
EB_APPLICATION_ID=your-app-id python3 dosetup.py
```

The script will:
1. Open an authorisation URL -- open it in your browser
2. Log in to your bank and approve access
3. Paste the redirect URL back into the terminal
4. Save your session to `Data/bank-1/state.json`

**For banks other than Revolut:**

```bash
EB_APPLICATION_ID=your-app-id \
EB_BANK_NAME="Monzo" \
EB_BANK_COUNTRY="GB" \
python3 dosetup.py
```

See [Enable Banking's connector list](https://enablebanking.com/connectors/) for supported banks and country codes.

## FAQ notes

These points should stay aligned with the public onboarding guide:

- Pending transactions go to Actual first and are sent to other destinations only after confirmation.
- `429` means the provider temporarily rate-limited requests.
- `No new transactions` usually means there was nothing new since the last successful sync.
- Re-authorization is expected roughly every 180 days.
- If transactions are missing in Notion, first check destination enablement, token/database validation, sharing, and required mapping fields.

### 5. Configure docker-compose.yml

SyncBank now treats `config.json` as the source of truth and regenerates `docker-compose.yml` from it, but the compose file still remains the bootstrap entrypoint for `docker compose up -d`.

For manual low-level setup, make sure the compose environment points at the external config path and fill in your values:

```yaml
ACTUAL_URL: "http://actual-budget:5006"
ACTUAL_PASSWORD: "your-actual-password"
ACTUAL_SYNC_ID: "your-sync-id"        # Settings > Show advanced settings > Sync ID
ACTUAL_ACCOUNT: "Hello Bank"          # Exact name of the destination account in Actual Budget
EB_APPLICATION_ID: "your-app-id"
```

**Recommended:** set `ACCOUNT_HOLDER_NAME` to your name as it appears on bank transfers (e.g. `"John Doe,JOHN DOE"`). This ensures incoming transfers and card refunds show the correct payee instead of your own name.

### Optional: also sync transactions to Notion

1. Create a Notion integration and copy the internal integration token.
2. Create a database and share it with that integration.
3. Add at least these properties (exact names by default):
   - `Name` (Title)
   - `External ID` (Rich text)
   - `Date` (Date)
   - `Amount` (Number)
   - `Payee` (Rich text)
   - `Notes` (Rich text)
   - `Status` (Select, include at least `PDNG` and `BOOK`)
   - `Account` (Rich text)
   - `Cleared` (Checkbox)
   - `Entry Reference` (Rich text)
4. Set these env vars in `docker-compose.yml`:

```yaml
NOTION_API_KEY: "secret_xxx"
NOTION_DATABASE_ID: "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
```

If your property names are different, set the `NOTION_PROP_*` overrides.

**If Actual Budget is on a Docker network**, uncomment the `networks` section and adjust to match your setup.

### 6. Start the container

```bash
docker compose up -d
docker compose logs -f
```

You should see:

```
[INFO] Starting scheduler (every 6h)
[INFO] Starting sync...
[INFO] Fetched 12 transactions from Enable Banking
[INFO] Done: 12 added, 0 confirmed, 0 skipped
```

---

## How pending transactions work

| Stage | What happens |
|---|---|
| Transaction appears as pending | Imported into Actual as **uncleared** |
| You categorise and rename it in Actual | Your changes are saved |
| Transaction confirms (usually 1-3 days) | Automatically flipped to **cleared** |

You can safely edit the category, payee, and notes on a pending transaction. Matching uses **date and amount** -- avoid changing either of those.

---

## Session renewal (every 180 days)

Enable Banking sessions expire after 180 days (a PSD2 requirement). The current setup flow handles renewal reminder emails through SMTP, and it always generates a local calendar reminder file as a fallback.

To renew:

```bash
python3 app/setup_wizard.py
```

or keep using the original terminal flow:

```bash
EB_APPLICATION_ID=your-app-id python3 dosetup.py
docker compose restart
```

---

## Release workflow

When you change the product and want to publish a new version:

1. Update `version.json`
2. Build the release bundle
3. Publish the new release files to R2

```bash
bash scripts/build-release-bundle.sh
bash scripts/publish-release.sh
```

This updates:

- `install.sh`
- `install.ps1`
- `releases/latest.json`
- `downloads/latest.zip`
- `downloads/syncbank-vX.Y.Z.zip`

The public domain paths still need Cloudflare Pages routing to be attached when the site migration is complete.

---

## Configuration reference

| Variable | Required | Default | Description |
|---|---|---|---|
| `ACTUAL_URL` | Yes | | URL of your Actual Budget instance |
| `ACTUAL_PASSWORD` | Yes | | Actual Budget password |
| `ACTUAL_SYNC_ID` | Yes | | Sync ID from Actual Budget settings |
| `ACTUAL_ACCOUNT` | Yes | | Exact destination account name in Actual Budget |
| `EB_APPLICATION_ID` | Yes | | Enable Banking application ID |
| `SYNC_INTERVAL_HOURS` | No | `6` | How often to sync |
| `NOTION_API_KEY` | No | | Notion internal integration token; enables Notion sync when paired with `NOTION_DATABASE_ID` |
| `NOTION_DATABASE_ID` | No | | Target Notion database ID |
| `NOTION_PROP_TITLE` | No | `Name` | Title property name in Notion |
| `NOTION_PROP_EXTERNAL_ID` | No | `External ID` | Unique transaction key property (rich text) |
| `NOTION_PROP_DATE` | No | `Date` | Date property name |
| `NOTION_PROP_AMOUNT` | No | `Amount` | Number property name |
| `NOTION_PROP_PAYEE` | No | `Payee` | Payee property name |
| `NOTION_PROP_NOTES` | No | `Notes` | Notes property name |
| `NOTION_PROP_STATUS` | No | `Status` | Status/select property name |
| `NOTION_PROP_ACCOUNT` | No | `Account` | Account property name |
| `NOTION_PROP_CLEARED` | No | `Cleared` | Checkbox property name |
| `NOTION_PROP_ENTRY_REF` | No | `Entry Reference` | Entry reference property name |
| `ACCOUNT_HOLDER_NAME` | No | | Your name as it appears on transfers, comma-separated. Used to correctly identify payees on incoming transfers and refunds. |
| `NOTIFY_EMAIL` | No | | Email address for session expiry alerts |
| `GMAIL_TOKEN_FILE` | No | `/data/gmail-oauth.json` | Google OAuth token file used for Google Sheets sync |
| `SMTP_HOST` | No | | SMTP server hostname |
| `SMTP_PORT` | No | `587` | SMTP server port |
| `SMTP_USER` | No | | SMTP username |
| `SMTP_PASS` | No | | SMTP password (use app-specific password) |

---

## Troubleshooting

**Transactions not importing**
- Check `docker compose logs` for errors
- Verify your session is valid: `cat Data/bank-1/state.json` -- check `eb_session_expiry`
- If expired, re-run `app/setup_wizard.py` or `dosetup.py`

**Incoming transfers showing your own name as payee**
- Set `ACCOUNT_HOLDER_NAME` in `.env` or `docker-compose.yml` to your name as it appears on bank transfers

**Duplicate transactions**
- Should not happen with the current setup
- If you see duplicates, open an issue

**Session expired**
- Re-run `app/setup_wizard.py` or `dosetup.py`, then restart the container

**Container keeps restarting**
- Usually means Actual Budget is unreachable -- verify `ACTUAL_URL` and that the container is running

**FAQ: How do I create an Airtable token that works with SyncBank?**
- Open Airtable `Developer hub -> Personal access tokens -> Create token`
- Name token something obvious, for example `SyncBank`
- Add these scopes:
  - `data.records:read`
  - `data.records:write`
  - recommended: `schema.bases:read`
- Do **not** add `schema.bases:write` unless you want API clients to create or change Airtable tables/fields
- Under **Access**, add the exact base you want SyncBank to write into. Correct scopes alone are not enough if the base is not included as a resource
- Use an Airtable user that can edit records in that base. Read-only access will not work
- In SyncBank's Airtable card, paste:
  - PAT into `Airtable personal access token`
  - base ID starting with `app`
  - table ID starting with `tbl`
  - field IDs starting with `fld`, or exact field names if your schema is stable
- If Airtable returns `INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND`, check four things first: token scopes, token base access, base/table IDs, and your Airtable permission level on that base
- Official Airtable guides:
  - PAT creation: [Creating personal access tokens](https://support.airtable.com/docs/creating-personal-access-tokens)
  - Airtable IDs: [Finding Airtable IDs](https://support.airtable.com/docs/finding-airtable-ids)

---

## How it works

```
Enable Banking API
       |
       | (scheduled sync)
       v
   sync.py
       |
       |-- PDNG transactions --> Actual Budget (uncleared)
       |                              |
       |                         You categorise
       |
       |-- BOOK transactions --> match pending by date+amount
                                      |
                                 flip to cleared
                                 update payee name
       |
       |-- Optional upsert -------> Notion database
```

Enable Banking acts as a PSD2-compliant connector between your bank and this script. Your bank credentials never leave Enable Banking -- this script only receives a session token.

---

## Supported banks

Any bank supported by Enable Banking should work. Full list here: https://enablebanking.com/open-banking-apis

Tested with:
- Revolut (PT, GB)

If you test with another bank, please open a PR to add it to this list.

---

## License

MIT
