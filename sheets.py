"""
Google Sheets I/O (gspread + service account).

Input sheet columns (header row 1, case-insensitive, any order):
    keyword | area | zip_codes | trigger | status | job_id | result_count | error | updated_at

    - keyword       : e.g. "Pet shop"
    - area          : e.g. "Uttara, Dhaka"
    - zip_codes     : comma-separated, e.g. "1230, 1231" (optional)
    - trigger       : TRUE / yes / 1 / checkbox ticked  -> row is eligible
    - status        : written by us: pending -> running -> done / error
    - job_id/result_count/error/updated_at : written by us

Output sheet: one row per lead, appended. Header is created if missing.
"""

import gspread
from datetime import datetime
from google.oauth2.service_account import Credentials

from config import settings

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Order of columns written to the OUTPUT sheet.
OUTPUT_HEADER = [
    "name", "contact_name", "contact_title", "phone", "phone_intl", "whatsapp",
    "email", "emails", "website", "facebook", "instagram", "linkedin",
    "rating", "reviews", "category", "address", "source_query", "scraped_at",
]

TRUTHY = {"true", "1", "yes", "y", "✓", "✔", "on", "go", "checked"}


def _client():
    creds = Credentials.from_service_account_file(settings.google_sa_json, scopes=SCOPES)
    return gspread.authorize(creds)


class Sheets:
    def __init__(self):
        gc = _client()
        self.input_ws = gc.open_by_key(settings.input_sheet_id).worksheet(settings.input_tab)
        out_book = gc.open_by_key(settings.output_sheet_id)
        try:
            self.output_ws = out_book.worksheet(settings.output_tab)
        except gspread.WorksheetNotFound:
            self.output_ws = out_book.add_worksheet(settings.output_tab, rows=1000, cols=len(OUTPUT_HEADER))
        self._ensure_output_header()

    # --- output ------------------------------------------------------------
    def _ensure_output_header(self):
        first = self.output_ws.row_values(1)
        if [c.lower() for c in first] != OUTPUT_HEADER:
            if not first:
                self.output_ws.append_row(OUTPUT_HEADER, value_input_option="RAW")

    def existing_dedup_keys(self) -> set:
        """Read current output rows and build the set of dedup keys already present."""
        keys = set()
        try:
            records = self.output_ws.get_all_records()  # list of dicts by header
        except Exception:
            return keys
        for r in records:
            keys.add(dedup_key({
                "website": r.get("website", ""),
                "phone_intl": r.get("phone_intl", ""),
                "name": r.get("name", ""),
                "address": r.get("address", ""),
            }))
        return keys

    def append_leads(self, leads: list):
        if not leads:
            return
        rows = []
        now = datetime.now().isoformat(timespec="seconds")
        for lead in leads:
            row = []
            for col in OUTPUT_HEADER:
                if col == "emails":
                    row.append(" | ".join(lead.get("emails") or []))
                elif col == "scraped_at":
                    row.append(now)
                else:
                    row.append(lead.get(col, "") or "")
            rows.append(row)
        self.output_ws.append_rows(rows, value_input_option="RAW")

    # --- input -------------------------------------------------------------
    def pending_rows(self) -> list:
        """
        Return eligible rows as dicts including their 1-based sheet row number.
        Eligible = trigger truthy AND status not in (running, done).
        """
        values = self.input_ws.get_all_values()
        if not values:
            return [], {}
        header = [h.strip().lower() for h in values[0]]
        col = {name: header.index(name) for name in header}
        out = []
        for i, raw in enumerate(values[1:], start=2):  # sheet rows are 1-based; data starts at 2
            def g(name):
                idx = col.get(name)
                return raw[idx].strip() if idx is not None and idx < len(raw) else ""
            trigger = g("trigger").lower() in TRUTHY
            status = g("status").lower()
            if not trigger or status in ("running", "done"):
                continue
            out.append({
                "row": i,
                "keyword": g("keyword"),
                "area": g("area"),
                "zip_codes": g("zip_codes"),
            })
        return out, col

    def _col_letter(self, index0: int) -> str:
        n, s = index0 + 1, ""
        while n:
            n, r = divmod(n - 1, 26)
            s = chr(65 + r) + s
        return s

    def set_status(self, row: int, col_map: dict, status: str,
                   job_id: str = "", result_count=None, error: str = ""):
        """Write status/job_id/result_count/error/updated_at cells if those columns exist."""
        now = datetime.now().isoformat(timespec="seconds")
        updates = {"status": status, "updated_at": now}
        if job_id:
            updates["job_id"] = job_id
        if result_count is not None:
            updates["result_count"] = result_count
        updates["error"] = error
        for name, val in updates.items():
            idx = col_map.get(name)
            if idx is None:
                continue
            a1 = f"{self._col_letter(idx)}{row}"
            self.input_ws.update_acell(a1, val)


# --- shared dedup key (mirrors the scraper/db logic) -----------------------

import re


def dedup_key(lead: dict) -> str:
    # gspread's get_all_records() numericises cells, so values read back from
    # the output sheet (phone_intl, name, address, website) may be int/float,
    # not str. Coerce every field to str before concatenating.
    web = str(lead.get("website") or "").strip().lower()
    if web:
        m = re.sub(r"^https?://(www\.)?", "", web).split("/")[0]
        if m:
            return "web:" + m
    phone_intl = str(lead.get("phone_intl") or "").strip()
    if phone_intl:
        return "tel:" + phone_intl
    name = str(lead.get("name") or "").strip().lower()
    addr = str(lead.get("address") or "").strip().lower()[:40]
    return "na:" + name + "|" + addr
