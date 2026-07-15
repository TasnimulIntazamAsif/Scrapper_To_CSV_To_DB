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
from datetime import datetime, timedelta
from google.oauth2.service_account import Credentials

from config import settings

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# The OUTPUT sheet's fixed 18-column layout. Order matters: existing sheets rely
# on it, and BOTH writers — the WRITE_TO_SHEET mirror (append_leads) and the
# DB->sheet sync (sync_from_db) — emit exactly these columns, never id/dedup_key.
SHEET_HEADER = [
    "name", "contact_name", "contact_title", "phone", "phone_intl", "whatsapp",
    "email", "emails", "website", "facebook", "instagram", "linkedin",
    "rating", "reviews", "category", "address", "source_query", "scraped_at",
]

# Order of columns written to the OUTPUT sheet by the WRITE_TO_SHEET mirror.
# `area` is appended last (not inserted) so existing sheets keep their column
# alignment; it's persisted purely as informational context (dedup_key no longer
# uses it). NOTE: the DB->sheet sync does NOT write `area` — it uses SHEET_HEADER,
# keeping the output sheet at 18 columns.
OUTPUT_HEADER = SHEET_HEADER + ["area"]

TRUTHY = {"true", "1", "yes", "y", "✓", "✔", "on", "go", "checked"}


def _client():
    creds = Credentials.from_service_account_file(settings.google_sa_json, scopes=SCOPES)
    return gspread.authorize(creds)


def _running_is_stale(updated_at: str, cutoff: timedelta) -> bool:
    """True when a status="running" row should be treated as a dead job.

    A row is stale (retryable) if its updated_at is older than `cutoff`, or if
    updated_at is missing/unparseable. set_status writes updated_at as a naive
    local isoformat timestamp, so we compare against a naive datetime.now().
    """
    if not updated_at:
        return True
    try:
        ts = datetime.fromisoformat(updated_at)
    except ValueError:
        return True
    return datetime.now() - ts > cutoff


class Sheets:
    def __init__(self):
        gc = _client()
        # The INPUT sheet is always the trigger/control plane. The OUTPUT sheet
        # is now an optional mirror — the durable store is Postgres lead_bank —
        # so we only touch it when WRITE_TO_SHEET is on.
        self.input_ws = gc.open_by_key(settings.input_sheet_id).worksheet(settings.input_tab)
        self.output_ws = None
        if settings.write_to_sheet:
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
        if self.output_ws is None:
            return keys
        try:
            records = self.output_ws.get_all_records()  # list of dicts by header
        except Exception:
            return keys
        for r in records:
            keys.add(dedup_key({
                "phone_intl": r.get("phone_intl", ""),
                "email": r.get("email", ""),
                "name": r.get("name", ""),
            }))
        return keys

    def append_leads(self, leads: list):
        if not leads or self.output_ws is None:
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

    def sync_from_db(self, bank) -> int:
        """Append lead_bank rows that aren't already in the OUTPUT sheet.

        This is the ONLY writer to the output sheet while WRITE_TO_SHEET is off,
        and it only ever APPENDS: existing rows are never touched and the sheet
        keeps its 18-column SHEET_HEADER layout (no id/dedup_key/area). It opens
        the output sheet directly (self.output_ws is None when WRITE_TO_SHEET is
        off) and never reads or writes the input sheet. Returns rows appended.
        """
        gc = _client()
        out_book = gc.open_by_key(settings.output_sheet_id)
        try:
            ws = out_book.worksheet(settings.output_tab)
        except gspread.WorksheetNotFound:
            ws = out_book.add_worksheet(settings.output_tab, rows=1000, cols=len(SHEET_HEADER))
            ws.append_row(SHEET_HEADER, value_input_option="RAW")

        # Keys already in the sheet, via the shared phone -> email -> name key
        # (no area/address). fetch_all computes the same key, so a second sync
        # stays idempotent instead of re-appending rows already present.
        present = set()
        for r in ws.get_all_records():
            present.add(dedup_key({
                "phone_intl": r.get("phone_intl", ""),
                "email": r.get("email", ""),
                "name": r.get("name", ""),
            }))

        # New rows only, in SHEET_HEADER order. `emails` arrives from the DB
        # already ' | '-joined (see append_leads / db._row), so it's emitted
        # as-is — no id/dedup_key columns are written.
        new_rows = [
            [str(row.get(col, "") or "") for col in SHEET_HEADER]
            for row in bank.fetch_all()
            if row["dedup_key"] not in present
        ]

        # Append in chunks to respect gspread's per-call size/quota limits.
        appended = 0
        CHUNK = 500
        for i in range(0, len(new_rows), CHUNK):
            batch = new_rows[i:i + CHUNK]
            ws.append_rows(batch, value_input_option="RAW")
            appended += len(batch)
        return appended

    # --- input -------------------------------------------------------------
    def pending_rows(self) -> list:
        """
        Return eligible rows as dicts including their 1-based sheet row number.
        Eligible = trigger truthy AND status != "done" AND status != "running"
        (unless that "running" row is stale — updated_at older than
        STALE_RUNNING_MINUTES — in which case its job is presumed dead and the
        row becomes retryable). "done" rows are always skipped.
        """
        values = self.input_ws.get_all_values()
        if not values:
            return [], {}
        header = [h.strip().lower() for h in values[0]]
        col = {name: header.index(name) for name in header}
        stale_cutoff = timedelta(minutes=settings.stale_running_minutes)
        out = []
        for i, raw in enumerate(values[1:], start=2):  # sheet rows are 1-based; data starts at 2
            def g(name):
                idx = col.get(name)
                return raw[idx].strip() if idx is not None and idx < len(raw) else ""
            trigger = g("trigger").lower() in TRUTHY
            status = g("status").lower()
            if not trigger or status == "done":
                continue
            # A "running" row is protected only while its job is plausibly still
            # alive (recent updated_at); once stale it's retryable.
            if status == "running" and not _running_is_stale(g("updated_at"), stale_cutoff):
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


# --- shared dedup key (single definition; imported by db.py and main.py) ----


def dedup_key(lead: dict) -> str:
    # Three tiers, in precedence order: phone -> email -> name. Neither website
    # nor address is part of the key (chains/franchises share a domain, and two
    # businesses in the same building share an address — both wrongly merge
    # distinct businesses). The name tier is unscoped (no area): DB-side and
    # sheet-side keys must match for sync, and the sheet has no area column.
    # A lead with none of phone/email/name returns "" so the caller skips it
    # (failed extraction) instead of collapsing onto one blank key.
    #
    # gspread's get_all_records() numericises cells, so values read back from a
    # sheet (phone_intl, email, name) may be int/float — coerce to str.
    phone = str(lead.get("phone_intl") or "").strip()
    email = str(lead.get("email") or "").strip().lower()
    name  = str(lead.get("name") or "").strip().lower()
    if phone: return "tel:" + phone
    if email: return "mail:" + email
    if name:  return "name:" + name
    return ""            # no identifying signal — caller must skip
