"""Fan-out, graceful degradation and persistence.

These use fake providers rather than the network. What is being tested is the
aggregator's contract — one supplier failing must not take the search with it,
and the result store must never be able to break a search — not whether either
site is up.
"""

from __future__ import annotations

import threading
import time

import pytest

from bettersearch.aggregator import Aggregator
from bettersearch.config import AppConfig, Config, MergeConfig, ProviderConfig, RankingConfig
from bettersearch.models import ProviderOutcome, SearchResult
from bettersearch.providers.base import SearchProvider


class FakeProvider(SearchProvider):
    """A provider that returns canned results, or fails, or stalls."""

    kind = "fake"

    def __init__(self, name, results=None, error=None, delay=0.0):
        config = ProviderConfig(
            name=name, kind="fake", display_name=name.upper(),
            credential_label=name, search_url="https://example.invalid/search",
        )
        super().__init__(config, AppConfig())
        self._results = results or []
        self._error = error
        self._delay = delay
        self.called = threading.Event()

    def search(self, query, budget=None):
        self.called.set()
        if self._delay:
            time.sleep(self._delay)
        if self._error:
            return ProviderOutcome(source=self.name, error=self._error, error_kind="network")
        return ProviderOutcome(source=self.name, results=list(self._results))

    def _search(self, query, budget):  # pragma: no cover - bypassed above
        return list(self._results)

    def parse(self, body):  # pragma: no cover - not used
        return []


def result(source, title, part=None, **kw):
    return SearchResult(title=title, url=f"https://{source}.invalid/{part or title}",
                        part_number=part, source=source, **kw)


@pytest.fixture
def config():
    return Config(app=AppConfig(), ranking=RankingConfig(), merge=MergeConfig(), providers=[])


def test_both_providers_are_queried_and_results_are_combined(config):
    a = FakeProvider("uri", [result("uri", "Copeland Scroll Compressor", "ZP137KCE-TFD-950")])
    b = FakeProvider("neuco", [result("neuco", "Copeland ZP137KCE-TFD-950", "ZP137KCE-TFD-950")])

    outcome = Aggregator(config, [a, b]).search("copeland compressor")

    assert a.called.is_set() and b.called.is_set()
    assert len(outcome.results) == 1, "same part number from both sources merges"
    assert outcome.results[0].sources == ["uri", "neuco"]
    assert not outcome.warnings


def test_one_source_failing_degrades_gracefully(config):
    """Acceptance criterion: kill one source, the other still returns."""
    working = FakeProvider("uri", [result("uri", "Klein Ratcheting Wrench", "68310")])
    broken = FakeProvider("neuco", error="NEUCO unavailable — showing URI results only")

    outcome = Aggregator(config, [working, broken]).search("klein wrench")

    assert len(outcome.results) == 1
    assert outcome.warnings == ["NEUCO unavailable — showing URI results only"]
    assert outcome.any_success


def test_every_source_failing_produces_warnings_and_no_crash(config):
    outcome = Aggregator(config, [
        FakeProvider("uri", error="URI unavailable"),
        FakeProvider("neuco", error="NEUCO unavailable"),
    ]).search("anything")

    assert outcome.results == []
    assert len(outcome.warnings) == 2
    assert not outcome.any_success


def test_a_provider_raising_is_contained(config):
    class Exploding(FakeProvider):
        def search(self, query, budget=None):
            raise RuntimeError("boom")

    outcome = Aggregator(config, [
        Exploding("neuco"),
        FakeProvider("uri", [result("uri", "Wrench", "1")]),
    ]).search("wrench")

    assert len(outcome.results) == 1
    assert any("failed unexpectedly" in w for w in outcome.warnings)


def test_fan_out_is_parallel_not_sequential(config):
    """Two slow providers must take about as long as one, not twice as long."""
    providers = [
        FakeProvider("uri", [result("uri", "A", "1")], delay=0.30),
        FakeProvider("neuco", [result("neuco", "B", "2")], delay=0.30),
    ]
    started = time.monotonic()
    Aggregator(config, providers).search("slow")
    assert time.monotonic() - started < 0.55


def test_provider_outcome_order_is_stable_regardless_of_finish_order(config):
    providers = [
        FakeProvider("uri", [result("uri", "A", "1")], delay=0.15),
        FakeProvider("neuco", [result("neuco", "B", "2")]),
    ]
    outcome = Aggregator(config, providers).search("x")
    assert [o.source for o in outcome.provider_outcomes] == ["uri", "neuco"]


def test_empty_query_short_circuits_without_touching_providers(config):
    provider = FakeProvider("uri", [result("uri", "A", "1")])
    outcome = Aggregator(config, [provider]).search("   ")
    assert outcome.results == []
    assert not provider.called.is_set()


# ------------------------------------------------------------------- store

def test_results_are_written_to_the_store(config, tmp_path):
    from bettersearch.store import ResultStore

    store = ResultStore(tmp_path / "results.sqlite3")
    provider = FakeProvider("uri", [
        result("uri", "Klein Ratcheting Wrench", "68310"),
        result("uri", "Combination Wrench Set", "68400"),
    ])
    aggregator = Aggregator(config, [provider], store=store)

    aggregator.search("wrench")
    assert store.stats()["total"] == 2

    # Searching again updates rather than duplicating.
    aggregator.search("wrench set")
    assert store.stats()["total"] == 2


def test_a_broken_store_cannot_break_a_search(config):
    class BrokenStore:
        def record(self, results):
            raise RuntimeError("disk on fire")

    outcome = Aggregator(
        config, [FakeProvider("uri", [result("uri", "Wrench", "1")])], store=BrokenStore(),
    ).search("wrench")

    assert len(outcome.results) == 1, "the index is never allowed to be load-bearing"


def test_store_records_the_same_part_separately_per_source(config, tmp_path):
    from bettersearch.store import ResultStore

    store = ResultStore(tmp_path / "results.sqlite3")
    aggregator = Aggregator(config, [
        FakeProvider("uri", [result("uri", "Copeland Compressor", "ZP137KCE-TFD-950")]),
        FakeProvider("neuco", [result("neuco", "Copeland ZP137KCE-TFD-950", "ZP137KCE-TFD-950")]),
    ], store=store)

    aggregator.search("copeland")
    stats = store.stats()
    assert stats["total"] == 2, "two catalog entries, two URLs, two prices"
    assert stats["uri"] == 1 and stats["neuco"] == 1


def test_store_full_text_index_stays_in_sync(tmp_path):
    """v3's read path depends on the FTS triggers actually firing."""
    import sqlite3

    from bettersearch.store import ResultStore

    store = ResultStore(tmp_path / "results.sqlite3")
    store.record([result("uri", "Klein Ratcheting Refrigeration Wrench", "68310")])

    with sqlite3.connect(store.path) as conn:
        rows = conn.execute(
            "SELECT title FROM results_fts WHERE results_fts MATCH 'ratcheting'"
        ).fetchall()
    assert len(rows) == 1
    assert "Ratcheting" in rows[0][0]
