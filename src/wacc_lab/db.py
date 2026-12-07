"""SQLite persistence: raw snapshots, computed analyses, manual overrides."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .catalog import list_catalog
from .models import (
    SNAPSHOT_SCHEMA_VERSION,
    Fundamentals,
    Overrides,
    StoredEstimate,
)

LOGGER = logging.getLogger("wacc_lab.db")

# The version of the schema, in the file itself. A database that was written
# by an older version of the application has a lower one and is brought
# forward before it is used.
SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    ticker      TEXT PRIMARY KEY,
    fetched_at  TEXT NOT NULL,
    provider    TEXT NOT NULL,
    payload     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS overrides (
    ticker      TEXT PRIMARY KEY,
    updated_at  TEXT NOT NULL,
    payload     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS news (
    ticker        TEXT NOT NULL,
    key           TEXT NOT NULL,
    title         TEXT NOT NULL,
    publisher     TEXT,
    published_at  TEXT,
    link          TEXT,
    summary       TEXT,
    relevance     INTEGER NOT NULL DEFAULT 0,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (ticker, key)
);

CREATE TABLE IF NOT EXISTS llm_estimates (
    ticker       TEXT PRIMARY KEY,
    updated_at   TEXT NOT NULL,
    snapshot_at  TEXT NOT NULL,
    model        TEXT NOT NULL,
    payload      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS universe (
    ticker    TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    sector    TEXT,
    country   TEXT,
    added_at  TEXT NOT NULL
);
"""

# The news used to be keyed by their title, so two stories with the same
# headline pined each other. They are keyed by their link now, or by a hash
# of the title when there is no link.
MIGRATION_2 = """
CREATE TABLE news_migrated (
    ticker        TEXT NOT NULL,
    key           TEXT NOT NULL,
    title         TEXT NOT NULL,
    publisher     TEXT,
    published_at  TEXT,
    link          TEXT,
    summary       TEXT,
    relevance     INTEGER NOT NULL DEFAULT 0,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (ticker, key)
);
INSERT OR IGNORE INTO news_migrated (ticker, key, title, publisher, published_at,
    link, summary, relevance, fetched_at)
    SELECT ticker, title, title, publisher, published_at, link, summary,
    relevance, fetched_at FROM news;
DROP TABLE news;
ALTER TABLE news_migrated RENAME TO news;
"""


def utcnow_iso() -> str:
    """The moment, with the microseconds.

    The second was not enough: two fetches of the same ticker inside one
    second shared a mark, and the answer of the model for the older one was
    reused for the newer snapshot.
    """
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _age_hours(stamp: str) -> float | None:
    """How old a mark of time is, or nothing when it cannot be read."""
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 3600.0


def _news_key(item: dict[str, Any]) -> str:
    """The key of a story: its link, or a hash of its title."""
    link = str(item.get("link") or "").strip()
    if link:
        return link
    title = str(item.get("title") or "").strip()
    return hashlib.sha256(title.encode("utf-8")).hexdigest()


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    """The columns of a table, or an empty list when it does not exist."""
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.OperationalError:
        return []
    return [str(row["name"]) for row in rows]



