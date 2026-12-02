"""
Live-check helper for Sheets tool development.

Builds real Sheets and Drive services from the stored workspace-mcp OAuth
credentials so _impl functions can be exercised against a SCRATCH
spreadsheet. Never point this at real sheets (CRM, timesheets, Tiller).

Usage from a script:

    import asyncio
    from scripts.live_sheets import sheets_service, scratch_spreadsheet, delete_spreadsheet

    svc = sheets_service()
    sid = scratch_spreadsheet(svc, "MCP test - phase 3 - delete me")
    try:
        print(asyncio.run(_edit_sheet_structure_impl(svc, sid, ...)))
    finally:
        delete_spreadsheet(sid)
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

DEFAULT_EMAIL = "brandon.biggs@xrnavigation.io"
SCRATCH_PREFIX = "MCP test - "


def _credentials(email: str = DEFAULT_EMAIL) -> Credentials:
    creds_dir = Path(
        os.getenv("WORKSPACE_MCP_CREDENTIALS_DIR")
        or Path.home() / ".google_workspace_mcp" / "credentials"
    )
    data = json.loads((creds_dir / f"{email}.json").read_text(encoding="utf-8"))
    return Credentials(
        token=data.get("token"),
        refresh_token=data["refresh_token"],
        token_uri=data["token_uri"],
        client_id=data["client_id"],
        client_secret=data["client_secret"],
        scopes=data.get("scopes"),
    )


def sheets_service(email: str = DEFAULT_EMAIL):
    return build("sheets", "v4", credentials=_credentials(email), cache_discovery=False)


def drive_service(email: str = DEFAULT_EMAIL):
    return build("drive", "v3", credentials=_credentials(email), cache_discovery=False)


def scratch_spreadsheet(svc, title: str) -> str:
    """Create a scratch spreadsheet. Title must start with 'MCP test - '."""
    if not title.startswith(SCRATCH_PREFIX):
        raise ValueError(f"Scratch spreadsheet titles must start with '{SCRATCH_PREFIX}'.")
    resp = svc.spreadsheets().create(body={"properties": {"title": title}}).execute()
    return resp["spreadsheetId"]


def delete_spreadsheet(spreadsheet_id: str, email: str = DEFAULT_EMAIL) -> None:
    """Delete a scratch spreadsheet; refuses anything not titled 'MCP test - ...'."""
    drive = drive_service(email)
    meta = drive.files().get(fileId=spreadsheet_id, fields="name").execute()
    if not meta["name"].startswith(SCRATCH_PREFIX):
        raise ValueError(f"Refusing to delete '{meta['name']}': not a scratch spreadsheet.")
    drive.files().delete(fileId=spreadsheet_id).execute()
