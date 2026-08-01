"""Relevance scoring — the actual product.

The suppliers' own search endpoints are recall machines. One of them ORs the
query terms together and sorts what comes back by sales volume. Neither is
trying to answer "which of these is the part". This module is where that
question gets answered, and it is why the tool exists.

The score is a weighted blend of four independent signals, then a
multiplicative penalty:

    blend  = 0.45 * fuzzy title relevance
           + 0.30 * part-number match
           + 0.15 * query-token coverage
           + 0.10 * cross-source agreement

    final  = blend * (0.35 + 0.65 * c)          where c = term coverage

That last line is the important one. It converts OR results into AND results
after the fact: a hit containing every meaningful query term keeps its whole
score, one containing half loses about a third, one containing a single term
of four is crushed to the bottom of the list regardless of how well that one
term matched. This is what stops a search for "copeland scroll compressor
3 ton" from being topped by a best-selling item whose only connection to the
query is the word "compressor".

The one exception: an exact part-number hit skips the penalty entirely. If
someone types a part number and the descriptive words around it do not match
the catalog's phrasing, the part number is still right and the words are still
noise.

Every function here is pure — no I/O, no network, no clock — so the whole
ranker is directly unit-testable, which is what makes it safe to retune.
"""

from __future__ import annotations

from dataclasses import dataclass

from rapidfuzz import fuzz

from .config import RankingConfig
from .models import MergedResult, normalize_part_number, looks_like_part_number

__all__ = [
    "ScoreBreakdown",
    "meaningful_tokens",
    "title_relevance",
    "part_number_score",
    "token_coverage",
    "cross_source_score",
    "term_coverage",
    "score",
    "rank",
]


@dataclass
class ScoreBreakdown:
    """Component scores retained so the UI can explain a ranking.

    Kept on every result rather than computed on demand: when someone at the
    counter asks why an obviously-wrong item ranked third, the answer needs to
    be one hover away, not a debugging session.
    """

    title_fuzz: float = 0.0
    part_number: float = 0.0
    token_coverage: float = 0.0
    cross_source: float = 0.0
    blend: float = 0.0
    coverage: float = 0.0
    penalty: float = 1.0
    penalty_waived: bool = False
    final: float = 0.0

    def as_dict(self) -> dict[str, float]:
        return {
            "title_fuzz": round(self.title_fuzz, 1),
            "part_number": round(self.part_number, 1),
            "token_coverage": round(self.token_coverage, 1),
            "cross_source": round(self.cross_source, 1),
            "blend": round(self.blend, 1),
            "coverage": round(self.coverage, 3),
            "penalty": round(self.penalty, 3),
            "penalty_waived": float(self.penalty_waived),
            "final": round(self.final, 1),
        }

    def explain(self) -> str:
        lines = [
            f"title match      {self.title_fuzz:5.1f}",
            f"part number      {self.part_number:5.1f}",
            f"token coverage   {self.token_coverage:5.1f}",
            f"cross-source     {self.cross_source:5.1f}",
            f"weighted blend   {self.blend:5.1f}",
        ]
        if self.penalty_waived:
            lines.append("AND penalty      waived (exact part-number hit)")
            lines.append("confidence floor applied for exact part-number match")
        else:
            lines.append(
                f"AND penalty      x{self.penalty:.2f}  "
                f"({self.coverage * 100:.0f}% of query terms present)"
            )
        lines.append(f"final            {self.final:5.1f}")
        return "\n".join(lines)


def meaningful_tokens(query: str, cfg: RankingConfig) -> list[str]:
    """Query tokens worth scoring against: long enough, not stop-words.

    Short tokens are dropped because they match everything; stop-words because
    catalog descriptions are full of them. Note that this deliberately keeps
    numeric tokens like ``410`` when they clear the length bar.
    """
    stop = {w.lower() for w in cfg.stop_words}
    tokens = []
    for raw in query.split():
        token = raw.strip().strip(",;:()[]")
        if len(token) < cfg.min_token_length:
            continue
        if token.lower() in stop:
            continue
        tokens.append(token)
    return tokens


def title_relevance(query: str, result: MergedResult) -> float:
    """Order-insensitive fuzzy match of the query against the product title.

    ``token_set_ratio`` is the right variant here because catalog titles put
    words in a different order than people type them ("Wrench Set, Combination"
    vs "combination wrench set") and it handles that without penalty.
    """
    title = result.title or ""
    if not title or not query.strip():
        return 0.0
    return float(fuzz.token_set_ratio(query.lower(), title.lower()))


