"""
Central configuration, loaded from environment variables (.env supported).
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Google service account -------------------------------------------
    # Path to the service-account JSON key file. Share BOTH sheets with the
    # service account's client_email (found inside this JSON).
    google_sa_json: str = "service_account.json"

    # --- Sheets ------------------------------------------------------------
    # Spreadsheet IDs are the long string in the sheet URL:
    # https://docs.google.com/spreadsheets/d/<THIS_PART>/edit
    input_sheet_id: str = ""
    input_tab: str = "Input"          # worksheet/tab name of the input sheet
    output_sheet_id: str = ""         # can be the same file as input
    output_tab: str = "Leads"         # worksheet/tab name for results

    # --- Scraper defaults --------------------------------------------------
    max_results: int = 60             # per query
    scrape_emails: bool = True
    headless: bool = True             # headless browser on a server
    slow_mode: bool = False           # bigger random delays (safer vs blocks)
    default_cc: str = "880"           # phone country code (Bangladesh)
    max_workers: int = 10             # concurrent website-enrichment threads

    # --- Poller ------------------------------------------------------------
    poll_interval: int = 20           # seconds between input-sheet scans
    auto_poll: bool = True            # start the background poller on boot

    # --- Server ------------------------------------------------------------
    host: str = "0.0.0.0"
    port: int = 8000


settings = Settings()