class Store:
    """Thin, explicit SQLite wrapper. One short-lived connection per call."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._ready = False
        self._lock = threading.Lock()

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """A connection that is committed and closed.

        The sqlite3 connection context manager only handles the transaction,
        it does not close the connection, so it is wrapped here.
        """
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        # The directory has to exist before the connection: sqlite3 refuses to
        # create the file when the folder is missing, and the folder used to
        # be created later, inside the schema step. A store pointing at a
        # fresh path failed with "unable to open database file" on its first
        # use. The directory is created here and not in the constructor, so
        # that building the store still touches nothing.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        # The application answers from a thread pool: two requests can write
        # at the same time and SQLite would refuse the second one.
        conn.execute("PRAGMA busy_timeout=10000")
        self._ensure_schema(conn)
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        """Create or bring forward the schema, on the first use.

        Importing the application must not create or touch the database file:
        the module level app object is built at import time.
        """
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            try:
                # The journal mode is a property of the file, so it is set
                # once. Changing it needs an exclusive lock, which the busy
                # timeout does not wait for, so a concurrent request would
                # fail with "database is locked".
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            self._migrate(conn)
            now = utcnow_iso()
            rows = [
                (item.ticker, item.name, item.sector, item.country, now)
                for item in list_catalog()
            ]
            conn.executemany(
                "INSERT INTO universe (ticker, name, sector, country, added_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ticker) DO UPDATE SET name=excluded.name, "
                "sector=excluded.sector, country=excluded.country",
                rows,
            )
            conn.commit()
            self._ready = True

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring the schema of the file up to the version of the code.

        The version lives in the file, in the ``user_version`` of SQLite. A
        database that was written before the versioning existed has version
        zero, and the tables it has tell which migration it needs. A file
        that does not exist yet is simply created at the current version.
        """
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version >= SCHEMA_VERSION:
            return
        if version == 0:
            columns = _columns(conn, "news")
            if not columns:
                conn.executescript(SCHEMA)
            elif "key" not in columns:
                LOGGER.info("bringing the database forward to version %s", SCHEMA_VERSION)
                conn.executescript(MIGRATION_2)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()

    def init_schema(self) -> None:
        """Force the schema to exist (used by tooling and tests)."""
        with self._session() as conn:
            self._migrate(conn)

    # ------------------------------------------------------------- snapshots
    def save_snapshot(self, fundamentals: Fundamentals) -> None:
        with self._session() as conn:
            conn.execute(
                "INSERT INTO snapshots (ticker, fetched_at, provider, payload) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, "
                "provider=excluded.provider, payload=excluded.payload",
                (
                    fundamentals.ticker,
                    fundamentals.fetched_at,
                    fundamentals.provider,
                    fundamentals.model_dump_json(),
                ),
            )

    def get_snapshot(self, ticker: str) -> Fundamentals | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT payload FROM snapshots WHERE ticker = ?", (ticker,)
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload"])
        if payload.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
            # A snapshot written by an older version is not readable: it would
            # be missing fields the analysis needs. The caller refetches it.
            return None
        return Fundamentals.model_validate(payload)

    def snapshot_age_hours(self, ticker: str) -> float | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT fetched_at FROM snapshots WHERE ticker = ?", (ticker,)
            ).fetchone()
        if row is None:
            return None
        return _age_hours(row["fetched_at"])

    # ------------------------------------------------------------- overrides
    def save_overrides(self, ticker: str, overrides: Overrides) -> str:
        updated_at = utcnow_iso()
        with self._session() as conn:
            conn.execute(
                "INSERT INTO overrides (ticker, updated_at, payload) VALUES (?, ?, ?) "
                "ON CONFLICT(ticker) DO UPDATE SET updated_at=excluded.updated_at, "
                "payload=excluded.payload",
                (ticker, updated_at, overrides.model_dump_json()),
            )
        return updated_at

    def get_overrides(self, ticker: str) -> Overrides | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT payload FROM overrides WHERE ticker = ?", (ticker,)
            ).fetchone()
        if row is None:
            return None
        try:
            return Overrides.model_validate_json(row["payload"])
        except ValidationError:
            # A payload that cannot be read is not a reason to fail the whole
            # request: the overrides are ignored and the automatic values
            # are used.
            LOGGER.warning("the overrides of %s could not be read and were ignored", ticker)
            return None

    def delete_overrides(self, ticker: str) -> bool:
        with self._session() as conn:
            cursor = conn.execute("DELETE FROM overrides WHERE ticker = ?", (ticker,))
            return cursor.rowcount > 0

    # ------------------------------------------------------------------ news
    def save_news(self, ticker: str, items: list[dict[str, Any]]) -> str:
        fetched_at = utcnow_iso()
        rows = [
            (
                ticker,
                _news_key(item),
                item.get("title", ""),
                item.get("publisher"),
                item.get("published_at"),
                item.get("link"),
                item.get("summary"),
                int(item.get("relevance", 0)),
                fetched_at,
            )
            for item in items
            if item.get("title")
        ]
        with self._session() as conn:
            if rows:
                # The feed is replaced, not accumulated: a story that Yahoo no
                # longer publishes would otherwise stay in the cache for good
                # and could still be shown to the model.
                conn.execute("DELETE FROM news WHERE ticker = ?", (ticker,))
            conn.executemany(
                "INSERT INTO news (ticker, key, title, publisher, published_at, link, "
                "summary, relevance, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(ticker, key) DO UPDATE SET title=excluded.title, "
                "publisher=excluded.publisher, "
                "published_at=excluded.published_at, link=excluded.link, "
                "summary=excluded.summary, relevance=excluded.relevance, "
                "fetched_at=excluded.fetched_at",
                rows,
            )
        return fetched_at

    def get_news(self, ticker: str, limit: int = 8) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT title, publisher, published_at, link, summary, relevance FROM news "
                "WHERE ticker = ? ORDER BY relevance DESC, published_at DESC LIMIT ?",
                (ticker, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def news_age_hours(self, ticker: str) -> float | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT MAX(fetched_at) AS latest FROM news WHERE ticker = ?", (ticker,)
            ).fetchone()
        if row is None or not row["latest"]:
            return None
        return _age_hours(row["latest"])

    # -------------------------------------------------------- llm estimates
    def save_llm_estimates(
        self,
        ticker: str,
        snapshot_at: str,
        model: str,
        values: dict[str, float],
        notes: dict[str, str] | None = None,
        error: str | None = None,
    ) -> str:
        updated_at = utcnow_iso()
        payload: dict[str, Any] = {"values": values, "notes": notes or {}}
        if error is not None:
            # A failure is kept as well, with the moment it happened: the
            # service uses it to wait a little before asking the model
            # again, instead of paying the whole timeout on every request.
            payload["error"] = error
            payload["failed_at"] = updated_at
        with self._session() as conn:
            conn.execute(
                "INSERT INTO llm_estimates (ticker, updated_at, snapshot_at, model, payload) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ticker) DO UPDATE SET updated_at=excluded.updated_at, "
                "snapshot_at=excluded.snapshot_at, model=excluded.model, "
                "payload=excluded.payload",
                (ticker, updated_at, snapshot_at, model, json.dumps(payload)),
            )
        return updated_at

    def get_llm_estimates(self, ticker: str) -> dict[str, Any] | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT snapshot_at, model, payload FROM llm_estimates WHERE ticker = ?",
                (ticker,),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload"])
        except json.JSONDecodeError:
            LOGGER.warning("the estimates of %s could not be read and were ignored", ticker)
            return None
        try:
            estimate = StoredEstimate.model_validate(payload)
        except ValidationError:
            # A payload that cannot be read is not a reason to fail the whole
            # request: the model is asked again.
            LOGGER.warning("the estimates of %s could not be read and were ignored", ticker)
            return None
        stored = estimate.model_dump()
        stored["snapshot_at"] = row["snapshot_at"]
        stored["model"] = row["model"]
        return stored

    # -------------------------------------------------------------- universe
    def list_universe(self) -> list[dict[str, Any]]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT ticker, name, sector, country FROM universe ORDER BY ticker"
            ).fetchall()
        return [dict(row) for row in rows]
