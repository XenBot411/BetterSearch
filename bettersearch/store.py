"""Write-through result store — an index that builds itself from real usage.

The problem this is groundwork for: the primary supplier's site has no
browsable catalog. Product pages are reachable only through search, and there
is no robots.txt or sitemap to enumerate them from, so a conventional crawler
has nothing to crawl. You cannot build an index of that catalog by walking it.

You can, however, build one by *using* it. Every result the tool fetches gets
written here. After a few weeks of counter searches the local database covers
precisely the parts this branch actually looks up — which is a far more useful
index than a complete one, and it cost nothing to build.

**v2 ships the write path only.** Nothing reads from this database and search
behaviour does not change. v3 adds a ``LocalIndexProvider`` behind the same
:class:`~bettersearch.providers.base.SearchProvider` interface that queries the
FTS5 table first: instant, offline-capable, and AND-semantics by construction.
The schema below is the contract that provider will read against, so it is
documented in the README as well as here.

Failure policy: every write is wrapped. A corrupt or locked database produces
a log line and nothing else. The index is never allowed to affect a search.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .config import app_data_dir
from .models import SearchResult, normalize_part_number

log = logging.getLogger(__name__)

__all__ = ["ResultStore", "SCHEMA_VERSION"]

SCHEMA_VERSION = 1
DB_FILENAME = "results.sqlite3"

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS results (
    id                  INTEGER PRIMARY KEY,
    dedupe_key          TEXT    NOT NULL,   -- normalized part number, else url
    part_number         TEXT,               -- as displayed
    part_number_norm    TEXT,               -- uppercased, alphanumerics only
    title               TEXT    NOT NULL,
    snippet             TEXT    NOT NULL DEFAULT '',
    url                 TEXT    NOT NULL,
    source              TEXT    NOT NULL,
    manufacturer        TEXT,
    price               TEXT,
    first_seen          TEXT    NOT NULL,
    last_seen           TEXT    NOT NULL,
    times_seen          INTEGER NOT NULL DEFAULT 1,
    UNIQUE (source, dedupe_key)
);

CREATE INDEX IF NOT EXISTS idx_results_part ON results (part_number_norm);
CREATE INDEX IF NOT EXISTS idx_results_last_seen ON results (last_seen);

-- Content-linked FTS index. `content=` keeps the text stored once; the
-- triggers below keep the shadow table in step with every write.
CREATE VIRTUAL TABLE IF NOT EXISTS results_fts USING fts5 (
    title, snippet, part_number,
    content='results',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS results_ai AFTER INSERT ON results BEGIN
    INSERT INTO results_fts (rowid, title, snippet, part_number)
    VALUES (new.id, new.title, new.snippet, COALESCE(new.part_number, ''));
END;

CREATE TRIGGER IF NOT EXISTS results_ad AFTER DELETE ON results BEGIN
    INSERT INTO results_fts (results_fts, rowid, title, snippet, part_number)
    VALUES ('delete', old.id, old.title, old.snippet, COALESCE(old.part_number, ''));
END;

CREATE TRIGGER IF NOT EXISTS results_au AFTER UPDATE ON results BEGIN
    INSERT INTO results_fts (results_fts, rowid, title, snippet, part_number)
    VALUES ('delete', old.id, old.title, old.snippet, COALESCE(old.part_number, ''));
    INSERT INTO results_fts (rowid, title, snippet, part_number)
    VALUES (new.id, new.title, new.snippet, COALESCE(new.part_number, ''));
END;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ResultStore:
    """SQLite persistence for fetched results. Write-only in v2."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else (app_data_dir() / DB_FILENAME)
        self._lock = threading.Lock()
        self._ready = False
        self._fts = True

    # ------------------------------------------------------------------ setup

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self) -> None:
        """Create the schema. Degrades to a plain table if FTS5 is unavailable."""
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                try:
                    conn.executescript(SCHEMA)
                except sqlite3.OperationalError as exc:
                    if "fts5" not in str(exc).lower():
                        raise
                    # Some minimal SQLite builds omit FTS5. The write path still
                    # works; v3's read path would need the index rebuilt later.
                    log.warning("SQLite build lacks FTS5; storing results without a text index.")
                    self._fts = False
                    conn.executescript(SCHEMA.split("-- Content-linked")[0])
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            self._ready = True
            log.info("Result store ready at %s (fts5=%s)", self.path, self._fts)

    # ------------------------------------------------------------------ writing

    @staticmethod
    def _dedupe_key(result: SearchResult) -> str:
        return result.normalized_part_number or result.url.lower()

    def record(self, results: Iterable[SearchResult]) -> tuple[int, int]:
        """Upsert a batch of results. Returns ``(inserted, updated)``.

        Upsert key is ``(source, part number)``, falling back to
        ``(source, url)`` when a result has no part number. Keeping ``source``
        in the key is intentional: the same physical part carried by two
        suppliers is two catalog entries with two URLs and two prices, and
        collapsing them here would throw away information the ranker uses.
        """
        batch = [r for r in results if r and r.url and r.title]
        if not batch:
            return (0, 0)

        self.initialize()
        inserted = updated = 0
        now = _now()

        with self._lock, self._connect() as conn:
            for result in batch:
                key = self._dedupe_key(result)
                row = conn.execute(
                    "SELECT id, times_seen FROM results WHERE source = ? AND dedupe_key = ?",
                    (result.source, key),
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO results (
                            dedupe_key, part_number, part_number_norm, title, snippet,
                            url, source, manufacturer, price, first_seen, last_seen, times_seen
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        """,
                        (
                            key, result.part_number,
                            normalize_part_number(result.part_number),
                            result.title, result.snippet or "", result.url, result.source,
                            result.manufacturer, result.price, now, now,
                        ),
                    )
                    inserted += 1
                else:
                    conn.execute(
                        """
                        UPDATE results
                           SET title = ?, snippet = ?, url = ?, manufacturer = ?,
                               price = ?, last_seen = ?, times_seen = ?
                         WHERE id = ?
                        """,
                        (
                            result.title, result.snippet or "", result.url,
                            result.manufacturer, result.price, now,
                            row["times_seen"] + 1, row["id"],
                        ),
                    )
                    updated += 1
        return (inserted, updated)

    # ------------------------------------------------------------------ stats

    def stats(self) -> dict[str, int]:
        """Row counts, for the log line and the About box. Never raises."""
        try:
            self.initialize()
            with self._lock, self._connect() as conn:
                total = conn.execute("SELECT COUNT(*) FROM results").fetchone()[0]
                by_source = {
                    row["source"]: row["n"] for row in conn.execute(
                        "SELECT source, COUNT(*) AS n FROM results GROUP BY source"
                    )
                }
            return {"total": total, **by_source}
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read store stats: %s", type(exc).__name__)
            return {}
