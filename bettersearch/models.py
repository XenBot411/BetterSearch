"""Core data structures passed between providers, the aggregator and the UI.

Two levels exist deliberately:

* :class:`SearchResult` is what a single provider returns for a single hit. It
  is deliberately dumb — no scoring, no cross-source knowledge.
* :class:`MergedResult` is the post-dedupe unit the ranker scores and the GUI
  renders. One merged result may carry hits from several sources.

Keeping these separate is what lets a third source (see the v3 roadmap) be
folded in without reshaping anything the UI depends on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

__all__ = [
    "SearchResult",
    "MergedResult",
    "ProviderOutcome",
    "normalize_part_number",
    "looks_like_part_number",
]


_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")
_HAS_DIGIT = re.compile(r"\d")

# Units and quantities that appear in HVAC/refrigeration queries. A token made
# entirely of number-plus-unit pairs is a *specification*, not a part number:
# "1550rpm", "1/3hp", "230v1ph", "20300btuh", "8pc". Without this list the
# part-number heuristic fires on all of them, which sends a descriptive query
# to a part-number index (finding nothing) and wastes a request searching
# "1550rpm" as though it identified a product.
SPEC_UNITS = (
    "HP", "RPM", "PH", "BTUH", "BTU", "TON", "TONS", "SEER", "PSI", "PSIG",
    "MFD", "UF", "AMP", "AMPS", "WATT", "WATTS", "VAC", "VDC", "KW",
    "OZ", "LB", "LBS", "PC", "PCS", "PIECE", "PK", "CFM", "GPM", "IN", "FT",
    "MM", "CM", "V", "A", "W", "K",
)
_SPEC_TOKEN = re.compile(
    r"^(?:\d+(?:" + "|".join(sorted(SPEC_UNITS, key=len, reverse=True)) + r"))+$"
)
# Refrigerant designations — R410A, R22, R134A, R454B. Also specs, not parts.
_REFRIGERANT = re.compile(r"^R\d{2,3}[A-Z]?$")
# Slash- or dash-separated numeric groups: "265/1/60", "208-230/1/60". These are
# volts/phase/hertz, not part numbers. Applied to the raw token, before
# normalization strips the separators that identify them. A bare "69508" has no
# separator and is unaffected; the trade-off is that a purely numeric hyphenated
# part number would be missed, which neither supplier's catalog uses.
_NUMERIC_SPEC = re.compile(r"^\d+(?:[/\-]\d+)+$")


def normalize_part_number(value: str | None) -> str | None:
    """Return a comparison-safe form of a part number.

    Uppercases and strips every non-alphanumeric character, so that
    ``ZP137KCE-TFD-950``, ``zp137kce tfd 950`` and ``ZP137KCETFD950`` all
    collapse to the same key. The original string is always preserved on the
    :class:`SearchResult` for display — this value is for matching only.

    Returns ``None`` for empty input so callers can use a simple truthiness
    check rather than comparing against an empty string.
    """
    if not value:
        return None
    cleaned = _NON_ALNUM.sub("", value).upper()
    return cleaned or None


def looks_like_part_number(token: str, min_length: int = 4) -> bool:
    """Heuristic for "this query token is probably a part or model number".

    Used in three places: choosing which search mode a supplier's query goes
    to, deciding whether to issue an extra part-number-only query variant, and
    deciding whether the ranker's AND-semantics penalty should be waived.

    The base rule is loose — alphanumeric, at least one digit, at least
    ``min_length`` characters. ``ZP137KCE``, ``ZP21LXEPFJ800`` and ``69508``
    qualify; ``compressor`` and ``3`` do not.

    The base rule alone is not enough, though, because counter queries are full
    of specifications that look exactly like part numbers to a regex:
    ``1550rpm``, ``1/3hp``, ``460v``, ``3ton``, ``R410A``. Treating those as
    part numbers is not harmless — it routes a descriptive query to a supplier's
    part-number index, which returns nothing at all. So tokens that are purely
    number-plus-unit, or refrigerant designations, are rejected.
    """
    if len(token) < min_length:
        return False
    if _NUMERIC_SPEC.match(token.strip()):
        return False
    stripped = _NON_ALNUM.sub("", token).upper()
    if len(stripped) < min_length:
        return False
    if not (_HAS_DIGIT.search(stripped) and stripped.isalnum()):
        return False
    if _SPEC_TOKEN.match(stripped) or _REFRIGERANT.match(stripped):
        return False
    return True


@dataclass
class SearchResult:
    """A single hit from a single provider, before any merging or scoring."""

    title: str
    url: str
    snippet: str = ""
    part_number: str | None = None
    source: str = ""
    manufacturer: str | None = None
    price: str | None = None
    image_url: str | None = None

    @property
    def normalized_part_number(self) -> str | None:
        """The part number in comparison form (see :func:`normalize_part_number`)."""
        return normalize_part_number(self.part_number)

    @property
    def haystack(self) -> str:
        """Everything textual about this result, for token-coverage checks."""
        parts = [self.title, self.snippet, self.manufacturer or "", self.part_number or ""]
        return " ".join(p for p in parts if p)

    def merge_key(self) -> str:
        """Stable identity for dedupe *within* one provider's candidate pool."""
        return self.normalized_part_number or self.url.lower()


