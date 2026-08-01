"""Ranking and merge tests — the behavioural spec for the confidence score.

These need no network and no fixtures. They encode the decisions that make the
tool worth having, so if a weight is retuned and one of these goes red, the
tuning is wrong rather than the test.
"""

from __future__ import annotations

import pytest

from bettersearch.aggregator import Aggregator
from bettersearch.config import AppConfig, Config, MergeConfig, RankingConfig
from bettersearch.models import MergedResult, SearchResult
from bettersearch.ranking import meaningful_tokens, rank, score, term_coverage


def make(source: str, title: str, part: str | None = None, snippet: str = "", **kw) -> SearchResult:
    return SearchResult(title=title, url=f"https://{source}.example/{part or title}",
                        snippet=snippet, part_number=part, source=source, **kw)


def merged(*results: SearchResult) -> MergedResult:
    return MergedResult(results=list(results))


@pytest.fixture
def cfg() -> RankingConfig:
    return RankingConfig()


def aggregator_with(merge_config: MergeConfig | None = None) -> Aggregator:
    config = Config(
        app=AppConfig(), ranking=RankingConfig(),
        merge=merge_config or MergeConfig(), providers=[],
    )
    return Aggregator(config, providers=[])


# ------------------------------------------------------- part numbers win

def test_exact_part_number_outranks_generic_word_match(cfg):
    """Typing a part number must put that part first, full stop."""
    exact = merged(make("uri", "Copeland Scroll Compressor", part="ZP137KCE-TFD-950",
                        snippet="460v3ph 168,000btu R410A Comp."))
    generic = merged(make("uri", "Compressor Mounting Grommet Kit", part="12345",
                          snippet="Universal compressor grommets"))

    ranked = rank("ZP137KCE-TFD-950", [generic, exact], cfg)
    assert ranked[0] is exact
    assert ranked[0].confidence >= 80, "an exact part hit belongs in the green band"
    assert ranked[0].confidence > ranked[1].confidence


def test_part_number_match_survives_punctuation_differences(cfg):
    result = merged(make("neuco", "Copeland ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"))
    spaced = score("zp137kce tfd 950", result, cfg)
    dashed = score("ZP137KCE-TFD-950", result, cfg)
    assert spaced.part_number == 100.0
    assert dashed.part_number == 100.0


def test_result_without_a_part_number_scores_zero_on_that_signal(cfg):
    result = merged(make("uri", "Assorted Fittings Bin"))
    assert score("ZP137", result, cfg).part_number == 0.0


# ------------------------------------------------- cross-source corroboration

