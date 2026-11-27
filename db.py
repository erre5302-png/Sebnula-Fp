import sqlite3
import time
from typing import Optional


class Database:
    def __init__(self, path: str = "funpay_bot.db") -> None:
        self.conn = sqlite3.connect(path)
        self._init_tables()

    def _init_tables(self) -> None:
        with self.conn:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_lots (
                    lot_id TEXT NOT NULL,
                    section_url TEXT NOT NULL,
                    last_price REAL NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (lot_id, section_url)
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

    def init_defaults(self, defaults: dict[str, str]) -> None:
        with self.conn:
            for key, value in defaults.items():
                self.conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, str(value)),
                )

    def get_setting(self, key: str, default: str = "") -> str:
        cur = self.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        )
        row = cur.fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, str(value)),
            )

    def has_section_history(self, section_url: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM seen_lots WHERE section_url = ? LIMIT 1",
            (section_url,),
        )
        return cur.fetchone() is not None

    def count_seen(self, section_url: str) -> int:
        cur = self.conn.execute(
            "SELECT COUNT(*) FROM seen_lots WHERE section_url = ?",
            (section_url,),
        )
        return int(cur.fetchone()[0])

    def get_seen_price(self, section_url: str, lot_id: str) -> Optional[float]:
        cur = self.conn.execute(
            "SELECT last_price FROM seen_lots WHERE section_url = ? AND lot_id = ?",
            (section_url, lot_id),
        )
        row = cur.fetchone()
        return float(row[0]) if row else None

    def upsert_lots(self, section_url: str, items: list[tuple[str, float]]) -> None:
        now = int(time.time())
        with self.conn:
            self.conn.executemany(
                """
                INSERT INTO seen_lots (lot_id, section_url, last_price, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(lot_id, section_url) DO UPDATE SET
                    last_price = excluded.last_price,
                    updated_at = excluded.updated_at
                """,
                [(lot_id, section_url, price, now) for lot_id, price in items],
            )

    def clear_section(self, section_url: str) -> None:
        with self.conn:
            self.conn.execute(
                "DELETE FROM seen_lots WHERE section_url = ?", (section_url,)
            )

    def close(self) -> None:
        self.conn.close()
