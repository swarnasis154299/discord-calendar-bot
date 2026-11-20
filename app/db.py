import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from app.config import DATABASE_PATH

@contextmanager
def connect():
    """Open a connection, commit on success / roll back on error, always close."""
    path = Path(DATABASE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()

def init_db():
    with connect() as db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS oauth_states (
            state TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            discord_user_id TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            code_verifier TEXT,
            auth_url TEXT,
            guild_id TEXT,
            channel_id TEXT
        );
        CREATE TABLE IF NOT EXISTS connections (
            discord_user_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            account_email TEXT,
            token_json TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (discord_user_id, provider)
        );
        CREATE TABLE IF NOT EXISTS deliveries (
            discord_user_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            event_uid TEXT NOT NULL,
            provider_event_id TEXT,
            status TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (discord_user_id, provider, event_uid)
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS panels (
            message_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            guild_id TEXT
        );
        """)
        # Migrate databases created before code_verifier existed.
        cols = {r["name"] for r in db.execute("PRAGMA table_info(oauth_states)")}
        if "code_verifier" not in cols:
            db.execute("ALTER TABLE oauth_states ADD COLUMN code_verifier TEXT")
        for col in ("auth_url", "guild_id", "channel_id"):
            if col not in cols:
                db.execute(f"ALTER TABLE oauth_states ADD COLUMN {col} TEXT")
        # Drop stale login states.
        db.execute("DELETE FROM oauth_states WHERE created_at < ?", (int(time.time()) - 3600,))
