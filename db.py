"""
Postgres lead bank — the durable store the pipeline UPSERTs into as each lead
is finalized.

Dedup is enforced by the database, not by pre-reading rows: `dedup_key` carries
a UNIQUE constraint, and every write is an `INSERT ... ON CONFLICT (dedup_key)
DO UPDATE`. Re-scraping the same business therefore enriches missing fields
(prefer non-empty new values) instead of creating a duplicate row.

One short-lived connection per run (opened in `LeadBank()`), autocommit on so
each upsert is persisted the instant the enrichment completes — nothing waits
for the end of the job.
"""

import psycopg

from config import settings
from sheets import dedup_key, SHEET_HEADER   # single source of truth for key + sheet layout

# Columns whose freshly-scraped value should overwrite the stored one only when
# the new value is non-empty (so a later, poorer scrape never wipes good data).
_MERGE_COLS = [
    "name", "contact_name", "contact_title", "phone", "phone_intl", "whatsapp",
    "email", "emails", "website", "facebook", "instagram", "linkedin",
    "rating", "reviews", "category", "address", "source_query",
]

DDL = """
CREATE TABLE IF NOT EXISTS lead_bank (
    id            BIGSERIAL PRIMARY KEY,
    dedup_key     TEXT UNIQUE NOT NULL,
    name          TEXT DEFAULT '',
    contact_name  TEXT DEFAULT '',
    contact_title TEXT DEFAULT '',
    phone         TEXT DEFAULT '',
    phone_intl    TEXT DEFAULT '',
    whatsapp      TEXT DEFAULT '',
    email         TEXT DEFAULT '',
    emails        TEXT DEFAULT '',
    website       TEXT DEFAULT '',
    facebook      TEXT DEFAULT '',
    instagram     TEXT DEFAULT '',
    linkedin      TEXT DEFAULT '',
    rating        TEXT DEFAULT '',
    reviews       TEXT DEFAULT '',
    category      TEXT DEFAULT '',
    address       TEXT DEFAULT '',
    source_query  TEXT DEFAULT '',
    scraped_at    TIMESTAMPTZ DEFAULT now(),
    updated_at    TIMESTAMPTZ DEFAULT now()
);
"""

_INSERT_COLS = ["dedup_key"] + _MERGE_COLS
_PLACEHOLDERS = ", ".join(f"%({c})s" for c in _INSERT_COLS)

# `emails` is a ' | '-joined list, so a plain fill-blanks overwrite would drop
# addresses found in an earlier scrape when a later scrape finds fewer. Instead
# UNION the stored list with the new one: concat both, split on ' | ', trim,
# drop blanks, dedup keeping first-seen order (existing before new), re-join.
# string_agg returns NULL when both are empty, so COALESCE keeps the column ''.
_EMAILS_UPDATE = """emails = (
        SELECT COALESCE(string_agg(e, ' | ' ORDER BY ord), '')
        FROM (
            SELECT trim(x) AS e, min(n) AS ord
            FROM unnest(string_to_array(lead_bank.emails, ' | ')
                     || string_to_array(EXCLUDED.emails, ' | ')) WITH ORDINALITY AS t(x, n)
            WHERE trim(x) <> ''
            GROUP BY trim(x)
        ) d
    )"""


def _update_expr(col: str) -> str:
    if col == "emails":
        return _EMAILS_UPDATE
    # Every other column: keep the new value if non-empty, else keep the old.
    return f"{col} = COALESCE(NULLIF(EXCLUDED.{col}, ''), lead_bank.{col})"


_UPDATE_SET = ",\n    ".join(_update_expr(c) for c in _MERGE_COLS)

# RETURNING (xmax = 0): true when the row was freshly INSERTed, false when the
# ON CONFLICT path UPDATEd an existing row. Lets the caller count new vs. seen.
UPSERT = f"""
INSERT INTO lead_bank ({", ".join(_INSERT_COLS)})
VALUES ({_PLACEHOLDERS})
ON CONFLICT (dedup_key) DO UPDATE SET
    {_UPDATE_SET},
    updated_at = now()
RETURNING (xmax = 0) AS inserted;
"""


# Read-back for the DB->sheet sync. lead_bank has no `area` column, so the sheet's
# 18-column SHEET_HEADER maps 1:1 onto it. scraped_at is TIMESTAMPTZ, so render it
# as text — gspread can't serialize a datetime object.
def _fetch_col(c: str) -> str:
    return "scraped_at::text AS scraped_at" if c == "scraped_at" else c


FETCH_ALL = "SELECT " + ", ".join(_fetch_col(c) for c in SHEET_HEADER) + " FROM lead_bank"


def _row(lead: dict) -> dict:
    """Flatten a lead dict into the exact params the UPSERT expects."""
    row = {"dedup_key": dedup_key(lead)}
    for c in _MERGE_COLS:
        if c == "emails":
            row[c] = " | ".join(lead.get("emails") or [])
        else:
            row[c] = str(lead.get(c, "") or "")
    return row


class LeadBank:
    """Thin per-run wrapper around a single autocommit Postgres connection.

    Not shared across threads — the pipeline finalizes and upserts on the main
    thread (inside the pool's as-completed loop), so one connection per run is
    both sufficient and thread-safe.
    """

    def __init__(self):
        if not settings.database_url:
            raise RuntimeError("DATABASE_URL is not set; cannot reach lead_bank.")
        self.conn = psycopg.connect(settings.database_url, autocommit=True)
        with self.conn.cursor() as cur:
            cur.execute(DDL)

    def upsert(self, lead: dict) -> bool:
        """UPSERT one lead. Returns True if it was a new row, False if updated."""
        with self.conn.cursor() as cur:
            cur.execute(UPSERT, _row(lead))
            return bool(cur.fetchone()[0])

    def fetch_all(self) -> list:
        """Return every lead_bank row as a dict in SHEET_HEADER order, each with
        an added `dedup_key` computed the SAME way Sheets.sync_from_db builds its
        present-set (phone -> email -> name, no area/address) so DB-side and
        sheet-side keys match. Consumed by Sheets.sync_from_db to find rows
        missing from the output sheet; never writes anything.
        """
        rows = []
        with self.conn.cursor() as cur:
            cur.execute(FETCH_ALL)
            cols = [d.name for d in cur.description]
            for rec in cur.fetchall():
                row = {c: ("" if v is None else v) for c, v in zip(cols, rec)}
                row["dedup_key"] = dedup_key({
                    "phone_intl": row.get("phone_intl", ""),
                    "email": row.get("email", ""),
                    "name": row.get("name", ""),
                })
                rows.append(row)
        return rows

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass
