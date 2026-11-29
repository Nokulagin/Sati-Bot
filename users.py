"""Bot users in SQLite: Telegram id, username, role, download counters and chosen library folder.

Every call comes from the event-loop thread and each statement takes microseconds, so nothing here
runs in a worker thread.
"""

import sqlite3
from pathlib import Path

ROLES = ("admin", "user")
ADMINS = (1816627163,)  # always admin; re-applied on every start so the owner can't be locked out

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT,
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),
    download_track_count INTEGER NOT NULL DEFAULT 0,
    download_album_count INTEGER NOT NULL DEFAULT 0,
    folder TEXT  -- library folder chosen with /folder
)
"""


class UserStore:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path, isolation_level=None)  # autocommit
        self.db.execute(_SCHEMA)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(users)")}
        if "folder" not in columns:  # databases made before /folder existed
            self.db.execute("ALTER TABLE users ADD COLUMN folder TEXT")
        for user_id in ADMINS:
            self.db.execute(
                "INSERT INTO users (id, role) VALUES (?, 'admin') ON CONFLICT(id) DO UPDATE SET role = 'admin'",
                (user_id,),
            )

    def touch(self, user_id: int, name: str | None) -> None:
        """Add the user if new and refresh their username."""
        self.db.execute(
            "INSERT INTO users (id, name) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name",
            (user_id, name),
        )

    def role(self, user_id: int) -> str | None:
        row = self.db.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
        return row[0] if row else None

    def is_admin(self, user_id: int) -> bool:
        return self.role(user_id) == "admin"

    def set_role(self, user_id: int, role: str) -> None:
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        self.db.execute(
            "INSERT INTO users (id, role) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET role = excluded.role",
            (user_id, role),
        )

    def add_downloads(self, user_id: int, tracks: int = 0, albums: int = 0) -> None:
        self.db.execute(
            "INSERT INTO users (id, download_track_count, download_album_count) VALUES (?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "download_track_count = download_track_count + excluded.download_track_count, "
            "download_album_count = download_album_count + excluded.download_album_count",
            (user_id, tracks, albums),
        )

    def folder(self, user_id: int) -> str | None:
        row = self.db.execute("SELECT folder FROM users WHERE id = ?", (user_id,)).fetchone()
        return row[0] if row else None

    def set_folder(self, user_id: int, folder: str) -> None:
        self.db.execute(
            "INSERT INTO users (id, folder) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET folder = excluded.folder",
            (user_id, folder),
        )

    def get(self, user_id: int) -> dict | None:
        cur = self.db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = cur.fetchone()
        return dict(zip([c[0] for c in cur.description], row)) if row else None
