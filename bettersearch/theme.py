"""Colour themes and stylesheet generation.

Four modes: light, dark, high contrast, and **auto**, which follows Windows.
Auto is the default, because a tool that ignores the system theme is the thing
that looks dated — not the absence of gradients.

The design here is a small set of semantic colour *tokens* (surface, text,
accent, danger…) with one palette per theme, and a single function that renders
those tokens into a Qt stylesheet. Widgets never name a colour; they name a
role. That is what makes a third theme a dict rather than a rewrite, and it is
what keeps high contrast honest — a widget that hardcoded ``#0054a4`` would
quietly ignore an accessibility setting the user explicitly turned on.

High contrast deliberately drops every gradient and shadow. Those effects exist
to add depth, and depth is precisely what a user who turned on high contrast is
asking the interface to stop doing.
"""

from __future__ import annotations

import json
import logging
import os

from dataclasses import dataclass, replace
from pathlib import Path

from .config import app_data_dir

log = logging.getLogger(__name__)

__all__ = [
    "Palette",
    "THEMES",
    "THEME_LABELS",
    "detect_system_theme",
    "resolve_theme",
    "build_stylesheet",
    "badge_style",
    "load_preference",
    "save_preference",
]

PREFERENCE_FILE = "appearance.json"
THEME_LABELS = {
    "auto": "Match Windows",
    "light": "Light",
    "dark": "Dark",
    "high_contrast": "High contrast",
}


@dataclass(frozen=True)
class Palette:
    """Semantic colour tokens. Widgets reference roles, never literals."""

    name: str
    window: str
    surface: str
    surface_alt: str
    surface_hover: str
    border: str
    border_strong: str
    text: str
    text_muted: str
    text_inverse: str
    accent: str
    accent_hover: str
    accent_text: str
    accent_soft: str
    success: str
    success_soft: str
    warning: str
    warning_soft: str
    danger: str
    neutral: str
    neutral_soft: str
    field_bg: str
    scrollbar: str
    # Effects are palette-level so high contrast can switch them all off at
    # once rather than each widget deciding for itself.
    gradients: bool = True
    shadows: bool = True
    radius: int = 8

    def gradient(self, top: str, bottom: str) -> str:
        """A vertical gradient, or a flat fill when effects are disabled."""
        if not self.gradients:
            return bottom
        return (
            "qlineargradient(x1:0, y1:0, x2:0, y2:1, "
            f"stop:0 {top}, stop:1 {bottom})"
        )


LIGHT = Palette(
    name="light",
    window="#f4f6f9",
    surface="#ffffff",
    surface_alt="#f7f9fc",
    surface_hover="#f0f4fa",
    border="#e2e7ee",
    border_strong="#c3ccd8",
    text="#131820",
    text_muted="#5d6773",
    text_inverse="#ffffff",
    accent="#0a63c9",
    accent_hover="#0850a5",
    accent_text="#ffffff",
    accent_soft="#e8f0fc",
    success="#1a7f47",
    success_soft="#e6f5ec",
    warning="#8a5a00",
    warning_soft="#fdf2da",
    danger="#b3261e",
    neutral="#5d6773",
    neutral_soft="#eef1f5",
    field_bg="#ffffff",
    scrollbar="#c9d2dd",
)

DARK = Palette(
    name="dark",
    window="#12161c",
    surface="#1a2029",
    surface_alt="#141a22",
    surface_hover="#222b36",
    border="#2b333f",
    border_strong="#3d4753",
    text="#e8edf4",
    text_muted="#96a1b0",
    text_inverse="#0b0e12",
    accent="#4b9bff",
    accent_hover="#6aaeff",
    accent_text="#08111d",
    accent_soft="#17293f",
    success="#4ad38a",
    success_soft="#12301f",
    warning="#f0c060",
    warning_soft="#332811",
    danger="#ff6b61",
    neutral="#96a1b0",
    neutral_soft="#222b36",
    field_bg="#0f141a",
    scrollbar="#3d4753",
)