@dataclass
class ProviderOutcome:
    """What a provider hands back: its results plus how the attempt went.

    Providers never raise into the aggregator. Failures arrive here as a
    populated ``error`` with an empty ``results`` list, which the aggregator
    turns into a non-fatal UI warning.
    """

    source: str
    results: list[SearchResult] = field(default_factory=list)
    error: str | None = None
    error_kind: str | None = None  # "network" | "parse" | "auth" | "config"
    requests_made: int = 0
    elapsed_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass
class MergedResult:
    """One product, assembled from one or more :class:`SearchResult` hits."""

    results: list[SearchResult]
    confidence: int = 0
    component_scores: dict[str, float] = field(default_factory=dict)
    # Free-form per-source notes. Reserved for the v3 internal-webui source,
    # which needs to say "this source disagrees with the others" without any
    # schema change here.
    annotations: dict[str, str] = field(default_factory=dict)

    @property
    def primary(self) -> SearchResult:
        """The hit used for canonical display fields.

        Prefers a result that actually has a part number, then the longest
        title — URI titles are often just the bare SKU, so a Neuco hit usually
        reads better when both are present.
        """
        with_part = [r for r in self.results if r.part_number]
        pool = with_part or self.results
        return max(pool, key=lambda r: len(r.title or ""))

    @property
    def title(self) -> str:
        best = self.primary
        # URI's anchor text is frequently the SKU itself; the description is
        # the human-readable name. Prefer whichever is more informative.
        candidates = [r.snippet for r in self.results if r.snippet]
        if (not best.title or best.title == (best.part_number or "")) and candidates:
            return max(candidates, key=len)
        return best.title

    @property
    def snippet(self) -> str:
        snippets = [r.snippet for r in self.results if r.snippet and r.snippet != self.title]
        return max(snippets, key=len) if snippets else ""

    @property
    def part_number(self) -> str | None:
        for r in self.results:
            if r.part_number:
                return r.part_number
        return None

    @property
    def normalized_part_number(self) -> str | None:
        return normalize_part_number(self.part_number)

    @property
    def sources(self) -> list[str]:
        seen: list[str] = []
        for r in self.results:
            if r.source and r.source not in seen:
                seen.append(r.source)
        return seen

    @property
    def cross_source(self) -> bool:
        """True when independent sources both surfaced this part.

        This is the signal behind the cross-source agreement bonus: two
        suppliers listing the same part number is real evidence the match is
        the part the counter actually wants.
        """
        return len(self.sources) > 1

    @property
    def links(self) -> list[tuple[str, str]]:
        """``(source, url)`` pairs, one per source, in discovery order."""
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for r in self.results:
            if r.source not in seen and r.url:
                out.append((r.source, r.url))
                seen.add(r.source)
        return out

    @property
    def haystack(self) -> str:
        return " ".join(r.haystack for r in self.results)

    def bucket(self) -> str:
        """Display bucket for the confidence badge: high / medium / low."""
        if self.confidence >= 80:
            return "high"
        if self.confidence >= 50:
            return "medium"
        return "low"

    @classmethod
    def from_results(cls, results: Iterable[SearchResult]) -> "MergedResult":
        return cls(results=list(results))
