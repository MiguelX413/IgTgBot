import hashlib
import json
import logging
import sqlite3
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time

import requests


class Cache:
    def __init__(
        self,
        path: str | Path,
        account: str,
        bot_id: str,
        media_dir: str | Path,
        retention: int | None = 604800,
    ) -> None:
        self.path = str(path)
        self.account = account
        self.bot_id = bot_id
        self.media_dir = Path(media_dir)
        self.retention = retention
        self._connection: sqlite3.Connection | None = None
        self.active_media: set[tuple[str, str]] = set()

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
                    path TEXT NOT NULL, saved_at REAL,
                    PRIMARY KEY (account, kind, asset)
                );
            """)
            columns = {
                row[1]
                for row in self._connection.execute("PRAGMA table_info(media_files)")
            }
            if "saved_at" not in columns:
                self._connection.execute(
                    "ALTER TABLE media_files ADD COLUMN saved_at REAL"
                )
                self._connection.commit()
            # Older archives predate retention tracking; preserve their file timestamps.
            with self._connection:
                for account, kind, asset, filename in self._connection.execute(
                    "SELECT account, kind, asset, path FROM media_files "
                    "WHERE saved_at IS NULL"
                ).fetchall():
                    try:
                        saved_at = Path(filename).stat().st_mtime
                    except OSError:
                        saved_at = time()
                    self._connection.execute(
                        "UPDATE media_files SET saved_at=? "
                        "WHERE account=? AND kind=? AND asset=?",
                        (saved_at, account, kind, asset),
                    )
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

    def delete_media(self, key: tuple[str, str]) -> None:
        row = self.connection.execute(
            "SELECT path FROM media_files WHERE account=? AND kind=? AND asset=?",
            (self.account, *key),
        ).fetchone()
        if row:
            Path(row[0]).unlink(missing_ok=True)
        with self.connection:
            self.connection.execute(
                "DELETE FROM media_files WHERE account=? AND kind=? AND asset=?",
                (self.account, *key),
            )

    def prune_media(self) -> None:
        if self.retention is None:
            return
        rows = self.connection.execute(
            "SELECT kind, asset FROM media_files "
            "WHERE account=? AND (?=0 OR saved_at<=?)",
            (self.account, self.retention, time() - self.retention),
        ).fetchall()
        for kind, asset in rows:
            if (kind, asset) in self.active_media:
                continue
            try:
                self.delete_media((kind, asset))
            except OSError:
                logging.warning("Could not remove an expired media file")

    def cached_media(self, key: tuple[str, str]) -> Path | None:
        row = self.connection.execute(
            "SELECT path, saved_at FROM media_files "
            "WHERE account=? AND kind=? AND asset=?",
            (self.account, *key),
        ).fetchone()
        if row:
            if Path(row[0]).is_file() and (
                self.retention is None or time() - row[1] < self.retention
            ):
                logging.getLogger(__name__).debug(
                    "Local media cache hit: kind=%s", key[0]
                )
                return Path(row[0])
            self.delete_media(key)
        return None

    def save_media(self, key: tuple[str, str], path: Path) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO media_files VALUES (?, ?, ?, ?, ?)",
                (self.account, *key, str(path), time()),
            )

    def local_media(self, key: tuple[str, str], url: str) -> Path:
        path = self.cached_media(key)
        if path is None:
            path = self.download_media(key, url)
            self.save_media(key, path)
        return path

    def download_media(self, key: tuple[str, str], url: str) -> Path:
        if not url:
            raise ValueError("Instagram did not provide a media URL")
        self.media_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(json.dumps((self.account, *key)).encode()).hexdigest()
        extension = {"video": "mp4", "audio": "m4a"}.get(key[0], "jpg")
        destination = (self.media_dir / f"{name}.{extension}").resolve()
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
                expected = {"video": "video/", "audio": "audio/"}.get(key[0], "image/")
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
            return destination
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
