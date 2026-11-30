import hashlib
import json
import sqlite3
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time

import requests


class Cache:
    def __init__(
        self, path: str | Path, account: str, bot_id: str, media_dir: str | Path
    ) -> None:
        self.path = str(path)
        self.account = account
        self.bot_id = bot_id
        self.media_dir = Path(media_dir)
        self._connection: sqlite3.Connection | None = None

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            # Used by one worker; closed by the owner after that worker stops.
            self._connection = sqlite3.connect(self.path, check_same_thread=False)
            self._connection.executescript("""
                CREATE TABLE IF NOT EXISTS metadata (
                    account TEXT NOT NULL, kind TEXT NOT NULL, lookup TEXT NOT NULL,
                    fetched_at REAL NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY (account, kind, lookup)
                );
                CREATE TABLE IF NOT EXISTS telegram_files (
                    bot_id TEXT NOT NULL, kind TEXT NOT NULL, asset TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    PRIMARY KEY (bot_id, kind, asset)
                );
                CREATE TABLE IF NOT EXISTS media_files (
                    account TEXT NOT NULL, kind TEXT NOT NULL, asset TEXT NOT NULL,
                    path TEXT NOT NULL,
                    PRIMARY KEY (account, kind, asset)
                );
            """)
        return self._connection

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def metadata(self, key: tuple[str, str]) -> tuple[float, str] | None:
        return self.connection.execute(
            "SELECT fetched_at, payload FROM metadata "
            "WHERE account=? AND kind=? AND lookup=?",
            (self.account, *key),
        ).fetchone()

    def save_metadata(self, key: tuple[str, str], payload: str) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO metadata VALUES (?, ?, ?, ?, ?)",
                (self.account, *key, time(), payload),
            )

    def delete_metadata(self, key: tuple[str, str]) -> None:
        with self.connection:
            self.connection.execute(
                "DELETE FROM metadata WHERE account=? AND kind=? AND lookup=?",
                (self.account, *key),
            )

    def file_id(self, key: tuple[str, str]) -> str | None:
        row = self.connection.execute(
            "SELECT file_id FROM telegram_files WHERE bot_id=? AND kind=? AND asset=?",
            (self.bot_id, *key),
        ).fetchone()
        return row[0] if row else None

    def save_file_id(self, key: tuple[str, str], file_id: str) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO telegram_files VALUES (?, ?, ?, ?)",
                (self.bot_id, *key, file_id),
            )

    def delete_file_id(self, key: tuple[str, str]) -> None:
        with self.connection:
            self.connection.execute(
                "DELETE FROM telegram_files WHERE bot_id=? AND kind=? AND asset=?",
                (self.bot_id, *key),
            )

    def local_media(self, key: tuple[str, str], url: str) -> Path:
        row = self.connection.execute(
            "SELECT path FROM media_files WHERE account=? AND kind=? AND asset=?",
            (self.account, *key),
        ).fetchone()
        if row and Path(row[0]).is_file():
            return Path(row[0])
        self.media_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(json.dumps((self.account, *key)).encode()).hexdigest()
        destination = (
            self.media_dir / f"{name}.{'mp4' if key[0] == 'video' else 'jpg'}"
        ).resolve()
        temporary: Path | None = None
        try:
            with (
                requests.get(url, stream=True, timeout=(10, 60)) as response,
                NamedTemporaryFile(dir=self.media_dir, delete=False) as output,
            ):
                temporary = Path(output.name)
                response.raise_for_status()
                content_type = (
                    response.headers.get("Content-Type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                )
                expected = "video/" if key[0] == "video" else "image/"
                if (
                    content_type
                    and content_type != "application/octet-stream"
                    and not content_type.startswith(expected)
                ):
                    raise ValueError("Instagram returned an unexpected media type")
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    output.write(chunk)
            if temporary.stat().st_size == 0:
                raise ValueError("Instagram returned an empty media file")
            temporary.replace(destination)
            with self.connection:
                self.connection.execute(
                    "INSERT OR REPLACE INTO media_files VALUES (?, ?, ?, ?)",
                    (self.account, *key, str(destination)),
                )
            return destination
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
