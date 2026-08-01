"""Parallel fan-out, dedupe/merge, and error isolation.

Three responsibilities:

1. Query every enabled provider concurrently, so total search time is roughly
   the slowest supplier rather than the sum of them.
2. Merge the two catalogs into one list, so a part both suppliers carry shows
   up once with two links instead of twice.
3. Contain failures. A provider that times out, breaks or loses its session
   becomes a warning line above the results, not an error dialog. Partial
   results beat no results at a parts counter.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from .config import Config
from .models import MergedResult, ProviderOutcome, SearchResult
from .providers import RequestBudget, SearchProvider
from .ranking import rank

log = logging.getLogger(__name__)

__all__ = ["SearchOutcome", "Aggregator"]


@dataclass
class SearchOutcome:
    """Everything one user search produced, including how it went wrong."""

    query: str
    results: list[MergedResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    provider_outcomes: list[ProviderOutcome] = field(default_factory=list)
    elapsed_seconds: float = 0.0

    @property
    def raw_results(self) -> list[SearchResult]:
        return [r for outcome in self.provider_outcomes for r in outcome.results]

    @property
    def any_success(self) -> bool:
        return any(o.ok for o in self.provider_outcomes)

    @property
    def total_raw(self) -> int:
        return sum(len(o.results) for o in self.provider_outcomes)


class Aggregator:
    """Fans a query out across providers and returns one ranked list."""

    def __init__(
        self,
        config: Config,
        providers: list[SearchProvider],
        store=None,
    ) -> None:
        self.config = config
        self.providers = providers
        self.store = store

    # ------------------------------------------------------------------ fan-out

    def search(self, query: str) -> SearchOutcome:
        query = query.strip()
        outcome = SearchOutcome(query=query)
        if not query or not self.providers:
            return outcome

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=max(1, len(self.providers))) as pool:
            # Each provider gets its own budget: one supplier paginating hard
            # must not starve the other of requests.
            futures = {
                pool.submit(
                    provider.search, query,
                    RequestBudget(self.config.app.max_requests_per_search),
                ): provider
                for provider in self.providers
            }
            for future in as_completed(futures):
                provider = futures[future]
                try:
                    outcome.provider_outcomes.append(future.result())
                except Exception as exc:  # noqa: BLE001 - belt and braces
                    log.exception("Provider %s raised unexpectedly: %s", provider.name, exc)
                    outcome.provider_outcomes.append(ProviderOutcome(
                        source=provider.name,
                        error=f"{provider.display_name} failed unexpectedly.",
                        error_kind="network",
                    ))

        # Stable provider order regardless of which finished first.
        order = {p.name: i for i, p in enumerate(self.providers)}
        outcome.provider_outcomes.sort(key=lambda o: order.get(o.source, 99))
        outcome.warnings = [o.error for o in outcome.provider_outcomes if o.error]

        merged = self.merge(outcome.raw_results)
        outcome.results = rank(query, merged, self.config.ranking)
        outcome.elapsed_seconds = time.monotonic() - started

        log.info(
            "Search %r: %d raw -> %d merged in %.2fs (%s)",
            query, outcome.total_raw, len(outcome.results), outcome.elapsed_seconds,
            ", ".join(
                f"{o.source}={len(o.results)}{'!' if o.error else ''}"
                for o in outcome.provider_outcomes
            ) or "no providers",
        )

        self._persist(outcome)
        return outcome

    # ------------------------------------------------------------------ merging

    def merge(self, results: list[SearchResult]) -> list[MergedResult]:
        """Collapse hits describing the same product into one row.

        Two rules, in order of confidence:

        1. **Same normalized part number** — the strong signal. Part numbers
           are manufacturer-assigned identifiers; agreement across suppliers is
           near-conclusive.
        2. **Very high title similarity**, only for results that have no part
           number to compare. Threshold is high (92 by default) and, when both
           sides name a manufacturer, they must agree.

        The bias is deliberately toward under-merging. A duplicate row is a
        minor annoyance; showing two different compressors as one item is the
        kind of mistake that ships the wrong part.
        """
        groups: list[list[SearchResult]] = []
        by_part: dict[str, int] = {}
        threshold = self.config.merge.title_similarity_threshold

        for result in results:
            part = result.normalized_part_number

            if part:
                index = by_part.get(part)
                if index is None:
                    by_part[part] = len(groups)
                    groups.append([result])
                elif self._already_from_source(groups[index], result):
                    continue
                else:
                    groups[index].append(result)
                continue

            index = self._fuzzy_match(result, groups, threshold)
            if index is None:
                groups.append([result])
            elif not self._already_from_source(groups[index], result):
                groups[index].append(result)

        return [MergedResult(results=group) for group in groups]

    @staticmethod
    def _already_from_source(group: list[SearchResult], candidate: SearchResult) -> bool:
        """Keep at most one hit per source per merged row."""
        return any(r.source == candidate.source and r.url == candidate.url for r in group) or any(
            r.source == candidate.source for r in group
        )

    def _fuzzy_match(
        self, candidate: SearchResult, groups: list[list[SearchResult]], threshold: int
    ) -> int | None:
        require_manufacturer = self.config.merge.require_same_manufacturer
        candidate_title = (candidate.title or "").lower()
        if not candidate_title:
            return None

        best_index, best_score = None, 0.0
        for index, group in enumerate(groups):
            for member in group:
                # Never fuzzy-merge into a group that has a part number the
                # candidate could have matched on and did not.
                if member.part_number:
                    continue
                if require_manufacturer and candidate.manufacturer and member.manufacturer:
                    if candidate.manufacturer.lower() != member.manufacturer.lower():
                        continue
                similarity = fuzz.token_set_ratio(candidate_title, (member.title or "").lower())
                if similarity >= threshold and similarity > best_score:
                    best_index, best_score = index, similarity
        return best_index

    # ------------------------------------------------------------------ persistence

    def _persist(self, outcome: SearchOutcome) -> None:
        """Hand every fetched result to the store, never letting it break search."""
        if self.store is None:
            return
        try:
            inserted, updated = self.store.record(outcome.raw_results)
            log.info("indexed %d new, updated %d", inserted, updated)
        except Exception as exc:  # noqa: BLE001 - the index is never load-bearing
            log.warning("Result store write failed: %s", type(exc).__name__)