def test_cross_source_result_outranks_identical_single_source_result(cfg):
    """Independent agreement between two suppliers is real evidence."""
    both = merged(
        make("uri", "Copeland Scroll Compressor", part="ZP137KCE-TFD-950"),
        make("neuco", "Copeland ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
    )
    one = merged(make("uri", "Copeland Scroll Compressor", part="ZP137KCE-TFD-951"))

    ranked = rank("copeland scroll compressor", [one, both], cfg)
    assert ranked[0] is both
    assert both.confidence > one.confidence
    assert both.cross_source and not one.cross_source


def test_merged_result_exposes_both_links(cfg):
    both = merged(
        make("uri", "Copeland Scroll Compressor", part="ZP137KCE-TFD-950"),
        make("neuco", "Copeland ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
    )
    assert [source for source, _ in both.links] == ["uri", "neuco"]
    assert len({url for _, url in both.links}) == 2


# ------------------------------------------------------- the AND-semantics fix

def test_all_terms_beat_one_term_even_with_a_higher_raw_title_score(cfg):
    """The whole reason this tool exists.

    ``noise`` is engineered to win on raw fuzzy title match — its title is
    almost exactly one of the query's terms, which ``token_set_ratio`` rewards
    heavily — while matching only that one term of four. ``real`` matches every
    term but scores lower before the penalty. The AND penalty must flip them.
    """
    query = "copeland scroll compressor 3 ton"
    noise = merged(make("uri", "Compressor", part="99999", snippet="Compressor"))
    real = merged(make("uri", "Copeland Scroll Compressor 3 Ton R410A",
                       part="ZP137KCE-TFD-950",
                       snippet="Copeland scroll compressor, 3 ton"))

    noise_score = score(query, noise, cfg)
    real_score = score(query, real, cfg)

    # token_set_ratio saturates at 100 when one token set is a subset of the
    # other, so a result titled with a single query word ties a result that
    # matches every word. That saturation *is* the pathology — raw title fuzz
    # cannot tell these two apart, and something else has to.
    assert noise_score.title_fuzz >= real_score.title_fuzz, (
        "precondition: the noise result must not look worse on raw title fuzz alone"
    )
    assert noise_score.title_fuzz == 100.0
    ranked = rank(query, [noise, real], cfg)
    assert ranked[0] is real
    assert real.confidence > noise.confidence


def test_penalty_scales_with_how_many_terms_are_present(cfg):
    query = "copeland scroll compressor r410a"
    full = merged(make("uri", "Copeland Scroll Compressor R410A", part="A1"))
    half = merged(make("uri", "Copeland Scroll Motor Bracket", part="A2"))
    sparse = merged(make("uri", "Compressor Bracket", part="A3"))

    coverages = [term_coverage(query, r, cfg) for r in (full, half, sparse)]
    assert coverages[0] > coverages[1] > coverages[2]

    penalties = [score(query, r, cfg).penalty for r in (full, half, sparse)]
    assert penalties[0] == pytest.approx(1.0, abs=0.01)
    assert penalties[1] < penalties[0]
    assert penalties[2] < penalties[1]
    assert penalties[2] >= cfg.penalty_floor


def test_exact_part_hit_is_not_penalised_for_mismatched_words(cfg):
    """Someone types the part number plus their own words for it.

    The catalog's phrasing differs, so term coverage is low — but the part
    number is exact, and an exact part number is correct regardless of what
    the surrounding words say.
    """
    query = "ZP137KCE-TFD-950 rooftop unit replacement compressor"
    result = merged(make("neuco", "Copeland ZP137KCE-TFD-950", part="ZP137KCE-TFD-950",
                         snippet="460v3ph 168,000btu R410A Comp."))

    breakdown = score(query, result, cfg)
    assert breakdown.penalty_waived is True
    assert breakdown.penalty == 1.0
    assert breakdown.coverage < 1.0, "precondition: descriptive words genuinely do not match"
    assert result_confidence(query, result, cfg) >= 80


def test_bare_part_number_query_still_lands_in_the_green_band(cfg):
    """Acceptance criterion: a known part number returns high confidence.

    The weighted blend alone cannot deliver this — a bare part number has
    almost no fuzzy overlap with a prose product title — so the exact-hit
    confidence floor is what makes the badge honest.
    """
    result = merged(make("uri", "Copeland Scroll Compressor", part="ZP137KCE-TFD-950"))
    rank("ZP137KCE-TFD-950", [result], cfg)
    assert result.confidence >= 80
    assert result.bucket() == "high"


def test_cross_source_exact_hit_outranks_single_source_exact_hit(cfg):
    """The floor must not flatten everything above it into a tie."""
    both = merged(
        make("uri", "Copeland Scroll Compressor ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
        make("neuco", "Copeland ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
    )
    one = merged(make("uri", "Copeland Scroll Compressor ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"))
    ranked = rank("copeland zp137kce-tfd-950 compressor", [one, both], cfg)
    assert ranked[0] is both
    assert both.confidence > one.confidence


def test_penalty_is_not_waived_for_a_near_miss_part_number(cfg):
    """A part number that is close but not equal must not skip the penalty —
    that is how you end up shipping the wrong compressor."""
    query = "ZP137KCE-TFD-950 compressor"
    near = merged(make("neuco", "Copeland ZP137KCE-TFD-951", part="ZP137KCE-TFD-951"))
    assert score(query, near, cfg).penalty_waived is False


def result_confidence(query, result, cfg) -> int:
    rank(query, [result], cfg)
    return result.confidence


# ------------------------------------------------------------- degenerate input

def test_empty_and_garbage_queries_score_low(cfg):
    result = merged(make("uri", "Copeland Scroll Compressor", part="ZP137KCE-TFD-950"))
    for query in ("", "   ", "qqqzzzxx", "asdfghjkl zxcvbnm"):
        rank(query, [result], cfg)
        assert result.confidence < 50, f"{query!r} should not produce a confident match"


def test_spec_tokens_are_not_mistaken_for_part_numbers():
    """Counter queries are full of specs that look like part numbers to a regex.

    Getting this wrong is not cosmetic: a spec token classified as a part
    number routes the whole query to a supplier's part-number index, which
    returns nothing for descriptive searches.
    """
    from bettersearch.models import looks_like_part_number

    for real in ("ZP137KCE-TFD-950", "ZP21LXEPFJ800", "69508", "ZPS40LXETFD800"):
        assert looks_like_part_number(real), f"{real} is a real part number"

    for spec in ("1550rpm", "1/3hp", "460v", "3ton", "R410A", "R22",
                 "230v1ph", "20300btuh", "265/1/60", "208-230/1/60", "8-Piece"):
        assert not looks_like_part_number(spec), f"{spec} is a specification"


def test_meaningful_tokens_drops_stop_words_and_short_tokens(cfg):
    assert meaningful_tokens("the compressor for a 3 ton unit", cfg) == ["compressor", "ton", "unit"]


def test_scores_stay_inside_the_display_range(cfg):
    result = merged(
        make("uri", "Copeland Scroll Compressor ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
        make("neuco", "Copeland ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
    )
    breakdown = score("copeland scroll compressor zp137kce-tfd-950", result, cfg)
    assert 0.0 <= breakdown.final <= 100.0


def test_buckets_map_to_the_documented_bands():
    result = merged(make("uri", "x", part="1"))
    for confidence, expected in ((95, "high"), (80, "high"), (79, "medium"),
                                 (50, "medium"), (49, "low"), (0, "low")):
        result.confidence = confidence
        assert result.bucket() == expected


def test_component_scores_are_retained_for_the_explain_view(cfg):
    result = merged(make("uri", "Copeland Scroll Compressor", part="ZP137"))
    rank("copeland compressor", [result], cfg)
    assert set(result.component_scores) >= {
        "title_fuzz", "part_number", "token_coverage", "cross_source", "blend", "final",
    }
    assert "AND penalty" in result.annotations["explain"]


# ------------------------------------------------------------------- merging

def test_same_part_number_across_sources_merges_into_one_row():
    agg = aggregator_with()
    merged_rows = agg.merge([
        make("uri", "Copeland Scroll Compressor", part="ZP137KCE-TFD-950"),
        make("neuco", "Copeland ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
    ])
    assert len(merged_rows) == 1
    assert merged_rows[0].sources == ["uri", "neuco"]


def test_part_number_merge_is_punctuation_insensitive():
    agg = aggregator_with()
    merged_rows = agg.merge([
        make("uri", "Compressor", part="ZP137KCE TFD 950"),
        make("neuco", "Copeland Compressor", part="zp137kce-tfd-950"),
    ])
    assert len(merged_rows) == 1


def test_similar_but_different_model_numbers_do_not_collapse():
    """The expensive mistake this threshold exists to prevent.

    Two titles differing by one character in the model number are ~97% similar
    by fuzzy match, but they are different compressors. The part-number rule
    must win over the title-similarity rule.
    """
    agg = aggregator_with()
    merged_rows = agg.merge([
        make("uri", "Copeland Scroll Compressor ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
        make("neuco", "Copeland Scroll Compressor ZP137KCE-TFD-951", part="ZP137KCE-TFD-951"),
    ])
    assert len(merged_rows) == 2
    assert {r.part_number for r in merged_rows} == {"ZP137KCE-TFD-950", "ZP137KCE-TFD-951"}


def test_partless_results_merge_only_on_very_high_title_similarity():
    agg = aggregator_with()
    merged_rows = agg.merge([
        make("uri", "Ratcheting Combination Wrench Set, SAE, 8-Piece"),
        make("neuco", "Ratcheting Combination Wrench Set SAE 8 Piece"),
        make("neuco", "Adjustable Pipe Wrench, 14 inch"),
    ])
    assert len(merged_rows) == 2
    assert any(len(row.results) == 2 for row in merged_rows)


def test_partless_results_with_different_manufacturers_do_not_merge():
    agg = aggregator_with(MergeConfig(require_same_manufacturer=True))
    merged_rows = agg.merge([
        make("uri", "Combination Wrench Set 8 Piece", manufacturer="Klein Tools"),
        make("neuco", "Combination Wrench Set 8 Piece", manufacturer="Ridgid"),
    ])
    assert len(merged_rows) == 2


def test_merge_keeps_at_most_one_hit_per_source():
    agg = aggregator_with()
    merged_rows = agg.merge([
        make("uri", "Compressor A", part="ZP137KCE-TFD-950"),
        make("uri", "Compressor A duplicate listing", part="ZP137KCE-TFD-950"),
        make("neuco", "Copeland ZP137KCE-TFD-950", part="ZP137KCE-TFD-950"),
    ])
    assert len(merged_rows) == 1
    assert merged_rows[0].sources == ["uri", "neuco"]
    assert len(merged_rows[0].results) == 2


def test_merged_display_prefers_the_more_informative_title():
    """One source titles tiles with the bare SKU; the row should not."""
    row = merged(
        make("uri", "69508", part="69508", snippet="Ratcheting Combination Wrench Set"),
        make("neuco", "Klein 69508", part="69508", snippet="Ratcheting wrench set"),
    )
    assert row.title != "69508"
