#!/usr/bin/env python3
"""Host-side folder picker helper for Docker-based wizard UI.

Runs on the host (not in Docker) and exposes:
  - GET /api/health
  - GET /api/pick-folder
  - POST /api/open-folder

The wizard frontend can call this helper on localhost to open the native
folder picker while keeping the main wizard runtime in Docker.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
from pathlib import Path
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ALLOWED_ORIGINS = {
    "http://127.0.0.1:3030",
    "http://localhost:3030",
}


def pick_folder(prompt: str) -> tuple[bool, str]:
    system = platform.system().lower()

    if system == "darwin":
        safe_prompt = prompt.replace('"', '\\"')
        cmd = [
            "osascript",
            "-e",
            f'POSIX path of (choose folder with prompt "{safe_prompt}")',
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            folder = (result.stdout or "").strip().rstrip("/")
            return (bool(folder), folder or "No folder selected.")
        err = (result.stderr or "").strip() or "No folder selected."
        return (False, err)

    if system == "windows":
        # Uses WinForms folder browser.
        ps_script = r"""
Add-Type -AssemblyName System.Windows.Forms | Out-Null
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = "Choose where to save transactions.csv"
$dialog.ShowNewFolderButton = $true
if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
  Write-Output $dialog.SelectedPath
} else {
  exit 1
}
""".strip()
        cmd = ["powershell", "-NoProfile", "-Command", ps_script]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            folder = (result.stdout or "").strip().replace("\\", "/").rstrip("/")
            return (bool(folder), folder or "No folder selected.")
        err = (result.stderr or "").strip() or "No folder selected."
        return (False, err)

    # Linux fallback: try zenity first (if available)
    zenity_cmd = ["zenity", "--file-selection", "--directory", f"--title={prompt}"]
    try:
        result = subprocess.run(zenity_cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            folder = (result.stdout or "").strip().rstrip("/")
            return (bool(folder), folder or "No folder selected.")
    except Exception:
        pass
    return (False, "Native folder picker is not available on this system.")


def open_folder(folder: str) -> tuple[bool, str]:
    target = Path(str(folder or "").strip()).expanduser()
    if not str(target):
        return (False, "Folder path is required.")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return (False, f"Cannot access folder: {exc}")

    system = platform.system().lower()
    try:
        if system == "darwin":
            result = subprocess.run(["open", str(target)], capture_output=True, text=True, timeout=15)
            if result.returncode == 0:
                return (True, str(target))
            return (False, (result.stderr or "Could not open folder.").strip())
        if system == "windows":
            os.startfile(str(target))  # type: ignore[attr-defined]
            return (True, str(target))
        opener = "xdg-open"
        result = subprocess.run([opener, str(target)], capture_output=True, text=True, timeout=15)
        if result.returncode == 0:
            return (True, str(target))
        return (False, (result.stderr or "Could not open folder.").strip())
    except Exception as exc:
        return (False, f"Could not open folder: {exc}")


class PickerHandler(BaseHTTPRequestHandler):
    server_version = "SyncBankHostPicker/1.0"

    def _allowed_origin(self) -> str:
        origin = str(self.headers.get("Origin", "")).strip()
        if origin in ALLOWED_ORIGINS:
            return origin
        return "*"

    def _send_json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", self._allowed_origin())
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", self._allowed_origin())
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/health":
            self._send_json({"ok": True})
            return
        if path == "/api/pick-folder":
            ok, value = pick_folder("Choose where to save transactions.csv")
            if ok:
                self._send_json({"ok": True, "folder": value})
            else:
                self._send_json({"ok": False, "error": value})
            return
        self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/api/open-folder":
            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(max(length, 0))
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            payload = {}
        folder = str((payload or {}).get("folder", "")).strip()
        ok, value = open_folder(folder)
        if ok:
            self._send_json({"ok": True, "folder": value})
        else:
            self._send_json({"ok": False, "error": value})


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Host folder picker helper")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3041)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    server = ThreadingHTTPServer((args.host, args.port), PickerHandler)
    print(f"Host folder picker running on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
