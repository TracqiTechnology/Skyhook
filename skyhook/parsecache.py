"""The records of parsed source files, kept between scans under what they were parsed from.

A full scan parses every source file, and most are as they were at the last scan, of this
checkout or of another (a map for each commit of a branch). With a cache directory, a scan
keeps each source file's record under a key made of everything the record depends on: the
file's path, size and bytes, the settings extraction reads, this Skyhook's code and the grammar
that parsed it. A file whose key is there is not parsed again. The record is the one a parse
would give, so a graph built from it is the same.

There is no cache by default: ``skyhook init --parse-cache DIR`` or ``SKYHOOK_PARSE_CACHE``
names one. Records are pickles, and reading a pickle can run code, so a cache file another user
could have written is not read. A cache that cannot be read or written is said so on standard
error, and the scan parses what it did not find.
"""

import hashlib
import os
import pickle
import sqlite3
import stat
import sys
import time
import zlib
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, Optional

FILE_NAME = "parse-cache.db"
#: A record that no scan has used for this long is dropped.
KEEP_SECONDS = 30 * 24 * 3600
_FORMAT = "1"
_CHUNK = 500  # keys per query, well under SQLite's limit on parameters


class CacheUnusable(Exception):
    """The cache cannot be used: why, for standard error."""


def cache_dir(config) -> str:
    """The cache directory a scan under ``config`` uses: ``--parse-cache``, else
    ``SKYHOOK_PARSE_CACHE``, else none (an empty string)."""
    return getattr(config.scan, "parse_cache", "") or os.environ.get("SKYHOOK_PARSE_CACHE", "")


@lru_cache(maxsize=1)
def code_fingerprint() -> str:
    """A hash of this Skyhook's code and queries: a record another version parsed is not reused,
    nor one parsed before an edit to a checkout of Skyhook installed in place."""
    digest = hashlib.sha256()
    package = Path(__file__).resolve().parent
    for path in sorted(p for p in package.rglob("*") if p.suffix in (".py", ".scm") and "__pycache__" not in p.parts):
        digest.update(path.relative_to(package).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


@lru_cache(maxsize=None)
def grammar_fingerprint(language: str, ext: str) -> str:
    """Which grammar parses ``language`` files with suffix ``ext``: none, or the installed module
    and tree-sitter, by file, size and time, so that one installed since is not taken for it."""
    from . import grammars

    if grammars.get_language(language, ext) is None:
        return "none"
    resolved = grammars._capsule_attr(language, ext)
    parts = [repr(resolved)]
    for name in (resolved[0] if resolved else "", "tree_sitter"):
        module = sys.modules.get(name)
        location = getattr(module, "__file__", None) if module is not None else None
        if location:
            try:
                info = os.stat(location)
            except OSError:
                continue
            parts.append(f"{location}:{info.st_size}:{info.st_mtime_ns}")
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def record_key(rel: str, size: int, content_hash: str, language: str, ext: str, settings: str) -> str:
    """The key of the record of the source file ``rel``, of ``size`` bytes, whose bytes a scan
    reads hash to ``content_hash``, under the extraction ``settings``."""
    parts = (_FORMAT, code_fingerprint(), grammar_fingerprint(language, ext), settings, rel, str(size), content_hash)
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _check_owner(path: Path) -> None:
    if not hasattr(os, "getuid"):
        return
    info = os.stat(path)
    if info.st_uid != os.getuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise CacheUnusable(f"{path} could be written by another user")


class ParseCache:
    """The cache in ``directory``, made if it is not there."""

    def __init__(self, directory: str):
        folder = Path(directory).expanduser()
        self.path = folder / FILE_NAME
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)  # this user's: no umask widens it
            _check_owner(folder)
            if self.path.exists():
                _check_owner(self.path)
            # The default journal: switching a new database to WAL fails at once, without waiting,
            # when another scan opens it at the same time.
            self.conn = sqlite3.connect(str(self.path), timeout=10)
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS records (key TEXT PRIMARY KEY, record BLOB NOT NULL, used INTEGER NOT NULL)")
            self.conn.commit()
        except (OSError, sqlite3.Error) as error:
            raise CacheUnusable(f"{self.path}: {error}") from None

    def get(self, keys: Iterable[str]) -> Dict[str, object]:
        """The records it holds of ``keys``, by key, marked as used now."""
        wanted = list(dict.fromkeys(keys))
        blobs = []
        try:
            for start in range(0, len(wanted), _CHUNK):
                chunk = wanted[start:start + _CHUNK]
                blobs += self.conn.execute(
                    f"SELECT key, record FROM records WHERE key IN ({','.join('?' * len(chunk))})", chunk).fetchall()
            now = int(time.time())
            self.conn.executemany("UPDATE records SET used=? WHERE key=?", [(now, key) for key, _blob in blobs])
            self.conn.commit()
        except sqlite3.Error as error:
            raise CacheUnusable(f"{self.path}: {error}") from None
        found: Dict[str, object] = {}
        for key, blob in blobs:
            try:
                found[key] = pickle.loads(zlib.decompress(blob))
            except Exception as error:  # a damaged record: of any kind unpickling raises
                raise CacheUnusable(f"{self.path}: a record cannot be read ({type(error).__name__}: {error})") from None
        return found

    def put(self, records: Dict[str, object]) -> None:
        """Keep ``records`` under their keys, and drop those no scan has used for :data:`KEEP_SECONDS`."""
        now = int(time.time())
        try:
            self.conn.executemany(
                "INSERT OR REPLACE INTO records(key, record, used) VALUES(?,?,?)",
                [(key, zlib.compress(pickle.dumps(record, protocol=pickle.HIGHEST_PROTOCOL), 1), now)
                 for key, record in records.items()])
            self.conn.execute("DELETE FROM records WHERE used < ?", (now - KEEP_SECONDS,))
            self.conn.commit()
        except sqlite3.Error as error:
            raise CacheUnusable(f"{self.path}: {error}") from None

    def close(self) -> None:
        self.conn.close()


def open_cache(config) -> Optional[ParseCache]:
    """The cache a scan under ``config`` uses, or None: when it names none, or when it cannot be
    used, which is said on standard error."""
    directory = cache_dir(config)
    if not directory:
        return None
    try:
        return ParseCache(directory)
    except CacheUnusable as error:
        report(error, "parsing every file")
        return None


def report(error: CacheUnusable, consequence: str) -> None:
    print(f"skyhook: the parse cache is not used ({error}); {consequence}", file=sys.stderr)