# Windows high contrast: maximum separation, no decoration. The point is
# legibility, so every gradient and shadow is switched off and borders get
# heavier rather than lighter.
HIGH_CONTRAST = Palette(
    name="high_contrast",
    window="#000000",
    surface="#000000",
    surface_alt="#0a0a0a",
    surface_hover="#1a1a1a",
    border="#ffffff",
    border_strong="#ffffff",
    text="#ffffff",
    text_muted="#e0e0e0",
    text_inverse="#000000",
    accent="#ffff00",
    accent_hover="#ffff88",
    accent_text="#000000",
    accent_soft="#1a1a00",
    success="#00ff7f",
    success_soft="#001a0d",
    warning="#ffd700",
    warning_soft="#1a1600",
    danger="#ff6b6b",
    neutral="#ffffff",
    neutral_soft="#1a1a1a",
    field_bg="#000000",
    scrollbar="#ffffff",
    gradients=False,
    shadows=False,
    radius=2,
)

THEMES: dict[str, Palette] = {
    "light": LIGHT,
    "dark": DARK,
    "high_contrast": HIGH_CONTRAST,
}


# --------------------------------------------------------------- detection

def _windows_high_contrast() -> bool:
    """True when Windows high contrast is switched on.

    Qt does not surface this, so it comes from the registry. The flags value is
    a bitfield; bit 0 is HCF_HIGHCONTRASTON.
    """
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Control Panel\Accessibility\HighContrast"
        ) as key:
            flags, _ = winreg.QueryValueEx(key, "Flags")
        return bool(int(flags) & 0x1)
    except Exception:  # pragma: no cover - registry shape varies
        return False


def _windows_dark_mode() -> bool | None:
    """Windows app theme preference, or None when it cannot be read."""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return int(value) == 0
    except Exception:  # pragma: no cover - registry shape varies
        return None


def detect_system_theme() -> str:
    """Return the theme name matching the current system appearance.

    High contrast wins over dark and light — it is an accessibility setting the
    user turned on deliberately, and it should not be second-guessed because
    the palette behind it happens to be dark.

    Qt's ``colorScheme()`` is asked first because it works on every platform and
    updates live; the registry is the fallback for Qt versions that predate it.
    """
    if _windows_high_contrast():
        return "high_contrast"

    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication

        hints = QGuiApplication.styleHints()
        scheme = getattr(hints, "colorScheme", None)
        if scheme is not None:
            value = scheme()
            if value == Qt.ColorScheme.Dark:
                return "dark"
            if value == Qt.ColorScheme.Light:
                return "light"
    except Exception:  # pragma: no cover - Qt < 6.5 or no application yet
        pass

    dark = _windows_dark_mode()
    if dark is None:
        return "light"
    return "dark" if dark else "light"


def resolve_theme(preference: str) -> Palette:
    """Turn a stored preference — possibly ``"auto"`` — into a palette."""
    name = preference if preference in THEMES else detect_system_theme()
    palette = THEMES.get(name, LIGHT)
    if preference == "auto":
        # Keep the resolved name for display while remembering it was automatic.
        return replace(palette, name=f"auto:{palette.name}")
    return palette


# --------------------------------------------------------------- preference

def _preference_path() -> Path:
    return app_data_dir() / PREFERENCE_FILE


def load_preference(default: str = "auto") -> str:
    try:
        data = json.loads(_preference_path().read_text("utf-8"))
        value = data.get("theme", default)
        return value if value in THEME_LABELS else default
    except (OSError, ValueError):
        return default


def save_preference(theme: str) -> None:
    try:
        _preference_path().write_text(json.dumps({"theme": theme}, indent=2), "utf-8")
    except OSError as exc:  # pragma: no cover - disk/permissions
        log.warning("Could not save appearance preference: %s", exc)


