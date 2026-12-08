"""Shared database + settings + cases. Files starting with _ are helpers, not modules."""
import json
import pathlib
import sqlite3
import time
from typing import Any, Optional

DB_PATH = pathlib.Path(__file__).resolve().parent.parent / "data" / "decipher.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, mod_id INTEGER NOT NULL,
        reason TEXT NOT NULL, created_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS cases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL, num INTEGER NOT NULL, action TEXT NOT NULL,
        user_id INTEGER NOT NULL, mod_id INTEGER NOT NULL, reason TEXT NOT NULL,
        duration INTEGER, created_at INTEGER NOT NULL,
        UNIQUE (guild_id, num));
    -- settings are edited by the web dashboard later; the bot only reads/fills defaults
    CREATE TABLE IF NOT EXISTS settings (
        guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL DEFAULT '{}');
    CREATE TABLE IF NOT EXISTS jailed (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role_ids TEXT NOT NULL,
        reason TEXT NOT NULL, jailed_at INTEGER NOT NULL, expires_at INTEGER,
        PRIMARY KEY (guild_id, user_id));
    CREATE TABLE IF NOT EXISTS tempbans (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id));
    """
)
db.commit()


def now() -> int:
    return int(time.time())


def get_setting(guild_id: int, key: str, default: Any = None) -> Any:
    row = db.execute("SELECT data FROM settings WHERE guild_id=?", (guild_id,)).fetchone()
    return json.loads(row["data"]).get(key, default) if row else default


def set_setting(guild_id: int, key: str, value: Any) -> None:
    row = db.execute("SELECT data FROM settings WHERE guild_id=?", (guild_id,)).fetchone()
    data = json.loads(row["data"]) if row else {}
    data[key] = value
    db.execute(
        "INSERT INTO settings (guild_id, data) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET data=excluded.data",
        (guild_id, json.dumps(data)),
    )
    db.commit()


def create_case(guild_id: int, action: str, user_id: int, mod_id: int, reason: str,
                duration: Optional[int] = None) -> int:
    num = db.execute("SELECT COALESCE(MAX(num), 0) + 1 FROM cases WHERE guild_id=?", (guild_id,)).fetchone()[0]
    db.execute(
        "INSERT INTO cases (guild_id, num, action, user_id, mod_id, reason, duration, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (guild_id, num, action, user_id, mod_id, reason, duration, now()),
    )
    db.commit()
    return num
