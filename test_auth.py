import gspread
from google.oauth2.service_account import Credentials
from config import settings

creds = Credentials.from_service_account_file(
    settings.google_sa_json,
    scopes=["https://www.googleapis.com/auth/spreadsheets"])
gc = gspread.authorize(creds)
ws = gc.open_by_key(settings.input_sheet_id).worksheet(settings.input_tab)
print("Connected. First row:", ws.row_values(1))