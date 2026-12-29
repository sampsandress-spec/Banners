"""Счётчики пользователей и скачиваний в SQLite."""
import sqlite3
from contextlib import closing
from pathlib import Path


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._run("CREATE TABLE IF NOT EXISTS users ("
                  "id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP)")
        self._run("CREATE TABLE IF NOT EXISTS downloads ("
                  "user_id INTEGER, platform TEXT, quality TEXT, "
                  "created TEXT DEFAULT CURRENT_TIMESTAMP)")

    def _run(self, sql: str, args: tuple = ()) -> list:
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            return conn.execute(sql, args).fetchall()

    def add_user(self, user_id: int) -> None:
        self._run("INSERT OR IGNORE INTO users (id) VALUES (?)", (user_id,))

    def add_download(self, user_id: int, platform: str, quality: str) -> None:
        self._run("INSERT INTO downloads (user_id, platform, quality) VALUES (?, ?, ?)",
                  (user_id, platform, quality))

    def stats(self) -> dict:
        return {
            "users": self._run("SELECT COUNT(*) FROM users")[0][0],
            "videos": self._run("SELECT COUNT(*) FROM downloads")[0][0],
            "today": self._run("SELECT COUNT(*) FROM downloads "
                               "WHERE date(created) = date('now')")[0][0],
            "platforms": self._run("SELECT platform, COUNT(*) FROM downloads "
                                   "GROUP BY platform ORDER BY 2 DESC"),
        }