# --------------------------------------------------------------- stylesheet

def badge_style(palette: Palette, bucket: str) -> str:
    """Confidence badge colours, matched to the display bucket."""
    tones = {
        "high": (palette.success, palette.success_soft),
        "medium": (palette.warning, palette.warning_soft),
        "low": (palette.neutral, palette.neutral_soft),
    }
    fg, bg = tones[bucket]
    fill = palette.gradient(_lighten(bg, palette), bg)
    return (
        f"color:{fg}; background:{fill}; border:1px solid {fg};"
        f"border-radius:{palette.radius}px;"
    )


def _lighten(colour: str, palette: Palette) -> str:
    """Nudge a hex colour toward the surface, for the top of a gradient."""
    if not colour.startswith("#") or len(colour) != 7:
        return colour
    try:
        r, g, b = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
    except ValueError:  # pragma: no cover
        return colour
    factor = 0.25 if palette.name.endswith("dark") else 0.4
    if palette.name.endswith("dark"):
        r, g, b = (int(c + (255 - c) * factor * 0.25) for c in (r, g, b))
    else:
        r, g, b = (int(c + (255 - c) * factor) for c in (r, g, b))
    return f"#{r:02x}{g:02x}{b:02x}"


def build_stylesheet(p: Palette) -> str:
    """Render a palette into the application stylesheet."""
    radius = p.radius
    accent_fill = p.gradient(_lighten(p.accent, p), p.accent)
    accent_hover_fill = p.gradient(_lighten(p.accent_hover, p), p.accent_hover)
    surface_fill = p.gradient(p.surface, p.surface_alt) if p.gradients else p.surface
    header_fill = p.gradient(p.surface, p.window) if p.gradients else p.window

    return f"""
QWidget {{
    color: {p.text};
    font-family: "Segoe UI", "Inter", system-ui, sans-serif;
    font-size: 13px;
}}
QMainWindow, QDialog {{ background: {p.window}; }}
QWidget#header {{ background: {header_fill}; border-bottom: 1px solid {p.border}; }}

/* ---------------------------------------------------------- search field */
QLineEdit#searchBox {{
    padding: 10px 14px;
    font-size: 15px;
    color: {p.text};
    background: {p.field_bg};
    border: 1px solid {p.border_strong};
    border-radius: {radius}px;
    selection-background-color: {p.accent};
    selection-color: {p.accent_text};
}}
QLineEdit#searchBox:focus {{ border: 2px solid {p.accent}; padding: 9px 13px; }}
QLineEdit {{
    padding: 7px 10px; color: {p.text}; background: {p.field_bg};
    border: 1px solid {p.border_strong}; border-radius: {max(2, radius - 3)}px;
    selection-background-color: {p.accent}; selection-color: {p.accent_text};
}}
QLineEdit:focus {{ border: 1px solid {p.accent}; }}

/* --------------------------------------------------------------- buttons */
QPushButton {{
    padding: 9px 18px;
    color: {p.text};
    background: {p.gradient(p.surface, p.surface_alt)};
    border: 1px solid {p.border_strong};
    border-radius: {radius}px;
    font-weight: 500;
}}
QPushButton:hover {{ background: {p.surface_hover}; border-color: {p.accent}; }}
QPushButton:pressed {{ background: {p.surface_alt}; }}
QPushButton:disabled {{ color: {p.text_muted}; background: {p.neutral_soft};
                        border-color: {p.border}; }}
QPushButton#primary {{
    color: {p.accent_text}; background: {accent_fill};
    border: 1px solid {p.accent}; font-weight: 600;
}}
QPushButton#primary:hover {{ background: {accent_hover_fill}; }}
QPushButton#primary:disabled {{ color: {p.text_muted}; background: {p.neutral_soft};
                                border-color: {p.border}; }}

/* Actions inside a result row: readable as buttons, quiet enough not to
   compete with the product title. */
QPushButton#rowAction {{
    padding: 6px 12px; font-size: 12px; font-weight: 600;
    color: {p.accent}; background: {p.accent_soft};
    border: 1px solid {p.accent_soft}; border-radius: {max(2, radius - 2)}px;
}}
QPushButton#rowAction:hover {{ border-color: {p.accent}; background: {p.surface_hover}; }}
QPushButton#linkButton {{
    padding: 4px 8px; font-size: 12px; color: {p.text_muted};
    background: transparent; border: 1px solid transparent;
}}
QPushButton#linkButton:hover {{ color: {p.accent}; border-color: {p.border}; }}

QComboBox {{
    padding: 7px 12px; color: {p.text};
    background: {p.gradient(p.surface, p.surface_alt)};
    border: 1px solid {p.border_strong}; border-radius: {radius}px;
}}
QComboBox:hover {{ border-color: {p.accent}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{
    background: {p.surface}; color: {p.text};
    border: 1px solid {p.border_strong};
    selection-background-color: {p.accent}; selection-color: {p.accent_text};
    outline: none;
}}

/* ---------------------------------------------------------------- labels */
QLabel#status {{ color: {p.text_muted}; }}
QLabel#warning {{
    color: {p.warning}; background: {p.warning_soft};
    border: 1px solid {p.warning}; border-radius: {max(2, radius - 2)}px;
    padding: 8px 12px;
}}
QLabel#badge {{
    font-weight: 700; font-size: 15px;
    padding: 8px 0px; min-width: 48px; max-width: 48px;
}}
QLabel#sourceTag {{
    background: {p.accent_soft}; color: {p.accent};
    font-size: 10px; font-weight: 700; letter-spacing: 0.5px;
    padding: 3px 8px; border-radius: {max(2, radius - 4)}px;
}}
QLabel#title {{ font-size: 14px; font-weight: 600; color: {p.text}; }}
QLabel#snippet {{ color: {p.text_muted}; }}
QLabel#part {{ color: {p.text}; font-weight: 600; }}
QLabel#price {{ color: {p.success}; font-weight: 700; }}
QLabel#chevron {{ color: {p.text_muted}; font-size: 12px; }}
QLabel#detailHeader {{
    color: {p.text_muted}; font-size: 10px; font-weight: 700;
    letter-spacing: 0.6px;
}}
QLabel#sectionHeading {{ color: {p.text}; font-size: 13px; font-weight: 700; }}
QLabel#stockLine {{ color: {p.text}; }}
QLabel#branchLine {{ color: {p.text_muted}; }}
QLabel#panelHeading {{ font-size: 21px; font-weight: 700; color: {p.text}; }}
QLabel#panelIntro {{ color: {p.text_muted}; }}
QLabel#panelStatus {{ color: {p.warning}; }}
QLabel#emptyState {{ color: {p.text_muted}; font-size: 14px; }}

/* ----------------------------------------------------------------- cards */
QScrollArea {{ border: none; background: transparent; }}
QWidget#resultsHost {{ background: transparent; }}
QFrame#row {{
    background: {surface_fill};
    border: 1px solid {p.border};
    border-radius: {radius}px;
}}
QFrame#row:hover {{ border: 1px solid {p.accent}; }}
QWidget#details {{
    background: {p.surface_alt};
    border-top: 1px solid {p.border};
    border-bottom-left-radius: {radius}px;
    border-bottom-right-radius: {radius}px;
}}
QFrame#stockCard {{
    background: {p.surface}; border: 1px solid {p.border};
    border-radius: {max(2, radius - 2)}px;
}}

QGroupBox {{
    border: 1px solid {p.border}; border-radius: {radius}px;
    background: {surface_fill};
    margin-top: 12px; padding: 18px 14px 14px 14px;
    font-weight: 600;
}}
QGroupBox::title {{
    subcontrol-origin: margin; left: 12px; padding: 0 6px;
    color: {p.accent};
}}

/* ------------------------------------------------------------ scrollbars */
QScrollBar:vertical {{
    background: transparent; width: 12px; margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {p.scrollbar}; border-radius: 6px; min-height: 32px;
}}
QScrollBar::handle:vertical:hover {{ background: {p.accent}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}

QPushButton#branchChip {{
    padding: 9px 14px; font-weight: 600;
    color: {p.accent}; background: {p.accent_soft};
    border: 1px solid {p.accent}; border-radius: {radius}px;
}}
QPushButton#branchChip:hover {{ background: {p.surface_hover}; }}
QFrame#popover {{
    background: {p.surface}; border: 1px solid {p.border_strong};
    border-radius: {radius}px;
}}
/* Context menus.
   Qt does NOT inherit the application palette into right-click menus on
   Windows — they render with the native light palette regardless of the app's
   own theme. Copying a part number out of a dark window produced a white menu
   with white text on a white highlight: three separate defaults, all wrong,
   all invisible. Every piece has to be named explicitly, including the
   disabled and separator states. */
QMenu {{
    background: {p.surface};
    color: {p.text};
    border: 1px solid {p.border_strong};
    border-radius: {max(2, radius - 4)}px;
    padding: 4px;
}}
QMenu::item {{
    background: transparent;
    color: {p.text};
    padding: 6px 26px 6px 20px;
    border-radius: {max(2, radius - 5)}px;
}}
QMenu::item:selected {{
    background: {p.accent};
    color: {p.accent_text};
}}
QMenu::item:disabled {{ color: {p.text_muted}; background: transparent; }}
QMenu::separator {{ height: 1px; background: {p.border}; margin: 4px 8px; }}
QMenu::icon {{ padding-left: 6px; }}

/* Text selection has the same problem: without this, selected text in a
   read-only label can come out unreadable in dark mode. */
QLabel, QLineEdit, QTextEdit {{
    selection-background-color: {p.accent};
    selection-color: {p.accent_text};
}}

QCheckBox {{ color: {p.text}; spacing: 8px; }}
QCheckBox::indicator {{
    width: 15px; height: 15px;
    border: 1px solid {p.border_strong}; border-radius: 3px;
    background: {p.field_bg};
}}
QCheckBox::indicator:checked {{ background: {p.accent}; border-color: {p.accent}; }}
QCheckBox::indicator:hover {{ border-color: {p.accent}; }}

/* Tabs, used by the Options panel. */
QTabWidget::pane {{
    border: 1px solid {p.border}; border-radius: {radius}px;
    background: {p.surface}; top: -1px;
}}
QTabBar::tab {{
    background: transparent; color: {p.text_muted};
    padding: 9px 18px; margin-right: 2px;
    border: 1px solid transparent;
    border-top-left-radius: {radius}px; border-top-right-radius: {radius}px;
}}
QTabBar::tab:hover {{ color: {p.text}; background: {p.surface_hover}; }}
QTabBar::tab:selected {{
    color: {p.accent}; background: {p.surface};
    border: 1px solid {p.border}; border-bottom-color: {p.surface};
    font-weight: 600;
}}

/* Transient confirmation toast. */
QLabel#toast {{
    background: {p.text};
    color: {p.window};
    border-radius: {radius}px;
    padding: 10px 18px;
    font-weight: 600;
}}

QLabel#branchStatus {{ color: {p.text_muted}; }}
QLabel#branchStock {{ color: {p.success}; font-weight: 700; }}
QLabel#homeTag {{
    background: {p.accent_soft}; color: {p.accent};
    font-size: 10px; font-weight: 700;
    padding: 2px 7px; border-radius: {max(2, radius - 4)}px;
}}

QToolTip {{
    background: {p.surface}; color: {p.text};
    border: 1px solid {p.border_strong}; padding: 6px;
}}
"""
