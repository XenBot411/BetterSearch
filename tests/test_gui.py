"""Widget behaviour tests.

These run offscreen, so they work without a display. They cover the things
that broke in real use and would break silently again: text that must wrap,
lazy loading that must stay lazy, and the theme swap reaching the one widget a
global stylesheet cannot style.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from bettersearch.models import MergedResult, SearchResult  # noqa: E402
from bettersearch.providers.uri_provider import Branch, StockInfo  # noqa: E402
from bettersearch.ranking import rank  # noqa: E402
from bettersearch import theme  # noqa: E402


def shown(widget) -> bool:
    """Whether a widget is set visible, independent of its ancestors.

    ``isVisible()`` is False for anything inside a parent that was never shown,
    which is every widget in an offscreen test. ``isHidden()`` reports the flag
    the code actually sets, which is what these tests are asserting about.
    """
    return not widget.isHidden()


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


@pytest.fixture
def row_factory(app):
    from bettersearch.gui import ResultRow

    def make(palette=None, on_stock=None, on_details=None, confidence=90):
        result = MergedResult(results=[
            SearchResult(title="Compressor, scroll, 180,000 BTUH, POE, R410A",
                         url="https://a.invalid/1", part_number="ZP235KCETED965",
                         source="uri", price="$ 6,944.95", manufacturer="Copeland"),
            SearchResult(title="Copeland ZP235KCE-TED-965", url="https://b.invalid/1",
                         snippet="460v3ph 235000Btu Scroll Comp",
                         part_number="ZP235KCE-TED-965", source="neuco",
                         manufacturer="Copeland"),
        ])
        rank("ZP235KCE-TED-965", [result])
        return ResultRow(result, palette or theme.LIGHT, lambda _u: None,
                         on_stock=on_stock, on_details=on_details)

    return make


# ------------------------------------------------------------------- wrapping

def test_stock_summary_wraps(row_factory):
    """The reported bug: a long availability sentence ran off the window."""
    row = row_factory()
    assert row.stock_summary.wordWrap() is True


def test_every_long_text_label_wraps(row_factory):
    row = row_factory()
    for label in (row.title, row.stock_summary, row.xref_status):
        assert label.wordWrap() is True, f"{label.objectName()} must wrap"


# ---------------------------------------------------------------- laziness

def test_details_start_collapsed_and_nothing_is_fetched(row_factory):
    calls = []
    row = row_factory(on_stock=calls.append, on_details=calls.append)
    assert shown(row.details) is False
    assert calls == [], "a rendered row must not trigger any request"


def test_expanding_triggers_both_lookups_once(row_factory):
    stock, details = [], []
    row = row_factory(on_stock=stock.append, on_details=details.append)

    row.toggle()
    assert len(stock) == 1 and len(details) == 1

    row.toggle()   # collapse
    row.toggle()   # expand again
    assert len(stock) == 1, "re-expanding must not refetch"
    assert len(details) == 1


def test_chevron_and_button_track_expansion(row_factory):
    from bettersearch.gui import CHEVRON_COLLAPSED, CHEVRON_EXPANDED

    row = row_factory()
    assert row.chevron.text() == CHEVRON_COLLAPSED
    row.toggle()
    assert row.chevron.text() == CHEVRON_EXPANDED
    assert "Hide" in row.expand_button.text()


def test_clicking_the_title_expands_rather_than_navigating(row_factory):
    opened = []
    from bettersearch.gui import ResultRow

    row = row_factory()
    row._on_open = opened.append
    row.title.clicked.emit()
    assert shown(row.details) is True
    assert opened == [], "the title must not open a browser tab"
    assert isinstance(row, ResultRow)


# ------------------------------------------------------------------- stock

def test_branch_list_renders_with_store_numbers(row_factory):
    row = row_factory()
    row.show_stock(StockInfo(
        summary="Not in stock at your branch but 8 can be available for pickup.",
        quantity=0, available_elsewhere=8,
        branches=[Branch("402", "CHARLOTTE/PINEVILLE, NC", 0, True),
                  Branch("118", "GREENSBORO, NC", 4),
                  Branch("204", "RALEIGH, NC", 2)],
    ))
    rendered = " ".join(
        child.text() for child in row.branch_container.findChildren(type(row.stock_summary))
    )
    assert "#402" in rendered and "#118" in rendered and "#204" in rendered
    assert "4 in stock" in rendered
    assert "your branch" in rendered


def test_missing_stock_information_says_so(row_factory):
    row = row_factory()
    row.show_stock(None)
    assert "not available" in row.stock_summary.text().lower()


def test_zero_stock_branch_is_labelled_none(row_factory):
    row = row_factory()
    row.show_stock(StockInfo(summary="x", branches=[Branch("402", "A, NC", 0, True)]))
    rendered = " ".join(
        c.text() for c in row.branch_container.findChildren(type(row.stock_summary))
    )
    assert "none" in rendered


# ------------------------------------------------------- cross references

def test_empty_cross_reference_status_does_not_reserve_space(row_factory):
    """An always-visible empty label left a blank band under the heading."""
    row = row_factory()
    assert shown(row.xref_status) is False

    row.show_cross_references([
        SearchResult(title="Copeland ZP235KCE-TED-951", url="https://b.invalid/2",
                     snippet="460v3ph R410A", part_number="ZP235KCE-TED-951",
                     source="neuco", price="2"),
    ])
    assert shown(row.xref_status) is False, "status hides once results arrive"
    assert shown(row.xref_heading) is True


def test_no_cross_references_explains_itself(row_factory):
    row = row_factory()
    row.show_cross_references([])
    assert "No cross references" in row.xref_status.text()


def test_branch_row_shows_exactly_one_status(row_factory):
    """The reported mess: "Available to Order your branch Available to Order".

    The status text and the quantity label were the same string, rendered on
    both sides of the "your branch" tag.
    """
    row = row_factory()
    row.show_stock(StockInfo(
        summary="Not in stock here.",
        branches=[Branch("402", "PINEVILLE, NC", 0, True, note="Available to Order")],
    ))
    texts = [c.text() for c in row.branch_container.findChildren(type(row.stock_summary))]
    assert texts.count("Available to Order") == 1
    assert "your branch" in texts


def test_branch_row_shows_a_count_when_there_is_stock(row_factory):
    row = row_factory()
    row.show_stock(StockInfo(summary="x", branches=[
        Branch("118", "GREENSBORO, NC", 4, note="Available to Order")]))
    texts = [c.text() for c in row.branch_container.findChildren(type(row.stock_summary))]
    assert "4 in stock" in texts
    assert "Available to Order" not in texts, "a count beats the generic status"


# ------------------------------------------------------------ copy to clipboard

def test_clicking_a_part_number_copies_it(app, row_factory):
    from PySide6.QtCore import QPoint, Qt as QtNS
    from PySide6.QtGui import QMouseEvent

    from bettersearch.gui import CopyableLabel

    row = row_factory()
    label = row.findChildren(CopyableLabel)[0]
    seen = []
    label.copied.connect(seen.append)

    QApplication.clipboard().setText("")
    event = QMouseEvent(QMouseEvent.Type.MouseButtonRelease, QPoint(2, 2),
                        QtNS.MouseButton.LeftButton, QtNS.MouseButton.LeftButton,
                        QtNS.KeyboardModifier.NoModifier)
    label.mouseReleaseEvent(event)

    assert seen == [label.text()]
    assert QApplication.clipboard().text() == label.text()


def test_copyable_labels_advertise_themselves(row_factory):
    from bettersearch.gui import CopyableLabel

    for label in row_factory().findChildren(CopyableLabel):
        assert "copy" in label.toolTip().lower()


def test_toast_shows_and_hides(app):
    from bettersearch.gui import Toast

    host = QApplication.activeWindow()
    toast = Toast(host) if host else Toast(QApplication.instance().allWidgets()[0])
    assert toast.isHidden()
    toast.show_message("Copied  ABC123", milliseconds=10)
    assert toast.text() == "Copied  ABC123"
    assert not toast.isHidden()


# ---------------------------------------------------------------- comparison

def test_rows_start_unselected(row_factory):
    assert row_factory().select_box.isChecked() is False


def test_compare_panel_needs_two_results(app):
    from bettersearch.gui import ComparePanel

    panel = ComparePanel()
    panel.show_results([], theme.LIGHT)
    assert "two or more" in panel.hint.text()
    assert panel.grid.count() == 0


def test_compare_panel_lays_out_a_column_per_result(app, row_factory):
    from bettersearch.gui import ComparePanel

    results = [row_factory().result, row_factory().result]
    panel = ComparePanel()
    panel.show_results(results, theme.LIGHT)
    assert "Comparing 2" in panel.hint.text()
    assert panel.grid.columnCount() == 3, "label column plus one per result"


def test_compare_highlights_only_differing_rows(app, row_factory):
    """The whole point is finding the difference, so it must be marked."""
    from bettersearch.gui import ComparePanel

    first = row_factory().result
    second = row_factory().result
    second.results[0].price = "$ 1.00"

    panel = ComparePanel()
    panel.show_results([first, second], theme.LIGHT)

    styled = [w for w in panel.host.findChildren(type(panel.hint)) if w.styleSheet()]
    values = {w.text() for w in styled}
    assert "$ 6,944.95" in values and "$ 1.00" in values, "price differs, so it is marked"
    unmarked = {w.text() for w in panel.host.findChildren(type(panel.hint))
                if not w.styleSheet()}
    assert "URI, NEUCO" in unmarked or "Copeland" in unmarked, "identical rows stay plain"


# ------------------------------------------------------------------- options

def test_options_has_the_three_tabs(app, config):
    from bettersearch.gui import OptionsPanel

    panel = OptionsPanel(config, __import__("bettersearch").CredentialStore(), "auto")
    labels = [panel.tabs.tabText(i) for i in range(panel.tabs.count())]
    assert labels == ["Accounts", "Appearance", "Logs"]


def test_options_theme_box_offers_every_theme(app, config):
    from bettersearch.gui import OptionsPanel

    panel = OptionsPanel(config, __import__("bettersearch").CredentialStore(), "dark")
    keys = [panel.theme_box.itemData(i) for i in range(panel.theme_box.count())]
    assert set(keys) == set(theme.THEME_LABELS)
    assert panel.theme_box.currentData() == "dark"


# ------------------------------------------------------------------- theme

def test_score_breakdown_moves_to_the_badge_tooltip(row_factory):
    """It is still reachable, just not occupying the panel."""
    row = row_factory()
    assert "final" in row.badge.toolTip()


@pytest.mark.parametrize("name", ["light", "dark", "high_contrast"])
def test_badge_restyles_for_every_theme(row_factory, name):
    palette = theme.THEMES[name]
    row = row_factory(palette=palette)
    style = row.badge.styleSheet()
    assert palette.success in style or palette.warning in style or palette.neutral in style


def test_high_contrast_rows_carry_no_shadow(row_factory):
    row = row_factory(palette=theme.HIGH_CONTRAST)
    assert row.graphicsEffect() is None


def test_other_themes_do_carry_a_shadow(row_factory):
    assert row_factory(palette=theme.LIGHT).graphicsEffect() is not None
    assert row_factory(palette=theme.DARK).graphicsEffect() is not None
