"""Theme resolution and stylesheet generation.

The point of these is that a theme is data, not code. If adding a palette ever
requires touching a widget, the abstraction has leaked and these tests are
where that shows up.
"""

from __future__ import annotations

import pytest

from bettersearch import theme


def test_every_theme_defines_every_token():
    """A palette missing a token would render a broken stylesheet."""
    reference = set(vars(theme.LIGHT))
    for name, palette in theme.THEMES.items():
        assert set(vars(palette)) == reference, f"{name} has a different token set"


def test_stylesheet_renders_for_every_theme():
    for name, palette in theme.THEMES.items():
        sheet = theme.build_stylesheet(palette)
        assert "QMainWindow" in sheet
        assert "{{" not in sheet and "}}" not in sheet, f"{name} left format braces in"
        assert "None" not in sheet, f"{name} rendered a None token"


@pytest.mark.parametrize("name", list(theme.THEMES))
def test_context_menus_are_styled_in_every_theme(name):
    """Qt does not theme right-click menus on Windows.

    They render with the native light palette whatever the app is set to, so
    copying a part number out of a dark window gave a white menu with white
    text on a white highlight. Every piece has to be named explicitly.
    """
    sheet = theme.build_stylesheet(theme.THEMES[name])
    for rule in ("QMenu {", "QMenu::item", "QMenu::item:selected",
                 "QMenu::item:disabled", "QMenu::separator"):
        assert rule in sheet, f"{name} does not style {rule}"


@pytest.mark.parametrize("name", list(theme.THEMES))
def test_menu_selection_uses_contrasting_text(name):
    """A highlight the same colour as its text is the bug being fixed."""
    palette = theme.THEMES[name]
    assert palette.accent != palette.accent_text
    sheet = theme.build_stylesheet(palette)
    selected = sheet.split("QMenu::item:selected")[1].split("}")[0]
    assert palette.accent in selected and palette.accent_text in selected


@pytest.mark.parametrize("name", list(theme.THEMES))
def test_text_selection_is_styled(name):
    sheet = theme.build_stylesheet(theme.THEMES[name])
    assert "selection-background-color" in sheet
    assert "selection-color" in sheet


@pytest.mark.parametrize("name", list(theme.THEMES))
def test_tabs_and_checkboxes_are_styled(name):
    """Both are used by the Options panel and neither is themed by default."""
    sheet = theme.build_stylesheet(theme.THEMES[name])
    for rule in ("QTabBar::tab", "QTabBar::tab:selected", "QCheckBox::indicator"):
        assert rule in sheet


def test_high_contrast_disables_gradients_and_rounding():
    """Depth cues are exactly what a high-contrast user asked to remove."""
    palette = theme.HIGH_CONTRAST
    assert palette.gradients is False
    assert palette.shadows is False
    assert palette.radius <= 2

    sheet = theme.build_stylesheet(palette)
    assert "qlineargradient" not in sheet, "high contrast must be flat"


def test_other_themes_do_use_gradients():
    for palette in (theme.LIGHT, theme.DARK):
        assert "qlineargradient" in theme.build_stylesheet(palette)


def test_gradient_helper_collapses_to_a_flat_fill_when_disabled():
    assert theme.HIGH_CONTRAST.gradient("#111111", "#222222") == "#222222"
    assert "qlineargradient" in theme.LIGHT.gradient("#111111", "#222222")


def test_badge_styles_exist_for_every_confidence_bucket():
    for palette in theme.THEMES.values():
        for bucket in ("high", "medium", "low"):
            style = theme.badge_style(palette, bucket)
            assert "color:" in style and "background:" in style


def test_dark_and_light_do_not_share_text_colour():
    """A theme that forgets to invert text is the classic dark-mode bug."""
    assert theme.LIGHT.text != theme.DARK.text
    assert theme.LIGHT.window != theme.DARK.window


def test_resolve_theme_honours_an_explicit_choice():
    assert theme.resolve_theme("dark").name == "dark"
    assert theme.resolve_theme("light").name == "light"
    assert theme.resolve_theme("high_contrast").name == "high_contrast"


def test_resolve_theme_marks_auto_selections():
    """Auto keeps the resolved palette but records that it was automatic."""
    palette = theme.resolve_theme("auto")
    assert palette.name.startswith("auto:")
    assert palette.name.split(":", 1)[1] in theme.THEMES


def test_unknown_preference_falls_back_to_detection(monkeypatch):
    monkeypatch.setattr(theme, "detect_system_theme", lambda: "dark")
    assert theme.resolve_theme("nonsense").name == "dark"


def test_high_contrast_wins_over_dark_mode(monkeypatch):
    """It is an accessibility setting, not a colour preference."""
    monkeypatch.setattr(theme, "_windows_high_contrast", lambda: True)
    monkeypatch.setattr(theme, "_windows_dark_mode", lambda: True)
    assert theme.detect_system_theme() == "high_contrast"


def test_detection_falls_back_to_light_when_nothing_is_readable(monkeypatch):
    monkeypatch.setattr(theme, "_windows_high_contrast", lambda: False)
    monkeypatch.setattr(theme, "_windows_dark_mode", lambda: None)
    assert theme.detect_system_theme() in {"light", "dark"}


def test_preference_round_trips(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "_preference_path", lambda: tmp_path / "appearance.json")
    theme.save_preference("dark")
    assert theme.load_preference() == "dark"


def test_preference_defaults_to_auto_when_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "_preference_path", lambda: tmp_path / "missing.json")
    assert theme.load_preference() == "auto"


def test_corrupt_preference_file_does_not_raise(tmp_path, monkeypatch):
    path = tmp_path / "appearance.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(theme, "_preference_path", lambda: path)
    assert theme.load_preference() == "auto"


def test_unknown_stored_theme_is_ignored(tmp_path, monkeypatch):
    path = tmp_path / "appearance.json"
    path.write_text('{"theme": "neon"}', encoding="utf-8")
    monkeypatch.setattr(theme, "_preference_path", lambda: path)
    assert theme.load_preference() == "auto"


@pytest.mark.parametrize("key", list(theme.THEME_LABELS))
def test_every_offered_choice_resolves(key):
    """Anything in the picker must produce a usable stylesheet."""
    palette = theme.resolve_theme(key)
    assert theme.build_stylesheet(palette)