def part_number_score(query: str, result: MergedResult, cfg: RankingConfig) -> float:
    """How well the query identifies this result's part number.

    Full marks for an exact match on the whole query or on any single token —
    someone typing a bare part number, or a part number with words around it,
    should both land. Anything less falls back to a partial ratio, and a
    result with no part number at all scores zero rather than being guessed at.
    """
    part = result.normalized_part_number
    if not part:
        return 0.0

    normalized_query = normalize_part_number(query)
    if normalized_query and normalized_query == part:
        return 100.0
    for token in query.split():
        if normalize_part_number(token) == part:
            return 100.0

    if not normalized_query:
        return 0.0
    return float(fuzz.partial_ratio(normalized_query, part))


def token_coverage(query: str, result: MergedResult, cfg: RankingConfig) -> float:
    """Fraction of meaningful query tokens literally present in the text."""
    tokens = meaningful_tokens(query, cfg)
    if not tokens:
        return 0.0
    haystack = result.haystack.lower()
    hits = sum(1 for t in tokens if t.lower() in haystack)
    return 100.0 * hits / len(tokens)


def cross_source_score(result: MergedResult) -> float:
    """Independent corroboration bonus.

    Two suppliers independently returning the same part number for the same
    query is real evidence — it is not something an OR-search accident
    produces on both sites at once.
    """
    return 100.0 if result.cross_source else 0.0


def _token_present(token: str, haystack: str, part: str | None, cfg: RankingConfig) -> bool:
    """Fuzzy presence test used by the AND penalty.

    Fuzzy rather than exact because catalogs abbreviate ("compressor" vs
    "Comp.", "refrigerant" vs "REFRIG") and a strict substring test would
    punish correct results for the catalog's shorthand.
    """
    lowered = token.lower()
    if lowered in haystack:
        return True
    if part and normalize_part_number(token) and normalize_part_number(token) in part:
        return True
    return fuzz.partial_ratio(lowered, haystack) >= cfg.token_present_threshold


def term_coverage(query: str, result: MergedResult, cfg: RankingConfig) -> float:
    """``c`` in the penalty formula: 0.0–1.0 fraction of query terms present."""
    tokens = meaningful_tokens(query, cfg)
    if not tokens:
        return 1.0
    haystack = result.haystack.lower()
    part = result.normalized_part_number
    present = sum(1 for t in tokens if _token_present(t, haystack, part, cfg))
    return present / len(tokens)


def _exact_part_hit(query: str, result: MergedResult, cfg: RankingConfig) -> bool:
    """True when a part-number-looking query token exactly equals the result's part."""
    part = result.normalized_part_number
    if not part:
        return False
    normalized_query = normalize_part_number(query)
    if normalized_query == part:
        return True
    return any(
        looks_like_part_number(token, cfg.part_number_min_length)
        and normalize_part_number(token) == part
        for token in query.split()
    )


def score(query: str, result: MergedResult, cfg: RankingConfig | None = None) -> ScoreBreakdown:
    """Score one merged result, returning the full breakdown."""
    cfg = cfg or RankingConfig()
    weights = cfg.weights()

    breakdown = ScoreBreakdown(
        title_fuzz=title_relevance(query, result),
        part_number=part_number_score(query, result, cfg),
        token_coverage=token_coverage(query, result, cfg),
        cross_source=cross_source_score(result),
    )
    breakdown.blend = (
        weights["title_fuzz"] * breakdown.title_fuzz
        + weights["part_number"] * breakdown.part_number
        + weights["token_coverage"] * breakdown.token_coverage
        + weights["cross_source"] * breakdown.cross_source
    )

    breakdown.coverage = term_coverage(query, result, cfg)
    breakdown.penalty_waived = _exact_part_hit(query, result, cfg)
    breakdown.penalty = (
        1.0 if breakdown.penalty_waived
        else cfg.penalty_floor + cfg.penalty_span * breakdown.coverage
    )
    final = breakdown.blend * breakdown.penalty

    if breakdown.penalty_waived:
        # Waiving the penalty is not enough on its own. When someone types a
        # bare part number, the fuzzy match between that number and a prose
        # product title is near zero, which drags a *correct* result down to
        # around 54/100 — an amber badge on an exact hit. So an exact
        # part-number match also sets a confidence floor. The blend can still
        # push it higher (cross-source agreement does), it just cannot pull it
        # below the high-confidence band.
        final = max(final, cfg.exact_part_confidence_floor)

    breakdown.final = max(0.0, min(100.0, final))
    return breakdown


def rank(
    query: str, results: list[MergedResult], cfg: RankingConfig | None = None
) -> list[MergedResult]:
    """Score every result in place and return them sorted best-first.

    Ties break toward cross-source results, then toward results that have a
    part number at all — both are proxies for "this is a real catalog item
    rather than a near-miss".
    """
    cfg = cfg or RankingConfig()
    for result in results:
        breakdown = score(query, result, cfg)
        result.confidence = int(round(breakdown.final))
        result.component_scores = breakdown.as_dict()
        result.annotations["explain"] = breakdown.explain()
    results.sort(
        key=lambda r: (r.confidence, r.cross_source, bool(r.part_number)),
        reverse=True,
    )
    return results
