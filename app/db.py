"""Tiny SQLite data layer (no ORM)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    original_name TEXT,
    kind TEXT NOT NULL,              -- image | video | audio
    description TEXT DEFAULT '',
    tags TEXT DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS competitors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    snapshot TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- competitors | trends
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_stats (
    day TEXT PRIMARY KEY,            -- YYYY-MM-DD (UTC), one snapshot per day
    followers INTEGER,
    follows INTEGER,
    media_count INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ig_media (   -- every post on the account, also ones made outside the app
    id TEXT PRIMARY KEY,
    caption TEXT DEFAULT '',
    media_type TEXT,
    product_type TEXT,
    permalink TEXT,
    timestamp TEXT,
    like_count INTEGER DEFAULT 0,
    comments_count INTEGER DEFAULT 0,
    thumb_url TEXT,
    insights TEXT,
    post_id INTEGER,
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS comments (
    id TEXT PRIMARY KEY,
    media_id TEXT,
    username TEXT,
    text TEXT,
    timestamp TEXT,
    replied INTEGER DEFAULT 0,       -- we answered it (in the app or on Instagram)
    our_reply TEXT,
    hidden INTEGER DEFAULT 0,
    suggestion TEXT,                 -- AI-suggested reply, waiting for you
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS dm_threads (
    id TEXT PRIMARY KEY,
    username TEXT,
    user_id TEXT,
    updated_time TEXT,
    last_from_me INTEGER DEFAULT 0,  -- 0 = they wrote last, waiting for an answer
    messages TEXT,                   -- newest last
    suggestion TEXT,
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL,              -- user | assistant
    content TEXT NOT NULL,
    ideas TEXT DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    content TEXT NOT NULL,
    targets TEXT DEFAULT '[]',       -- posts | replies | agent | research
    enabled INTEGER DEFAULT 1,
    source TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS channels (    -- connected extra platforms (one account each)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL UNIQUE,   -- linkedin | tiktok
    name TEXT,
    auth TEXT NOT NULL,              -- tokens and ids (JSON)
    connected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS crossposts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    caption TEXT NOT NULL,
    options TEXT DEFAULT '{}',       -- e.g. TikTok privacy_level chosen by the owner
    status TEXT NOT NULL DEFAULT 'pending', -- pending | publishing | published | failed
    remote_id TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    published_at TEXT,
    UNIQUE(post_id, platform)
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_type TEXT NOT NULL,         -- image | carousel | reel
    brief TEXT DEFAULT '',
    caption TEXT DEFAULT '',
    hashtags TEXT DEFAULT '[]',
    media_ids TEXT DEFAULT '[]',
    reel_scenes TEXT DEFAULT '[]',
    audio_id INTEGER,
    video_filename TEXT,
    status TEXT NOT NULL DEFAULT 'draft', -- draft | approved | publishing | published | failed
    scheduled_at TEXT,
    ig_media_id TEXT,
    error TEXT,
    created_at TEXT NOT NULL
);
"""

JSON_FIELDS = {"auth", "options", "targets", "messages", "ideas", "suggestion", "tags", "snapshot", "data", "hashtags", "media_ids", "reel_scenes", "quality", "hook_options",
               "insights"}

# Columns added after the first release; created on startup if an older database is missing them.
MIGRATIONS = {
    "media": {"children_visible": "INTEGER DEFAULT 0", "consent": "INTEGER DEFAULT 0",
              "source": "TEXT DEFAULT 'upload'", "source_key": "TEXT", "duration": "REAL", "thumb": "TEXT"},
    "posts": {"quality": "TEXT", "hook_options": "TEXT DEFAULT '[]'", "insights": "TEXT",
              "insights_at": "TEXT", "music_reason": "TEXT", "voiceover_on": "INTEGER DEFAULT 0",
              "render_notes": "TEXT"},
}


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            for table, columns in MIGRATIONS.items():
                existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
                for name, ddl in columns.items():
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        for key in JSON_FIELDS & out.keys():
            if out[key] is not None:
                out[key] = json.loads(out[key])
        return out

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [self._row(r) for r in conn.execute(sql, params).fetchall()]

    def get(self, table: str, row_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            return self._row(conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone())

    def insert(self, table: str, **values: Any) -> int:
        values = {k: json.dumps(v, ensure_ascii=False) if k in JSON_FIELDS else v for k, v in values.items()}
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with self.connect() as conn:
            cur = conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(values.values()))
            return int(cur.lastrowid)

    def update(self, table: str, row_id: int, **values: Any) -> None:
        values = {k: json.dumps(v, ensure_ascii=False) if k in JSON_FIELDS else v for k, v in values.items()}
        sets = ", ".join(f"{k} = ?" for k in values)
        with self.connect() as conn:
            conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*values.values(), row_id))

    def delete(self, table: str, row_id: int) -> None:
        with self.connect() as conn:
            conn.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))

    def claim_post(self, row_id: int) -> bool:
        """Atomically move an approved post to 'publishing'. False if someone else got it."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE posts SET status = 'publishing', error = NULL WHERE id = ? AND status = 'approved'",
                (row_id,),
            )
            return cur.rowcount == 1

    # --- key/value settings (brand profile) ---
    def get_setting(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def latest_report(self, kind: str) -> dict[str, Any] | None:
        rows = self.query("SELECT * FROM reports WHERE kind = ? ORDER BY id DESC LIMIT 1", (kind,))
        return rows[0] if rows else None
