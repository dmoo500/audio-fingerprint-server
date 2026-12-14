"""Opt-in, non-destructive updates of the Discogs index."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx

from fingerprint_server.core.database import create_store
from fingerprint_server.core.discogs import _validate_index, build_index
from fingerprint_server.core.settings import Settings

if TYPE_CHECKING:
    from collections.abc import Generator

LOGGER = logging.getLogger(__name__)
BASE_URL = "https://data.discogs.com/"
MINIMUM_FREE = 5 * 1024**3
MAX_LISTING_BYTES = 2 * 1024**2
MAX_CHECKSUM_BYTES = 64 * 1024
REQUEST_INTERVAL = 1.1


@dataclass(frozen=True)
class IndexUpdate:
    """Source and recheck information stored in a generated index."""

    date: str
    checksum: str
    new_tracks: bool

    @property
    def generation(self) -> str:
        """Return the identity of the source dump."""
        return f"{self.date}:{self.checksum}"


def _read_update(index: Path) -> IndexUpdate | None:
    uri = f"file:{quote(str(index.resolve()))}?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        _validate_index(db)
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='discogs_update'"
        ).fetchone()
        if exists is None:
            return None
        rows = db.execute("SELECT dump_date,sha256,new_tracks FROM discogs_update").fetchall()
    if len(rows) != 1:
        raise ValueError("Invalid Discogs update metadata")
    date, checksum, new_tracks = rows[0]
    if (
        not isinstance(date, str)
        or not re.fullmatch(r"[0-9]{8}", date)
        or not isinstance(checksum, str)
        or not re.fullmatch(r"[0-9a-f]{64}", checksum)
        or new_tracks not in (0, 1)
    ):
        raise ValueError("Invalid Discogs update metadata")
    datetime.strptime(date, "%Y%m%d")
    return IndexUpdate(date, checksum, bool(new_tracks))


def _has_new_tracks(current: Path, candidate: Path) -> bool:
    uri = f"file:{quote(str(current.resolve()))}?mode=ro"
    candidate_uri = f"file:{quote(str(candidate.resolve()))}?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        _validate_index(db)
        db.execute("ATTACH DATABASE ? AS candidate", (candidate_uri,))
        return (
            db.execute(
                "SELECT 1 FROM candidate.tracks AS new WHERE NOT EXISTS "
                "(SELECT 1 FROM main.tracks AS old WHERE old.title=new.title "
                "AND old.artists=new.artists AND old.album=new.album "
                "AND old.duration=new.duration) LIMIT 1"
            ).fetchone()
            is not None
        )


def _write_update(candidate: Path, update: IndexUpdate) -> None:
    with sqlite3.connect(candidate) as db:
        _validate_index(db)
        db.execute(
            "CREATE TABLE discogs_update "
            "(dump_date TEXT NOT NULL, sha256 TEXT NOT NULL, new_tracks INTEGER NOT NULL)"
        )
        db.execute(
            "INSERT INTO discogs_update VALUES(?,?,?)",
            (update.date, update.checksum, int(update.new_tracks)),
        )
        db.commit()
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Discogs index integrity check failed after adding update metadata")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class DiscogsClient:
    """Download only public Discogs dumps, respecting persistent retry delays."""

    def __init__(self, client: httpx.Client, cooldown: Path) -> None:
        self.client = client
        self.cooldown = cooldown
        self.last_request: float | None = None

    def _check_cooldown(self) -> None:
        if self.cooldown.exists():
            until = datetime.fromisoformat(self.cooldown.read_text().strip())
            if until.tzinfo is None:
                raise ValueError("Invalid Discogs cooldown timestamp")
            if datetime.now(UTC) < until:
                raise RuntimeError(
                    f"Discogs requested no further requests until {until.isoformat()}"
                )

    def _check_response(self, response: httpx.Response) -> None:
        retry = response.headers.get("Retry-After")
        if retry is not None or response.status_code == 429:
            now = datetime.now(UTC)
            if retry is None:
                until = now + timedelta(days=1)
            else:
                try:
                    if retry.isascii() and retry.isdecimal():
                        until = now + timedelta(seconds=int(retry) + 2)
                    else:
                        until = parsedate_to_datetime(retry)
                        if until.tzinfo is None:
                            raise ValueError("Retry-After has no timezone")
                        until = max(now, until.astimezone(UTC)) + timedelta(seconds=2)
                except (TypeError, ValueError, OverflowError):
                    LOGGER.error("Invalid Discogs Retry-After; manual intervention required")
                    until = datetime.max.replace(tzinfo=UTC)
            temporary = self.cooldown.with_suffix(".tmp")
            with temporary.open("w") as file:
                file.write(until.isoformat())
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.cooldown)
            _sync_directory(self.cooldown.parent)
            raise RuntimeError(f"Discogs requested no further requests until {until.isoformat()}")
        response.raise_for_status()
        if response.status_code != 200 or "Content-Range" in response.headers:
            raise ValueError(f"Unexpected Discogs response: HTTP {response.status_code}")

    @contextmanager
    def _stream(self, params: dict[str, str]) -> Generator[httpx.Response, None, None]:
        self._check_cooldown()
        if self.last_request is not None:
            delay = self.last_request + REQUEST_INTERVAL - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        self.last_request = time.monotonic()
        with self.client.stream("GET", BASE_URL, params=params) as response:
            self._check_response(response)
            yield response

    def _small_file(self, params: dict[str, str], limit: int) -> str:
        with self._stream(params) as response:
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError("Discogs response exceeds its size limit")
        return data.decode("utf-8")

    def latest(self, year: int) -> str | None:
        """Find the most recent release dump with a matching checksum file."""
        dates: set[str] = set()
        for current in (year, year - 1):
            page = self._small_file({"prefix": f"data/{current}/"}, MAX_LISTING_BYTES)
            releases = set(re.findall(r"discogs_([0-9]{8})_releases\.xml\.gz", page))
            checksums = set(re.findall(r"discogs_([0-9]{8})_CHECKSUM\.txt", page))
            for date in releases & checksums:
                if date[:4] == str(current):
                    try:
                        parsed = datetime.strptime(date, "%Y%m%d").date()
                    except ValueError:
                        continue
                    if parsed <= datetime.now(UTC).date():
                        dates.add(date)
        return max(dates, default=None)

    def checksum(self, date: str) -> str:
        """Read the SHA-256 for one release dump."""
        name = f"discogs_{date}_releases.xml.gz"
        text = self._small_file(
            {"download": f"data/{date[:4]}/discogs_{date}_CHECKSUM.txt"}, MAX_CHECKSUM_BYTES
        )
        matches = [
            match.group(1).lower()
            for line in text.splitlines()
            if (match := re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(\S+)", line))
            and match.group(2) == name
        ]
        if len(matches) != 1:
            raise ValueError("Discogs checksum file does not identify exactly one release dump")
        return matches[0]

    def download(self, date: str, expected: str, target: Path, index_bytes: int) -> None:
        """Download and verify the complete release dump."""
        name = f"discogs_{date}_releases.xml.gz"
        with self._stream({"download": f"data/{date[:4]}/{name}"}) as response:
            length = response.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdecimal() or int(length) <= 0:
                raise ValueError("Discogs dump has no valid Content-Length")
            size = int(length)
            required = size + max(index_bytes * 2, 1024**3) + MINIMUM_FREE
            if shutil.disk_usage(target.parent).free < required:
                raise OSError(f"Discogs update needs at least {required} bytes of free space")
            digest = hashlib.sha256()
            count = 0
            with target.open("xb") as file:
                for chunk in response.iter_raw(chunk_size=1024 * 1024):
                    count += len(chunk)
                    if count > size:
                        raise ValueError("Discogs dump exceeds its declared size")
                    if shutil.disk_usage(target.parent).free < MINIMUM_FREE:
                        raise OSError("Insufficient free space while downloading Discogs dump")
                    digest.update(chunk)
                    file.write(chunk)
                file.flush()
                os.fsync(file.fileno())
            if count != size or digest.hexdigest() != expected:
                raise ValueError("Discogs dump size or SHA-256 does not match")


def update(
    settings: Settings, client: httpx.Client, *, baseline: IndexUpdate | None = None
) -> None:
    """Update an existing configured index and request pending work only for new tracks."""
    if settings.discogs_index is None:
        raise ValueError("FP_DISCOGS_INDEX must point to an existing index")
    index = settings.discogs_index.resolve(strict=True)
    work = index.parent / f".{index.name}.update"
    work.mkdir(mode=0o700, exist_ok=True)
    with (work / "lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            raise RuntimeError("A Discogs update is already running") from err
        _update_locked(settings, client, index, work, baseline)


def _update_locked(
    settings: Settings,
    client: httpx.Client,
    index: Path,
    work: Path,
    baseline: IndexUpdate | None,
) -> None:
    dump = work / "releases.xml.gz"
    candidate = work / "candidate.sqlite"
    for path in work.iterdir():
        if path.name in (dump.name, candidate.name) or path.name.startswith(".candidate.sqlite."):
            if not path.is_file() or path.is_symlink():
                raise ValueError(f"Unexpected Discogs update work file: {path}")
            path.unlink()
    current = _read_update(index)
    store = create_store(settings)
    if current is not None and current.new_tracks:
        if store.request_discogs_recheck(current.generation):
            LOGGER.info("Requested pending recheck for Discogs dump %s", current.date)
    if current is None:
        if baseline is None:
            raise ValueError("An index without source metadata requires a verified --baseline")
        current = baseline
    service = DiscogsClient(client, work / "cooldown")
    date = service.latest(datetime.now(UTC).year)
    if date is None:
        raise RuntimeError("No complete Discogs release dump and checksum found")
    if date < current.date:
        raise RuntimeError("Newest available Discogs dump is older than the installed index")
    checksum = service.checksum(date)
    if (date, checksum) == (current.date, current.checksum):
        LOGGER.info("Discogs index is already current: %s", date)
        return
    previous = index.stat()
    try:
        LOGGER.info("Downloading Discogs release dump %s", date)
        service.download(date, checksum, dump, previous.st_size)
        build_index(dump, candidate, minimum_free_bytes=MINIMUM_FREE)
        added = _has_new_tracks(index, candidate)
        update_info = IndexUpdate(date, checksum, added)
        _write_update(candidate, update_info)
        current_stat = index.stat()
        if (
            current_stat.st_dev,
            current_stat.st_ino,
            current_stat.st_size,
            current_stat.st_mtime_ns,
        ) != (previous.st_dev, previous.st_ino, previous.st_size, previous.st_mtime_ns):
            raise RuntimeError("Discogs index changed during update; refusing to replace it")
        os.replace(candidate, index)
        _sync_directory(index.parent)
        LOGGER.info("Installed Discogs dump %s; new or changed tracks: %s", date, added)
        if added and store.request_discogs_recheck(update_info.generation):
            LOGGER.info("Requested pending recheck for Discogs dump %s", date)
    finally:
        dump.unlink(missing_ok=True)
        candidate.unlink(missing_ok=True)


def main() -> None:
    """Run one update check with the worker's existing configuration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", help="Verified existing dump identity, YYYYMMDD:SHA256")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        baseline = None
        if args.baseline:
            if not re.fullmatch(r"[0-9]{8}:[0-9a-f]{64}", args.baseline):
                raise ValueError("Expected --baseline YYYYMMDD:SHA256 (lowercase hex)")
            date, checksum = args.baseline.split(":")
            datetime.strptime(date, "%Y%m%d")
            baseline = IndexUpdate(date, checksum, False)
        with httpx.Client(
            timeout=httpx.Timeout(120, connect=30),
            headers={
                "User-Agent": "MusicAssistantFingerprintServer/1.0",
                "Accept-Encoding": "identity",
            },
            follow_redirects=False,
        ) as client:
            update(Settings(), client, baseline=baseline)  # type: ignore[call-arg]
    except (OSError, ValueError, RuntimeError, sqlite3.Error, httpx.HTTPError):
        LOGGER.exception("Discogs update failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
