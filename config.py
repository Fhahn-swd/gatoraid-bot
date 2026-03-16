import os
from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GSHEET_SERVICE_ACCOUNT_JSON = os.getenv("GSHEET_SERVICE_ACCOUNT_JSON", "./secrets/service_account.json")

GSHEET_REGISTRY_SPREADSHEET_ID = os.getenv("GSHEET_REGISTRY_SPREADSHEET_ID")
ADMIN_APPROVER_USER_ID = int(os.getenv("ADMIN_APPROVER_USER_ID", "0"))
GOOGLE_OAUTH_TOKEN_JSON = os.getenv("GOOGLE_OAUTH_TOKEN_JSON", "./secrets/google_oauth_token.json")

if not DISCORD_TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in environment/.env")
if not GSHEET_REGISTRY_SPREADSHEET_ID:
    raise RuntimeError("Missing GSHEET_REGISTRY_SPREADSHEET_ID in environment/.env")
if not ADMIN_APPROVER_USER_ID:
    raise RuntimeError("Missing ADMIN_APPROVER_USER_ID in environment/.env")
