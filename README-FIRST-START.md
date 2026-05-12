# SyncBank - First Start

This package is prepared for a Docker-first install.

Start here first (recommended): https://syncbank.app/onboarding-guide

## Prerequisites
- Docker Desktop installed and running
- Internet connection

## Before install

The expected public setup order is:

1. Create your Enable Banking account
2. Register the SyncBank API application
3. Set redirect URL to `https://syncbank.app/callback`
4. Use `production` mode
5. Download `private.pem`
6. Copy the Application ID
7. Activate the application by linking your bank account on Enable Banking

Only after that should you install and open SyncBank.

## Recommended install

macOS / Linux:

```bash
curl -fsSL syncbank.app/install.sh | bash
```

Windows:

```powershell
irm syncbank.app/install.ps1 | iex
```

Wizard URL: `http://localhost:3030`

The installer:
- downloads the latest release
- installs the app code
- keeps config / secrets outside the code folder
- starts Docker automatically

After install, the first in-app flow is:

1. Activate the license
2. Upload `private.pem` and add the Application ID
3. Enable destinations
4. Connect banks
5. Generate config, sync, and monitor status

## Manual start from terminal
Run from this folder:

```bash
docker compose up -d
```

If you started manually and want native folder picker for CSV:

- macOS/Linux:
```bash
python3 app/host_folder_picker.py --host 0.0.0.0 --port 3041
```
- Windows:
```bat
py -3 app\host_folder_picker.py --host 0.0.0.0 --port 3041
```

## Where data lives

- Code:
  - installer path: `~/.syncbank` on macOS/Linux
  - manual zip: wherever you unzip the package
- Config / secrets:
  - macOS: `~/Library/Application Support/SyncBank`
  - Linux: `~/.local/share/SyncBank`
  - Windows: `%LOCALAPPDATA%\\SyncBank`
- Runtime cache / bank state:
  - Docker named volumes

## Optional config file
If you want custom values (for example port), create `.env` from `.env.example`.

## Stop wizard

```bash
docker compose down
```

## After setup in the wizard
1. Configure Actual + destinations + banks
2. Click **Generate + restart sync** (Step 4)

If automatic restart fails, use the **Restart sync** button in Step 4.

The wizard will generate runtime configuration for your local install and regenerate `docker-compose.yml` from the persisted config.

## Important behavior

- Pending transactions are sent to Actual first.
- Notion, Airtable, Google Sheets, and CSV receive confirmed transactions.
- Re-authorization is expected every 180 days.
- If the app says `No new transactions`, that usually means the last successful sync already covered the current range.
