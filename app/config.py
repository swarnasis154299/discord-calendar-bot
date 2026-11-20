import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

def env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()

DISCORD_TOKEN = env("DISCORD_TOKEN")
ICS_PATH = Path(env("ICS_PATH", "zoom-event.ics"))
DATABASE_PATH = env("DATABASE_PATH", "data/calendar_bot.sqlite3")
PUBLIC_BASE_URL = env("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
OAUTH_REDIRECT_BASE = env("OAUTH_REDIRECT_BASE", PUBLIC_BASE_URL).rstrip("/")
PORT = int(env("PORT", "8000"))
# Secret part of the Apple/other calendar subscription URL. Set it to keep the
# URL stable across redeploys; if empty, one is generated and kept in the DB.
FEED_TOKEN = env("FEED_TOKEN")

GOOGLE_CLIENT_ID = env("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = env("GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI = env("GOOGLE_REDIRECT_URI", f"{OAUTH_REDIRECT_BASE}/oauth/google/callback")

MICROSOFT_CLIENT_ID = env("MICROSOFT_CLIENT_ID")
MICROSOFT_CLIENT_SECRET = env("MICROSOFT_CLIENT_SECRET")
MICROSOFT_TENANT_ID = env("MICROSOFT_TENANT_ID", "common")
MICROSOFT_REDIRECT_URI = env("MICROSOFT_REDIRECT_URI", f"{OAUTH_REDIRECT_BASE}/oauth/microsoft/callback")

GOOGLE_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/calendar.events",
]
# MSAL adds the reserved scopes (openid, profile, offline_access) itself and
# raises if they are passed explicitly.
MICROSOFT_SCOPES = ["User.Read", "Calendars.ReadWrite"]
