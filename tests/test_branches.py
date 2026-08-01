"""Branch availability and branch switching.

The availability grid is parsed positionally — a column per branch, identity in
one row and quantity in another — because that is the only relationship the
page encodes. These tests pin that alignment, since a positional parser that
drifts by one column reports the wrong branch's stock, which is worse than
reporting none.
"""

from __future__ import annotations

import pytest

from conftest import fixture_text
from bettersearch import branches as branch_state
from bettersearch.providers.uri_provider import Branch


@pytest.fixture
def grid(uri_provider):
    return uri_provider.parse_branch_grid(fixture_text("uri_branch_availability.html"))


# ----------------------------------------------------------------- the grid

def test_branch_grid_finds_every_column(grid):
    codes = [b.code for b in grid]
    assert codes == ["402", "900"]


def test_branch_grid_marks_the_current_branch(grid):
    home = [b for b in grid if b.is_home]
    assert len(home) == 1
    assert home[0].code == "402"
    assert "PINEVILLE" in home[0].name.upper()


def test_branch_grid_reads_quantities_and_notes(grid):
    for branch in grid:
        assert branch.quantity == 0
        assert branch.note == "Available to Order"
        assert branch.quantity_label == "Available to Order"


def test_branch_grid_carries_contact_details(grid):
    home = grid[0]
    assert "Nations Ford" in home.address
    assert home.phone == "704-504-1556"


def test_branch_grid_ignores_a_page_without_the_container(uri_provider):
    assert uri_provider.parse_branch_grid("<html><body><p>nope</p></body></html>") == []


def test_mismatched_columns_yield_no_quantities_rather_than_wrong_ones(uri_provider):
    """A layout change must not silently shift stock onto the wrong branch."""
    body = """
    <div class="view-container-branch-availability"><div class="product-list">
      <div class="row">
        <div class="col-xs-2"><div class="branch-data"><p>#402 PINEVILLE, NC</p></div></div>
        <div class="col-xs-2"><div class="branch-data"><p>#118 GREENSBORO, NC</p></div></div>
      </div>
      <div class="row">
        <div class="col-xs-2"><div class="new-available-value" availablevalue="7">7</div></div>
      </div>
    </div></div>
    """
    branches = uri_provider.parse_branch_grid(body)
    assert [b.code for b in branches] == ["402", "118"]
    assert all(b.quantity is None for b in branches), "columns did not line up"


def test_aligned_columns_do_read_quantities(uri_provider):
    body = """
    <div class="view-container-branch-availability"><div class="product-list">
      <div class="row">
        <div class="col-xs-2"><div class="branch-data"><p>#402 PINEVILLE, NC</p></div></div>
        <div class="col-xs-2"><div class="branch-data"><p>#118 GREENSBORO, NC</p></div></div>
      </div>
      <div class="row">
        <div class="col-xs-2"><div class="new-available-value" availablevalue="0">0</div></div>
        <div class="col-xs-2"><div class="new-available-value" availablevalue="7">7</div></div>
      </div>
    </div></div>
    """
    by_code = {b.code: b for b in uri_provider.parse_branch_grid(body)}
    assert by_code["402"].quantity == 0
    assert by_code["118"].quantity == 7
    assert by_code["118"].has_stock and not by_code["402"].has_stock


def test_the_default_search_area_comes_from_the_site(uri_provider):
    """Not from device geolocation, which on a corporate network reports the
    company's registered address rather than the counter."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(fixture_text("uri_branch_availability.html"), "lxml")
    assert uri_provider._prefilled_postal(soup) == "28134"


# --------------------------------------------------------- display ordering

def test_branches_with_stock_sort_above_those_without():
    branches = [
        Branch("402", "PINEVILLE, NC", 0, True),
        Branch("900", "ROCK HILL, SC", 0),
        Branch("118", "GREENSBORO, NC", 4),
    ]
    branches.sort(key=lambda b: (not b.has_stock, not b.is_home, b.code))
    assert [b.code for b in branches] == ["118", "402", "900"]


def test_quantity_labels_read_naturally():
    assert Branch("1", "x", 4).quantity_label == "4 in stock"
    assert Branch("1", "x", 0).quantity_label == "none"
    assert Branch("1", "x", 0, note="Available to Order").quantity_label == "Available to Order"
    assert Branch("1", "x", None).quantity_label == "in stock"


# ------------------------------------------------------- remembered state

@pytest.fixture
def state_file(tmp_path, monkeypatch):
    path = tmp_path / "branches.json"
    monkeypatch.setattr(branch_state, "_path", lambda: path)
    return path


def test_branch_state_starts_empty(state_file):
    state = branch_state.load_branches()
    assert state.current is None and state.recent == []
    assert state.confirm_switch is True


def test_remembering_a_branch_round_trips(state_file):
    branch_state.remember_current(Branch("402", "PINEVILLE, NC"))
    state = branch_state.load_branches()
    assert state.current.code == "402"
    assert state.current.name == "PINEVILLE, NC"


def test_recent_list_excludes_the_active_branch(state_file):
    branch_state.remember_current(Branch("402", "PINEVILLE, NC"))
    recent = branch_state.remember_current(Branch("504", "MATTHEWS, NC"))
    assert [b.code for b in recent] == ["402"], "no point offering where you already are"


def test_recent_list_is_most_recent_first_and_deduplicated(state_file):
    for code in ("402", "504", "118", "402"):
        branch_state.remember_current(Branch(code, "X, NC"))
    recent = branch_state.load_branches().recent
    codes = [b.code for b in recent]
    assert codes[0] == "402"
    assert len(codes) == len(set(codes))


def test_recent_list_is_capped(state_file):
    for code in range(20):
        branch_state.remember_current(Branch(str(100 + code), "X, NC"))
    assert len(branch_state.load_branches().recent) <= branch_state.MAX_RECENT


def test_confirmation_preference_persists(state_file):
    assert branch_state.should_confirm() is True
    branch_state.set_confirm(False)
    assert branch_state.should_confirm() is False


def test_corrupt_state_file_does_not_raise(state_file):
    state_file.write_text("{broken", encoding="utf-8")
    state = branch_state.load_branches()
    assert state.current is None
    assert branch_state.should_confirm() is True


# ------------------------------------------------------------- input mode

@pytest.mark.parametrize("query,by_number", [
    ("402", True), ("#402", True), ("058", True), ("58", True), ("900", True),
    ("Charlotte, NC", False), ("Philadelphia, PA", False), ("Rock Hill, SC", False),
    # Five digits is a ZIP, not a branch: branch codes run to four.
    ("28134", False), ("19104", False),
])
def test_switcher_infers_search_mode_from_the_input(query, by_number):
    """One field, not a toggle: what you typed decides how it is searched."""
    pytest.importorskip("PySide6.QtWidgets")
    from bettersearch.gui import BranchPopover

    assert BranchPopover.looks_like_a_number(query) is by_number
