from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, List, Optional

import gspread
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials


SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def _sanitize_worksheet_title(title: str) -> str:
    # Google Sheets tab restrictions: max 100 chars, no : \ / ? * [ ]
    bad = [":", "\\", "/", "?", "*", "[", "]"]
    for ch in bad:
        title = title.replace(ch, " ")
    title = " ".join(title.split())
    return title[:100] if title else "Unnamed"


DEFAULT_HEADER = [
    "timestamp_est",
    "run_start_est",
    "guild_id",
    "guild_name",
    "channel_name",
    "user_id",
    "user_name",
    "new_run",
    "difficulty",
    "entered_guild_name",
    "gold",
    "cut_community",
    "cut_guild_cut",
    "cut_ad_cut",
    "notes",
    "run_status",
    "run_id",
]


REGISTRY_HEADER = [
    "user_id",
    "user_name",
    "spreadsheet_id",
    "spreadsheet_url",
    "created_utc",
]


class SheetsLogger:
    """
    OAuth-based SheetsLogger:
    - Each Discord user gets their own spreadsheet (workbook).
    - Inside that spreadsheet, each 'entered guild name' is a tab (worksheet).
    - A central registry spreadsheet stores mapping user_id -> spreadsheet_id.
    """

    def __init__(self, oauth_token_path: str, registry_spreadsheet_id: str):
        self.oauth_token_path = oauth_token_path

        creds = Credentials.from_authorized_user_file(oauth_token_path, scopes=SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(oauth_token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())

        self.client = gspread.authorize(creds)
        self.registry = self.client.open_by_key(registry_spreadsheet_id)

        try:
            self.registry_ws = self.registry.worksheet("registry")
        except gspread.WorksheetNotFound:
            self.registry_ws = self.registry.add_worksheet(title="registry", rows=1000, cols=10)
            self.registry_ws.update("A1", [REGISTRY_HEADER])

    # -----------------------------
    # Registry helpers
    # -----------------------------
    def is_user_registered(self, user_id: int) -> bool:
        return self._find_user_spreadsheet_id(user_id) is not None

    def get_user_spreadsheet_id(self, user_id: int) -> Optional[str]:
        return self._find_user_spreadsheet_id(user_id)

    def _ensure_registry_header(self):
        existing = self.registry_ws.row_values(1)
        if not existing or [c.strip() for c in existing[: len(REGISTRY_HEADER)]] != REGISTRY_HEADER:
            self.registry_ws.update("A1", [REGISTRY_HEADER])

    def _find_user_spreadsheet_id(self, user_id: int) -> Optional[str]:
        self._ensure_registry_header()
        records = self.registry_ws.get_all_records()
        uid = str(user_id)
        for r in records:
            if str(r.get("user_id", "")).strip() == uid:
                sid = str(r.get("spreadsheet_id", "")).strip()
                return sid if sid else None
        return None

    def _register_user_sheet(self, user_id: int, user_name: str, spreadsheet_id: str, spreadsheet_url: str):
        created_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.registry_ws.append_row(
            [str(user_id), user_name, spreadsheet_id, spreadsheet_url, created_utc],
            value_input_option="RAW",
        )

    # -----------------------------
    # User spreadsheet + tabs
    # -----------------------------
    def get_or_create_user_spreadsheet(self, user_id: int, user_name: str) -> gspread.Spreadsheet:
        sid = self._find_user_spreadsheet_id(user_id)
        if sid:
            return self.client.open_by_key(sid)

        title = f"Discord Runs - {user_name} ({user_id})"
        ss = self.client.create(title)

        self._register_user_sheet(
            user_id=user_id,
            user_name=user_name,
            spreadsheet_id=ss.id,
            spreadsheet_url=ss.url,
        )
        return ss

    # --- OLD behavior (kept for compatibility) ---
    def get_or_create_guild_tab(self, user_spreadsheet: gspread.Spreadsheet, guild_name: str, guild_id: int):
        tab_title = _sanitize_worksheet_title(f"{guild_name} ({guild_id})")
        return self._get_or_create_tab(user_spreadsheet, tab_title)

    # --- NEW behavior (what you want) ---
    def get_or_create_entered_guild_tab(self, user_spreadsheet: gspread.Spreadsheet, entered_guild_name: str):
        """
        Tab is based on the *entered* guild name (e.g., 'Test Guild 3').
        Same name -> same tab; new name -> new tab.
        """
        tab_title = _sanitize_worksheet_title(entered_guild_name.strip())
        return self._get_or_create_tab(user_spreadsheet, tab_title)

    def get_entered_guild_tab_if_exists(self, user_spreadsheet: gspread.Spreadsheet, entered_guild_name: str):
        tab_title = _sanitize_worksheet_title(entered_guild_name.strip())
        try:
            ws = user_spreadsheet.worksheet(tab_title)
            self.ensure_header(ws)
            return ws
        except gspread.WorksheetNotFound:
            return None

    def _get_or_create_tab(self, user_spreadsheet: gspread.Spreadsheet, tab_title: str):
        try:
            ws = user_spreadsheet.worksheet(tab_title)
        except gspread.WorksheetNotFound:
            ws = user_spreadsheet.add_worksheet(
                title=tab_title,
                rows=1000,
                cols=max(30, len(DEFAULT_HEADER)),
            )
            self.ensure_header(ws)

        self.ensure_header(ws)
        return ws

    def ensure_header(self, ws, header: List[str] = DEFAULT_HEADER):
        existing = ws.row_values(1)
        if not existing or all(c.strip() == "" for c in existing):
            ws.update("A1", [header])
            self._style_header(ws)
            return

        existing_trimmed = [c.strip() for c in existing[: len(header)]]
        if existing_trimmed != header:
            ws.update("A1", [header])
        self._style_header(ws)

    def _style_header(self, ws):
        # Best effort styling: keep logging robust even if formatting call fails.
        try:
            ws.freeze(rows=1)
            ws.format(
                "A1:Q1",
                {
                    "textFormat": {"bold": True, "foregroundColor": {"red": 0.0, "green": 0.0, "blue": 0.0}},
                    "horizontalAlignment": "CENTER",
                },
            )
            ws.format("A1:G1", {"backgroundColor": {"red": 0.81, "green": 0.89, "blue": 0.95}})
            ws.format("H1:K1", {"backgroundColor": {"red": 1.0, "green": 0.95, "blue": 0.8}})
            ws.format("L1:N1", {"backgroundColor": {"red": 0.84, "green": 0.93, "blue": 0.84}})
            ws.format("O1:Q1", {"backgroundColor": {"red": 0.9, "green": 0.9, "blue": 0.9}})
        except Exception:
            pass

    def append_run(self, ws, row: List[Any]):
        ws.append_row(row, value_input_option="USER_ENTERED")
