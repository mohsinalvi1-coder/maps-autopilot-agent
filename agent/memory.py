"""Persistent SQLite memory for cross-run deduplication and run history."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3


class AgentMemory:
    """Tracks items already reported so daily runs only surface genuinely new updates."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_items (
                    item_key TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    first_seen_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    started_utc TEXT NOT NULL,
                    summary_path TEXT
                )
                """
            )

    def is_seen(self, item_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_items WHERE item_key = ?", (item_key,)
            ).fetchone()
            return row is not None

    def mark_seen(self, item_key: str, category: str, title: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO seen_items (item_key, category, title, first_seen_utc)
                VALUES (?, ?, ?, ?)
                """,
                (item_key, category, title, now),
            )

    def filter_new_items(
        self, items: list[dict], key_field: str, category: str, record: bool = True
    ) -> list[dict]:
        """Return only unseen items and optionally mark them as seen."""
        fresh: list[dict] = []
        for item in items:
            key = str(item.get(key_field, "")).strip()
            if not key or self.is_seen(key):
                continue
            fresh.append(item)
            if record:
                self.mark_seen(key, category, str(item.get("title", key)))
        return fresh

    def record_run(self, run_id: str, mode: str, summary_path: str | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (run_id, mode, started_utc, summary_path)
                VALUES (?, ?, ?, ?)
                """,
                (run_id, mode, now, summary_path),
            )
