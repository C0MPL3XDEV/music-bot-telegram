from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL DEFAULT '',
    album TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    quality TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS favorites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL DEFAULT '',
    album TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(user_id, url)
);
CREATE INDEX IF NOT EXISTS idx_fav_user ON favorites(user_id, created_at DESC);
"""


class BotStorage:
    """Piccolo store SQLite per cronologia, preferiti e statistiche."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
        logger.info("Storage SQLite pronto: %s", self.path)

    # -- helpers ------------------------------------------------------
    def _write(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _read(self, sql: str, params: tuple = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # -- history ------------------------------------------------------
    def add_history(
        self,
        user_id: int,
        title: str,
        artist: str,
        album: str,
        url: str,
        provider: str,
        quality: str,
    ) -> None:
        self._write(
            "INSERT INTO history(user_id,title,artist,album,url,provider,quality,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (user_id, title, artist, album, url, provider, quality, time.time()),
        )

    def history(self, user_id: int, limit: int = 10) -> List[sqlite3.Row]:
        return self._read(
            "SELECT * FROM history WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )

    def history_item(self, user_id: int, row_id: int) -> Optional[sqlite3.Row]:
        rows = self._read(
            "SELECT * FROM history WHERE user_id=? AND id=?", (user_id, row_id)
        )
        return rows[0] if rows else None

    # -- favorites ----------------------------------------------------
    def add_favorite(
        self,
        user_id: int,
        title: str,
        artist: str,
        album: str,
        url: str,
    ) -> bool:
        cur = self._write(
            "INSERT OR IGNORE INTO favorites(user_id,title,artist,album,url,created_at)"
            " VALUES(?,?,?,?,?,?)",
            (user_id, title, artist, album, url, time.time()),
        )
        return cur.rowcount > 0

    def favorites(self, user_id: int, limit: int = 20) -> List[sqlite3.Row]:
        return self._read(
            "SELECT * FROM favorites WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
            (user_id, limit),
        )

    def favorite_item(self, user_id: int, row_id: int) -> Optional[sqlite3.Row]:
        rows = self._read(
            "SELECT * FROM favorites WHERE user_id=? AND id=?", (user_id, row_id)
        )
        return rows[0] if rows else None

    def remove_favorite(self, user_id: int, row_id: int) -> bool:
        cur = self._write(
            "DELETE FROM favorites WHERE user_id=? AND id=?", (user_id, row_id)
        )
        return cur.rowcount > 0

    # -- stats --------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        now = time.time()
        total = self._read("SELECT COUNT(*) AS n FROM history")[0]["n"]
        today = self._read(
            "SELECT COUNT(*) AS n FROM history WHERE created_at >= ?", (now - 86400,)
        )[0]["n"]
        week = self._read(
            "SELECT COUNT(*) AS n FROM history WHERE created_at >= ?", (now - 7 * 86400,)
        )[0]["n"]
        users = self._read("SELECT COUNT(DISTINCT user_id) AS n FROM history")[0]["n"]
        favs = self._read("SELECT COUNT(*) AS n FROM favorites")[0]["n"]
        top = self._read(
            "SELECT artist, COUNT(*) AS n FROM history"
            " WHERE artist != '' AND artist != 'Link diretto'"
            " GROUP BY artist ORDER BY n DESC LIMIT 5"
        )
        return {
            "total": total,
            "today": today,
            "week": week,
            "users": users,
            "favorites": favs,
            "top_artists": [(row["artist"], row["n"]) for row in top],
        }
