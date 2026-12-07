"""The store keeps up with the code that writes into it.

The database of a tool that is used every day outlives the version of the
code that created it. These tests are about the files that were written
before: a schema that is brought forward, a payload that cannot be read and
a mark of time that makes no sense.
"""

from __future__ import annotations

import sqlite3

from wacc_lab.db import SCHEMA_VERSION, Store, utcnow_iso
from wacc_lab.models import Fundamentals, Overrides

OLD_SCHEMA = """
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
    title         TEXT NOT NULL,
    publisher     TEXT,
    published_at  TEXT,
    link          TEXT,
    summary       TEXT,
    relevance     INTEGER NOT NULL DEFAULT 0,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (ticker, title)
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


def write_an_old_database(path) -> None:
    """A file as the first version of the application left it."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO news (ticker, title, publisher, published_at, link, summary, "
            "relevance, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "AAPL",
                "A story",
                "A publisher",
                "2026-10-01",
                "https://example.test/a-story",
                "A summary",
                3,
                utcnow_iso(),
            ),
        )
        conn.execute(
            "INSERT INTO overrides (ticker, updated_at, payload) VALUES (?, ?, ?)",
            ("AAPL", utcnow_iso(), Overrides(beta=1.4).model_dump_json()),
        )
        conn.commit()
    finally:
        conn.close()


def version_of(path) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def test_an_old_database_is_brought_forward(tmp_path):
    path = tmp_path / "old.db"
    write_an_old_database(path)

    store = Store(path)
    store.list_universe()

    assert version_of(path) == SCHEMA_VERSION


def test_the_overrides_of_an_old_database_survive_the_migration(tmp_path):
    path = tmp_path / "old.db"
    write_an_old_database(path)

    store = Store(path)

    overrides = store.get_overrides("AAPL")

    assert overrides is not None
    assert overrides.beta == 1.4


def test_the_news_of_an_old_database_survive_the_migration(tmp_path):
    path = tmp_path / "old.db"
    write_an_old_database(path)

    store = Store(path)

    news = store.get_news("AAPL")

    assert len(news) == 1
    assert news[0]["title"] == "A story"


def test_two_stories_with_the_same_title_are_kept(tmp_path):
    store = Store(tmp_path / "test.db")

    store.save_news(
        "AAPL",
        [
            {"title": "The same headline", "link": "https://one.test/story"},
            {"title": "The same headline", "link": "https://two.test/story"},
        ],
    )

    news = store.get_news("AAPL")

    assert len(news) == 2


def test_a_payload_that_cannot_be_read_is_ignored(tmp_path):
    store = Store(tmp_path / "test.db")
    store.save_overrides("AAPL", Overrides(beta=1.4))

    # The payload of the row is replaced with something that is not a set of
    # overrides.
    with sqlite3.connect(tmp_path / "test.db") as conn:
        conn.execute(
            "UPDATE overrides SET payload = ? WHERE ticker = ?", ("not json", "AAPL")
        )

    assert store.get_overrides("AAPL") is None


def test_a_mark_of_time_that_makes_no_sense_is_ignored(tmp_path):
    Store(tmp_path / "test.db").list_universe()

    with sqlite3.connect(tmp_path / "test.db") as conn:
        conn.execute(
            "INSERT INTO snapshots (ticker, fetched_at, provider, payload) "
            "VALUES (?, ?, ?, ?)",
            ("AAPL", "not a date", "yahoo", "{}"),
        )

    assert Store(tmp_path / "test.db").snapshot_age_hours("AAPL") is None


def test_the_estimates_that_cannot_be_read_are_ignored(tmp_path):
    Store(tmp_path / "test.db").list_universe()

    with sqlite3.connect(tmp_path / "test.db") as conn:
        conn.execute(
            "INSERT INTO llm_estimates (ticker, updated_at, snapshot_at, model, payload) "
            "VALUES (?, ?, ?, ?, ?)",
            ("AAPL", utcnow_iso(), utcnow_iso(), "a model", '{"values": {"roe": "x"}}'),
        )

    assert Store(tmp_path / "test.db").get_llm_estimates("AAPL") is None


def test_two_fetches_of_the_same_ticker_do_not_share_a_mark(tmp_path):
    first = utcnow_iso()
    second = utcnow_iso()

    assert first != second


def test_the_snapshot_of_a_ticker_is_read_back(tmp_path):
    store = Store(tmp_path / "test.db")
    fundamentals = Fundamentals(
        ticker="AAPL",
        name="Apple Inc.",
        fetched_at=utcnow_iso(),
        field_sources={"roe": "yahoo"},
    )

    store.save_snapshot(fundamentals)

    read = store.get_snapshot("AAPL")
    assert read is not None
    assert read.name == "Apple Inc."
