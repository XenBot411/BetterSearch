"""PySide6 user interface.

Three things drive the design, all consequences of where this runs — a parts
counter, with a customer waiting:

* **The window never freezes.** Searches run on a ``QThreadPool`` worker and
  return through Qt signals, which are delivered on the GUI thread by queued
  connection. No background thread ever touches a widget.
* **Stale results can never overwrite fresh ones.** Every search carries a
  generation number, and a response whose generation is no longer current is
  discarded. Otherwise a slow first search lands on top of a fast second one,
  which is the bug that makes a threaded UI feel haunted.
* **Startup is instant.** No network, no login and no database work happen
  until the first search; provider sessions are built lazily.

Qt binding is PySide6 (LGPL) rather than PyQt (GPL), so this project can carry
its own license. The API difference between the two is cosmetic.
"""

from __future__ import annotations

import logging
import time
import webbrowser

from PySide6.QtCore import (
    QObject, QPropertyAnimation, QRunnable, Qt, QThreadPool, QTimer, QUrl,
    Signal, Slot,
)
from PySide6.QtGui import (
    QColor, QDesktopServices, QFont, QIcon, QPainter, QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import branches as branches_module
from .aggregator import Aggregator, SearchOutcome
from .config import Config
from .credentials import CredentialStore, Credentials, KeyringUnavailable
from .logging_setup import log_path
from .models import MergedResult
from .providers import RequestBudget
from .theme import (
    THEME_LABELS, badge_style, build_stylesheet, load_preference, resolve_theme,
    save_preference,
)

log = logging.getLogger(__name__)

__all__ = ["BetterSearchWindow", "AccountsPanel", "ResultRow", "run"]


CHEVRON_COLLAPSED = "▸"
CHEVRON_EXPANDED = "▾"


class Toast(QLabel):
    """A brief confirmation that fades out on its own.

    Used for clipboard copies, where a dialog would be absurd and no feedback
    at all leaves the user wondering whether the click registered. It never
    takes focus and never blocks, so it cannot get in the way of the next
    search.
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("toast")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hide()

        self._effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._effect)
        self._fade = QPropertyAnimation(self._effect, b"opacity", self)
        self._fade.setDuration(400)
        self._fade.finished.connect(self._finished)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._start_fade)

    def show_message(self, text: str, milliseconds: int = 1800) -> None:
        self._fade.stop()
        self._effect.setOpacity(1.0)
        self.setText(text)
        self.adjustSize()
        self._reposition()
        self.show()
        self.raise_()
        self._timer.start(milliseconds)

    def _reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        x = (parent.width() - self.width()) // 2
        y = parent.height() - self.height() - 28
        self.move(max(0, x), max(0, y))

    def _start_fade(self) -> None:
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.start()

    def _finished(self) -> None:
        if self._effect.opacity() <= 0.01:
            self.hide()


class CopyableLabel(QLabel):
    """A value that copies itself to the clipboard when clicked.

    Part numbers are the thing people came here for, and the next thing they do
    with one is paste it somewhere else. Making them select the text first is a
    small tax charged on the most common action in the app.
    """

    copied = Signal(str)

    def __init__(self, text: str, parent=None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to copy")
        # Selection still works for anyone who wants a partial copy.
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.MouseButton.LeftButton and not self.selectedText():
            value = self.text().strip()
            if value:
                QApplication.clipboard().setText(value)
                self.copied.emit(value)
        super().mouseReleaseEvent(event)


class ClickableLabel(QLabel):
    """A label that reports clicks.

    Used for the result title and its chevron. Qt has no clickable label, and
    the alternative — a rich-text link — brings underlines and link colouring
    that fight the row's own typography, and needs re-escaping every string.
    """

    clicked = Signal()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


# --------------------------------------------------------------------- workers

class SearchSignals(QObject):
    """Signals are declared on a QObject; QRunnable is not one."""

    finished = Signal(int, object)   # generation, SearchOutcome
    failed = Signal(int, str)        # generation, message


class SearchTask(QRunnable):
    """Runs one search off the GUI thread."""

    def __init__(self, aggregator: Aggregator, query: str, generation: int) -> None:
        super().__init__()
        self.signals = SearchSignals()
        self._aggregator = aggregator
        self._query = query
        self._generation = generation

    @Slot()
    def run(self) -> None:
        try:
            outcome = self._aggregator.search(self._query)
            self.signals.finished.emit(self._generation, outcome)
        except Exception as exc:  # noqa: BLE001 - a crash here must still reach the UI
            log.exception("Search failed unexpectedly.")
            self.signals.failed.emit(self._generation, f"{type(exc).__name__}: {exc}")


class DetailSignals(QObject):
    finished = Signal(object, object)   # target ResultRow, list[CrossReference]


class DetailTask(QRunnable):
    """Fetches a product page's cross-reference table for one expanded row."""

    def __init__(self, provider, url: str, row) -> None:
        super().__init__()
        self.signals = DetailSignals()
        self._provider = provider
        self._url = url
        self._row = row

    @Slot()
    def run(self) -> None:
        refs = self._provider.fetch_details(self._url)
        self.signals.finished.emit(self._row, refs)


class BranchSignals(QObject):
    listed = Signal(object)        # list[Branch]
    switched = Signal(str, object)  # confirmed code, Branch | None
    current = Signal(object)       # Branch | None


class BranchListTask(QRunnable):
    """Looks up branches by number, city or ZIP. Read-only."""

    def __init__(self, provider, query: str, by_number: bool) -> None:
        super().__init__()
        self.signals = BranchSignals()
        self._provider = provider
        self._query = query
        self._by_number = by_number

    @Slot()
    def run(self) -> None:
        self.signals.listed.emit(
            self._provider.search_branches(self._query, by_number=self._by_number))


class BranchSwitchTask(QRunnable):
    """Performs the account-level branch change. Only ever user-confirmed."""

    def __init__(self, provider, branch) -> None:
        super().__init__()
        self.signals = BranchSignals()
        self._provider = provider
        self._branch = branch

    @Slot()
    def run(self) -> None:
        try:
            confirmed = self._provider.set_default_branch(self._branch.code)
        except Exception as exc:  # noqa: BLE001
            log.warning("Branch switch failed: %s", type(exc).__name__)
            confirmed = None
        self.signals.switched.emit(confirmed or "", self._branch)


class CurrentBranchTask(QRunnable):
    """Reads the signed-in branch from the site."""

    def __init__(self, provider) -> None:
        super().__init__()
        self.signals = BranchSignals()
        self._provider = provider

    @Slot()
    def run(self) -> None:
        self.signals.current.emit(self._provider.current_branch())


class StockSignals(QObject):
    finished = Signal(object, object)   # target ResultRow, StockInfo | None


class StockTask(QRunnable):
    """Fetches branch availability for a single part, on demand."""

    def __init__(self, provider, part_number: str, row) -> None:
        super().__init__()
        self.signals = StockSignals()
        self._provider = provider
        self._part_number = part_number
        self._row = row

    @Slot()
    def run(self) -> None:
        info = self._provider.check_stock(self._part_number, RequestBudget(4))
        self.signals.finished.emit(self._row, info)


class BranchPopover(QFrame):
    """Compact branch switcher: one field, results, click to switch.

    Deliberately not a reproduction of the supplier's own dialog, which is a
    modal with a toggle switch that changes what the single text box means and
    a separate Search button before anything happens. That is three decisions
    and two clicks before you have looked anything up.

    Here there is one field. Type ``402`` and it searches by number; type
    ``Charlotte, NC`` and it searches by location — the input tells you which
    it did rather than making you tell it first. Recently used branches sit
    underneath for one-click swapping, which is the common case for someone
    covering another counter.
    """

    switch_requested = Signal(object)   # Branch

    def __init__(self, palette, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("popover")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setWindowFlags(Qt.WindowType.Popup)
        self.palette_tokens = palette

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.field = QLineEdit(self)
        self.field.setPlaceholderText("Branch number, or city, state")
        self.field.setClearButtonEnabled(True)
        self.field.returnPressed.connect(self._search)
        layout.addWidget(self.field)

        self.hint = QLabel("", self)
        self.hint.setObjectName("snippet")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        self.results_box = QVBoxLayout()
        self.results_box.setSpacing(2)
        layout.addLayout(self.results_box)

        self.recent_heading = QLabel("Recent", self)
        self.recent_heading.setObjectName("detailHeader")
        self.recent_heading.setVisible(False)
        layout.addWidget(self.recent_heading)

        self.recent_box = QVBoxLayout()
        self.recent_box.setSpacing(2)
        layout.addLayout(self.recent_box)

        note = QLabel(
            "Switching also changes your default branch on the supplier's site.", self)
        note.setObjectName("snippet")
        note.setWordWrap(True)
        layout.addWidget(note)

        self._rows: list[QWidget] = []
        self._recent_rows: list[QWidget] = []
        self.search_requested = None   # set by the window

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def looks_like_a_number(query: str) -> bool:
        """Decide whether the typed value is a branch code or a place.

        Branch codes run to four digits (58, 402, 504, 900); a US ZIP is five.
        So digits alone are not enough to tell them apart, and length is what
        separates them. Getting this wrong is not fatal — the wrong search just
        returns nothing — but it is the whole reason this control has one field
        instead of the supplier's toggle switch, so it should be right.
        """
        digits = query.strip().lstrip("#")
        return digits.isdigit() and len(digits) <= 4

    def _search(self) -> None:
        query = self.field.text().strip().lstrip("#")
        if not query or self.search_requested is None:
            return
        by_number = self.looks_like_a_number(query)
        self.hint.setText(
            f"Looking up branch {query}…" if by_number
            else f"Looking for branches near {query}…"
        )
        self._clear(self.results_box, self._rows)
        self.search_requested(query, by_number)

    @staticmethod
    def _clear(layout, holder: list) -> None:
        for widget in holder:
            layout.removeWidget(widget)
            widget.deleteLater()
        holder.clear()

    def _branch_button(self, branch) -> QWidget:
        button = QPushButton(f"#{branch.code}   {branch.name}", self)
        button.setObjectName("rowAction")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(lambda _c=False, b=branch: self.switch_requested.emit(b))
        return button

    def show_results(self, branches: list) -> None:
        self._clear(self.results_box, self._rows)
        if not branches:
            self.hint.setText("No branches matched that.")
            return
        self.hint.setText("")
        for branch in branches[:8]:
            widget = self._branch_button(branch)
            self.results_box.addWidget(widget)
            self._rows.append(widget)

    def show_recent(self, branches: list) -> None:
        self._clear(self.recent_box, self._recent_rows)
        self.recent_heading.setVisible(bool(branches))
        for branch in branches[:5]:
            widget = self._branch_button(branch)
            self.recent_box.addWidget(widget)
            self._recent_rows.append(widget)

    def open_at(self, anchor: QWidget) -> None:
        self.setMinimumWidth(max(320, anchor.width() * 3))
        point = anchor.mapToGlobal(anchor.rect().bottomLeft())
        self.move(point.x(), point.y() + 6)
        self.show()
        self.field.setFocus()
        self.field.selectAll()


# --------------------------------------------------------------------- dialogs

class AccountsPanel(QWidget):
    """Credential entry, rendered inline in the main window.

    This is deliberately *not* a modal dialog. A password popup thrown at the
    user the instant the app opens is both unpleasant and slightly alarming —
    it looks like the sort of thing you are trained not to type into. Putting
    the same fields in the window's own empty space, with an explanation of
    where the password goes, reads as setup rather than as an interrogation.
    It also fills the dead area below the search box, which on first run has
    nothing in it anyway.

    The user types their password here and nowhere else. It goes straight to
    the OS keyring; it is never written to a config file, never logged, and
    never requested anywhere outside this panel.

    The two accounts are labelled with what they actually are — one a personal
    login, one a shared branch login — because storing the wrong one under the
    wrong name is an easy mistake with annoying consequences.
    """

    saved = Signal()
    cancelled = Signal()

    def __init__(self, config: Config, store: CredentialStore, parent=None) -> None:
        super().__init__(parent)
        self._config = config
        self._store = store
        self._fields: dict[str, dict[str, QLineEdit]] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 0)
        outer.setSpacing(14)

        heading = QLabel("Connect your supplier accounts", self)
        heading.setObjectName("panelHeading")
        outer.addWidget(heading)

        intro = QLabel(
            "BetterSearch signs in to each supplier's site on your behalf so it can "
            "search both catalogs at once. Enter each login once — passwords are "
            "handed to Windows Credential Manager, the same place Windows keeps its "
            "own saved sign-ins. They are never written to a file, a log, or this "
            "app's database.",
            self,
        )
        intro.setObjectName("panelIntro")
        intro.setWordWrap(True)
        outer.addWidget(intro)

        columns = QHBoxLayout()
        columns.setSpacing(14)

        for provider in config.enabled_providers:
            if not provider.login_post_url:
                continue

            box = QGroupBox(provider.credential_label, self)
            form = QFormLayout(box)
            form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
            form.setSpacing(8)

            try:
                existing = store.get(provider.name)
            except KeyringUnavailable:
                existing = None

            entries: dict[str, QLineEdit] = {}

            username = QLineEdit(box)
            username.setPlaceholderText("Username")
            if existing:
                username.setText(existing.username)
            form.addRow("Username", username)
            entries["username"] = username

            password = QLineEdit(box)
            password.setEchoMode(QLineEdit.EchoMode.Password)
            password.setPlaceholderText("Password")
            # Let the user confirm what they typed rather than retype blind.
            password.setClearButtonEnabled(True)
            _add_reveal_action(password)
            form.addRow("Password", password)
            entries["password"] = password

            # Some portals want a non-secret companion field on the login form
            # (a display name). It is a setting, not a secret, so it is stored
            # alongside the username rather than in the keyring.
            for _form_field, cred_key in provider.login_prompt_fields.items():
                extra = QLineEdit(box)
                label = cred_key.replace("_", " ").title()
                extra.setPlaceholderText(f"{label} (shown on their site)")
                if existing:
                    extra.setText(existing.field(cred_key))
                form.addRow(label, extra)
                entries[cred_key] = extra

            if existing:
                note = QLabel("Password already saved — leave blank to keep it.")
                note.setStyleSheet("color:#5f6368; font-size:11px;")
                note.setWordWrap(True)
                form.addRow("", note)

            self._fields[provider.name] = entries
            columns.addWidget(box, 1)

        outer.addLayout(columns)

        footer = QHBoxLayout()
        self.status = QLabel("", self)
        self.status.setObjectName("panelStatus")
        footer.addWidget(self.status, 1)

        self.cancel_button = QPushButton("Not now", self)
        self.cancel_button.clicked.connect(self.cancelled.emit)
        footer.addWidget(self.cancel_button)

        save = QPushButton("Save and start searching", self)
        save.setObjectName("primary")
        save.clicked.connect(self._save)
        footer.addWidget(save)
        outer.addLayout(footer)

        outer.addStretch(1)

    def focus_first_empty(self) -> None:
        for entries in self._fields.values():
            for widget in entries.values():
                if not widget.text():
                    widget.setFocus()
                    return

    def refresh(self) -> None:
        """Reload stored values, so reopening the panel shows current state."""
        for name, entries in self._fields.items():
            try:
                existing = self._store.get(name)
            except KeyringUnavailable:
                existing = None
            if existing:
                entries["username"].setText(existing.username)
                for key, widget in entries.items():
                    if key not in ("username", "password"):
                        widget.setText(existing.field(key))
            entries["password"].clear()
        self.status.setText("")

    def _save(self) -> None:
        try:
            stored_any = False
            for name, entries in self._fields.items():
                username = entries["username"].text().strip()
                password = entries["password"].text()
                if not username:
                    continue

                if not password:
                    existing = self._store.get(name)
                    if existing is None:
                        self.status.setText(
                            f"Enter a password for {name}, or clear its username to skip it."
                        )
                        entries["password"].setFocus()
                        return
                    password = existing.password

                extra = {
                    key: widget.text().strip()
                    for key, widget in entries.items()
                    if key not in ("username", "password")
                }
                self._store.set(name, Credentials(username, password, extra))
                # Clear the field so the plaintext does not sit in a live widget
                # any longer than it has to.
                entries["password"].clear()
                stored_any = True

            if not stored_any:
                self.status.setText("Enter at least one account, or choose Not now.")
                return
        except KeyringUnavailable as exc:
            QMessageBox.critical(self, "Keyring unavailable", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("Saving credentials failed.")
            QMessageBox.critical(self, "Could not save", f"{type(exc).__name__}: {exc}")
            return
        self.saved.emit()


class ComparePanel(QWidget):
    """Selected results, side by side.

    Mini-split line sets differ by one fraction in the middle of an otherwise
    identical description; compressors differ by voltage and phase buried in a
    string of digits. Scrolling between two rows to spot which character moved
    is exactly the task a person is bad at and a column layout is good at.

    Rows are laid out as one column per result with a shared label column, and
    **values that differ are highlighted** — the whole point is finding the
    difference, so the view marks it rather than leaving it to be hunted.
    """

    closed = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        header = QHBoxLayout()
        heading = QLabel("Compare results", self)
        heading.setObjectName("panelHeading")
        header.addWidget(heading)
        header.addStretch(1)
        close = QPushButton("Back to results", self)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.clicked.connect(self.closed.emit)
        header.addWidget(close)
        layout.addLayout(header)

        self.hint = QLabel("", self)
        self.hint.setObjectName("panelIntro")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.host = QWidget()
        self.host.setObjectName("resultsHost")
        self.grid = QGridLayout(self.host)
        self.grid.setContentsMargins(0, 0, 8, 0)
        self.grid.setHorizontalSpacing(18)
        self.grid.setVerticalSpacing(8)
        self.scroll.setWidget(self.host)
        layout.addWidget(self.scroll, 1)

    def show_results(self, results: list, palette) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        if len(results) < 2:
            self.hint.setText(
                "Tick two or more results with the checkbox on each card, then "
                "choose Compare results."
            )
            return
        self.hint.setText(f"Comparing {len(results)} results. Differences are highlighted.")

        rows = [
            ("Confidence", [str(r.confidence) for r in results]),
            ("Part number", [r.part_number or "—" for r in results]),
            ("Manufacturer", [self._manufacturer(r) for r in results]),
            ("Sources", [", ".join(s.upper() for s in r.sources) for r in results]),
            ("Price", [self._price(r) for r in results]),
            ("Title", [r.title or "—" for r in results]),
            ("Description", [r.snippet or "—" for r in results]),
        ]

        for column, result in enumerate(results, start=1):
            head = QLabel(result.part_number or result.title[:24], self.host)
            head.setObjectName("sectionHeading")
            head.setWordWrap(True)
            self.grid.addWidget(head, 0, column)
            self.grid.setColumnStretch(column, 1)

        for row_index, (label, values) in enumerate(rows, start=1):
            name = QLabel(label, self.host)
            name.setObjectName("detailHeader")
            self.grid.addWidget(name, row_index, 0, Qt.AlignmentFlag.AlignTop)

            differs = len({v.strip().lower() for v in values}) > 1
            for column, value in enumerate(values, start=1):
                cell = QLabel(value, self.host)
                cell.setWordWrap(True)
                cell.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                if differs:
                    cell.setStyleSheet(
                        f"background:{palette.warning_soft}; color:{palette.text};"
                        f"border-radius:4px; padding:3px 6px;"
                    )
                self.grid.addWidget(cell, row_index, column, Qt.AlignmentFlag.AlignTop)

        self.grid.setRowStretch(len(rows) + 1, 1)

    @staticmethod
    def _manufacturer(result) -> str:
        names = {r.manufacturer for r in result.results if r.manufacturer}
        return ", ".join(sorted(names)) if names else "—"

    @staticmethod
    def _price(result) -> str:
        prices = [r.price for r in result.results if r.price]
        return prices[0] if prices else "—"


class OptionsPanel(QWidget):
    """Everything that is a setting, behind one button.

    The header had grown to four controls competing with the search box —
    Accounts, a theme dropdown, a branch chip and a log link — three of which
    are touched about once a month. Those three are settings, so they live
    together behind one Options button, on tabs. The branch chip stays in the
    header because it is not a setting: it labels the stock figures on screen
    and changes several times a day.
    """

    closed = Signal()
    accounts_saved = Signal()
    theme_changed = Signal(str)

    def __init__(self, config: Config, store: CredentialStore, theme_preference: str,
                 parent=None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)

        header = QHBoxLayout()
        heading = QLabel("Options", self)
        heading.setObjectName("panelHeading")
        header.addWidget(heading)
        header.addStretch(1)
        close = QPushButton("Back to results", self)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.clicked.connect(self.closed.emit)
        header.addWidget(close)
        layout.addLayout(header)

        self.tabs = QTabWidget(self)
        layout.addWidget(self.tabs, 1)

        # --- accounts ------------------------------------------------------
        self.accounts = AccountsPanel(config, store, self)
        self.accounts.saved.connect(self.accounts_saved.emit)
        self.accounts.cancel_button.setVisible(False)
        self.tabs.addTab(self.accounts, "Accounts")

        # --- appearance ----------------------------------------------------
        appearance = QWidget(self)
        form = QFormLayout(appearance)
        form.setContentsMargins(18, 18, 18, 18)
        form.setSpacing(12)

        self.theme_box = QComboBox(appearance)
        self.theme_box.setCursor(Qt.CursorShape.PointingHandCursor)
        for key, label in THEME_LABELS.items():
            self.theme_box.addItem(label, key)
        self.theme_box.setCurrentIndex(max(0, self.theme_box.findData(theme_preference)))
        self.theme_box.currentIndexChanged.connect(
            lambda _i: self.theme_changed.emit(self.theme_box.currentData()))
        form.addRow("Theme", self.theme_box)

        note = QLabel(
            "“Match Windows” follows your system light/dark setting, and switches "
            "to a high-contrast palette automatically if you turn high contrast on.",
            appearance,
        )
        note.setObjectName("snippet")
        note.setWordWrap(True)
        form.addRow("", note)
        self.tabs.addTab(appearance, "Appearance")

        # --- logs ----------------------------------------------------------
        logs = QWidget(self)
        logs_layout = QVBoxLayout(logs)
        logs_layout.setContentsMargins(18, 18, 18, 18)
        logs_layout.setSpacing(10)

        explanation = QLabel(
            "BetterSearch keeps a rolling log of searches, timings and any supplier "
            "errors. When results look wrong — a source returning nothing, or a "
            "search timing out — the log usually says which. It never records "
            "passwords or session cookies.",
            logs,
        )
        explanation.setObjectName("snippet")
        explanation.setWordWrap(True)
        logs_layout.addWidget(explanation)

        path_label = QLabel(str(log_path()), logs)
        path_label.setObjectName("snippet")
        path_label.setWordWrap(True)
        path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        logs_layout.addWidget(path_label)

        buttons = QHBoxLayout()
        open_folder = QPushButton("Open log folder", logs)
        open_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        open_folder.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_path().parent))))
        buttons.addWidget(open_folder)
        buttons.addStretch(1)
        logs_layout.addLayout(buttons)
        logs_layout.addStretch(1)
        self.tabs.addTab(logs, "Logs")

    def show_accounts(self) -> None:
        self.tabs.setCurrentIndex(0)
        self.accounts.refresh()
        self.accounts.focus_first_empty()


def _glyph_icon(glyph: str, colour: str, size: int = 16) -> QIcon:
    """Render a text glyph into an icon.

    Qt's built-in standard icons have no "show password" among them, and the
    nearest candidates all mean something else — a green tick reads as
    "accepted", which is actively misleading next to a field the user has not
    submitted yet. Drawing the glyph keeps the meaning right and inherits the
    theme's colour.
    """
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setPen(QColor(colour))
    font = painter.font()
    font.setPointSize(int(size * 0.62))
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, glyph)
    painter.end()
    return QIcon(pixmap)


def _add_reveal_action(field: QLineEdit, colour: str = "#5d6773") -> None:
    """Add a toggle so a mistyped password can be checked before saving."""
    action = field.addAction(
        _glyph_icon("👁", colour), QLineEdit.ActionPosition.TrailingPosition)
    action.setToolTip("Show password")
    action.setCheckable(True)

    def toggle(checked: bool) -> None:
        field.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        action.setToolTip("Hide password" if checked else "Show password")

    action.toggled.connect(toggle)


# --------------------------------------------------------------------- widgets

class ResultRow(QFrame):
    """One merged result, expandable in place.

    Clicking the title expands the row rather than navigating away. At a
    counter, the question after "is this the part" is almost always "who has
    one", and losing the result list to a browser tab to answer that is the
    wrong trade.

    The expanded panel leads with **stock**, because that is what the expansion
    is for. An earlier version led with the score breakdown; in practice nobody
    reads why a result ranked third once they can see it is the right part, so
    that moved to the confidence badge's tooltip where it is available without
    taking up room.

    Both the stock lookup and the cross-reference lookup fire the first time a
    row is expanded, and never for a whole result list — a search returning 36
    rows must not become 72 extra requests.
    """

    copied = Signal(str)
    selection_changed = Signal()

    def __init__(self, result: MergedResult, palette, on_open, on_stock=None,
                 on_details=None, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("row")
        self.result = result
        self.palette_tokens = palette
        self._on_open = on_open
        self._on_stock = on_stock
        self._on_details = on_details
        self._loaded = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Depth, but only where depth is wanted. High contrast switches shadows
        # off at the palette level rather than each widget deciding.
        if palette.shadows:
            shadow = QGraphicsDropShadowEffect(self)
            shadow.setBlurRadius(18)
            shadow.setOffset(0, 2)
            shadow.setColor(QColor(0, 0, 0, 46 if palette.name.endswith("dark") else 26))
            self.setGraphicsEffect(shadow)

        head = QWidget(self)
        head.setObjectName("rowHead")
        outer = QHBoxLayout(head)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(14)
        root.addWidget(head)

        self.select_box = QCheckBox(head)
        self.select_box.setToolTip("Select for side-by-side comparison")
        self.select_box.toggled.connect(lambda _c: self.selection_changed.emit())
        outer.addWidget(self.select_box, 0, Qt.AlignmentFlag.AlignTop)

        self.badge = QLabel(str(result.confidence), head)
        self.badge.setObjectName("badge")
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.setStyleSheet(badge_style(palette, result.bucket()))
        # The score breakdown lives here rather than in the panel: available on
        # demand, invisible the rest of the time.
        self.badge.setToolTip(result.annotations.get("explain", ""))
        self.badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        outer.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)

        body = QVBoxLayout()
        body.setSpacing(6)
        outer.addLayout(body, 1)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)

        self.chevron = ClickableLabel(CHEVRON_COLLAPSED, head)
        self.chevron.setObjectName("chevron")
        self.chevron.setCursor(Qt.CursorShape.PointingHandCursor)
        self.chevron.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.chevron.clicked.connect(self.toggle)
        title_row.addWidget(self.chevron, 0, Qt.AlignmentFlag.AlignTop)

        self.title = ClickableLabel(result.title or "(untitled)", head)
        self.title.setObjectName("title")
        self.title.setWordWrap(True)
        self.title.setCursor(Qt.CursorShape.PointingHandCursor)
        self.title.setToolTip("Show stock and details")
        self.title.clicked.connect(self.toggle)
        title_row.addWidget(self.title, 1)
        body.addLayout(title_row)

        meta = QHBoxLayout()
        meta.setSpacing(10)
        for source in result.sources:
            tag = QLabel(source.upper(), head)
            tag.setObjectName("sourceTag")
            tag.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            meta.addWidget(tag)

        if result.part_number:
            part = CopyableLabel(result.part_number, head)
            part.setObjectName("part")
            part.setFont(QFont("Cascadia Mono, Consolas, monospace", 9))
            part.copied.connect(self.copied.emit)
            meta.addWidget(part)

        prices = [r.price for r in result.results if r.price]
        if prices:
            price = QLabel(prices[0], head)
            price.setObjectName("price")
            meta.addWidget(price)

        meta.addStretch(1)
        body.addLayout(meta)

        if result.snippet:
            snippet = QLabel(result.snippet, head)
            snippet.setObjectName("snippet")
            snippet.setWordWrap(True)
            body.addWidget(snippet)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        for source, url in result.links:
            button = QPushButton(f"Open on {source.upper()}", head)
            button.setObjectName("rowAction")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _checked=False, u=url: on_open(u))
            actions.addWidget(button)

        self.expand_button = QPushButton("Stock and details", head)
        self.expand_button.setObjectName("linkButton")
        self.expand_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.expand_button.clicked.connect(self.toggle)
        actions.addWidget(self.expand_button)

        actions.addStretch(1)
        body.addLayout(actions)

        # ---------------------------------------------------------- details
        self.details = QWidget(self)
        self.details.setObjectName("details")
        self._details_layout = QVBoxLayout(self.details)
        self._details_layout.setContentsMargins(76, 12, 16, 14)
        self._details_layout.setSpacing(12)
        self.details.setVisible(False)
        root.addWidget(self.details)

        self._build_details()

    # ------------------------------------------------------------------ detail

    def _build_details(self) -> None:
        # --- stock, first, because it is what the panel is for -------------
        self.stock_card = QFrame(self.details)
        self.stock_card.setObjectName("stockCard")
        stock_layout = QVBoxLayout(self.stock_card)
        stock_layout.setContentsMargins(14, 12, 14, 12)
        stock_layout.setSpacing(8)

        heading = QLabel("Branch stock", self.stock_card)
        heading.setObjectName("sectionHeading")
        stock_layout.addWidget(heading)

        self.stock_summary = QLabel("", self.stock_card)
        self.stock_summary.setObjectName("stockLine")
        # The bug this replaces: an unwrapped label ran the availability
        # sentence off the right edge of the window.
        self.stock_summary.setWordWrap(True)
        self.stock_summary.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        stock_layout.addWidget(self.stock_summary)

        self.branch_container = QWidget(self.stock_card)
        self.branch_layout = QVBoxLayout(self.branch_container)
        self.branch_layout.setContentsMargins(0, 0, 0, 0)
        self.branch_layout.setSpacing(3)
        stock_layout.addWidget(self.branch_container)

        self._details_layout.addWidget(self.stock_card)

        # --- per-source comparison ----------------------------------------
        sources_heading = QLabel("Listed by", self.details)
        sources_heading.setObjectName("sectionHeading")
        self._details_layout.addWidget(sources_heading)

        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(5)
        grid.setColumnStretch(3, 1)
        for column, text in enumerate(["SOURCE", "PART NUMBER", "PRICE", "DESCRIPTION"]):
            label = QLabel(text, self.details)
            label.setObjectName("detailHeader")
            grid.addWidget(label, 0, column)

        for row, hit in enumerate(self.result.results, start=1):
            grid.addWidget(QLabel(hit.source.upper(), self.details), row, 0)
            part = CopyableLabel(hit.part_number or "—", self.details)
            part.setFont(QFont("Cascadia Mono, Consolas, monospace", 9))
            part.copied.connect(self.copied.emit)
            grid.addWidget(part, row, 1)
            grid.addWidget(QLabel(hit.price or "—", self.details), row, 2)
            description = QLabel(hit.snippet or hit.title or "—", self.details)
            description.setWordWrap(True)
            grid.addWidget(description, row, 3)
        self._details_layout.addLayout(grid)

        # --- cross references / supersedes ---------------------------------
        self.xref_heading = QLabel("Cross reference / supersedes", self.details)
        self.xref_heading.setObjectName("sectionHeading")
        self.xref_heading.setVisible(False)
        self._details_layout.addWidget(self.xref_heading)

        self.xref_status = QLabel("", self.details)
        self.xref_status.setObjectName("snippet")
        self.xref_status.setWordWrap(True)
        # An empty label still occupies a line, which left a blank band under
        # the heading once results arrived.
        self.xref_status.setVisible(False)
        self._details_layout.addWidget(self.xref_status)

        self.xref_container = QWidget(self.details)
        self.xref_layout = QVBoxLayout(self.xref_container)
        self.xref_layout.setContentsMargins(0, 0, 0, 0)
        self.xref_layout.setSpacing(3)
        self._details_layout.addWidget(self.xref_container)

    def toggle(self) -> None:
        expanded = not self.details.isVisible()
        self.details.setVisible(expanded)
        self.chevron.setText(CHEVRON_EXPANDED if expanded else CHEVRON_COLLAPSED)
        self.expand_button.setText("Hide details" if expanded else "Stock and details")

        if expanded and not self._loaded:
            self._loaded = True
            if self._on_stock and self.result.part_number:
                self.stock_summary.setText("Checking branch stock…")
                self._on_stock(self)
            else:
                self.stock_card.setVisible(False)
            if self._on_details:
                self._set_xref_status("Looking up cross references…")
                self._on_details(self)

    def invalidate_stock(self) -> None:
        """Mark shown stock as belonging to a branch we are no longer on.

        Leaving figures on screen after a branch switch would silently
        attribute one branch's stock to another — the single most misleading
        thing this panel could do.
        """
        if not self._loaded:
            return
        self._loaded = False
        for holder in list(self.branch_container.findChildren(QWidget)):
            holder.deleteLater()
        self.stock_summary.setText(
            "Branch changed — expand again to re-check stock.")

    def _set_xref_status(self, text: str) -> None:
        self.xref_status.setText(text)
        self.xref_status.setVisible(bool(text))

    # ------------------------------------------------------------------ fills

    def show_stock(self, info) -> None:
        """Render branch availability. Called on the GUI thread."""
        if info is None:
            self.stock_summary.setText("Stock information is not available for this item.")
            return

        self.stock_summary.setText(info.summary)

        home = info.home
        if home:
            self._add_branch(home, emphasise=True)
        for branch in info.others:
            self._add_branch(branch)

        if not info.branches:
            note = QLabel("No branch breakdown returned.", self.branch_container)
            note.setObjectName("branchLine")
            note.setWordWrap(True)
            self.branch_layout.addWidget(note)

    def _add_branch(self, branch, emphasise: bool = False) -> None:
        """One branch line: name on the left, one status on the right.

        The first version put the status text, a "your branch" tag and the
        quantity in the same right-hand run, which for an out-of-stock home
        branch rendered as "Available to Order your branch Available to Order"
        — the same phrase twice around a tag, because the status *was* the
        quantity label. Now the tag sits with the name it qualifies, and the
        right-hand column carries exactly one thing.
        """
        row = QWidget(self.branch_container)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(8)

        label = QLabel(branch.label, row)
        label.setObjectName("stockLine" if emphasise else "branchLine")
        if emphasise:
            label.setStyleSheet("font-weight:600;")
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(label)

        if emphasise:
            tag = QLabel("your branch", row)
            tag.setObjectName("homeTag")
            tag.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            layout.addWidget(tag)

        layout.addStretch(1)

        # Exactly one status on the right: a count when there is stock, the
        # site's own wording when there is not.
        if branch.has_stock:
            status = QLabel(f"{branch.quantity} in stock", row)
            status.setObjectName("branchStock")
        else:
            status = QLabel(branch.note or "none", row)
            status.setObjectName("branchStatus")
        status.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        layout.addWidget(status)

        if branch.phone:
            phone = QLabel(branch.phone, row)
            phone.setObjectName("branchStatus")
            phone.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            phone.setToolTip(f"Call #{branch.code}")
            layout.addWidget(phone)

        self.branch_layout.addWidget(row)

    def show_cross_references(self, refs: list) -> None:
        """Populate the supersedes list. Called on the GUI thread."""
        if not refs:
            self._set_xref_status("No cross references listed for this part.")
            return

        self._set_xref_status("")
        self.xref_heading.setVisible(True)
        for ref in refs:
            row = QWidget(self.xref_container)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(12)

            part = CopyableLabel(ref.part_number or "—", row)
            part.setObjectName("part")
            part.setFont(QFont("Cascadia Mono, Consolas, monospace", 9))
            part.setMinimumWidth(170)
            part.copied.connect(self.copied.emit)
            layout.addWidget(part)

            description = QLabel(ref.snippet or "", row)
            description.setObjectName("snippet")
            description.setWordWrap(True)
            layout.addWidget(description, 1)

            if ref.price:
                # This column is "note"/"included" on some layouts and stock on
                # others, so it is shown verbatim rather than labelled with a
                # unit the page never claimed.
                note = QLabel(ref.price, row)
                note.setObjectName("branchStatus")
                layout.addWidget(note)

            if ref.url:
                button = QPushButton("Open", row)
                button.setObjectName("linkButton")
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.clicked.connect(lambda _c=False, u=ref.url: self._on_open(u))
                layout.addWidget(button)

            self.xref_layout.addWidget(row)


def _escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# ----------------------------------------------------------------- main window

class BetterSearchWindow(QMainWindow):
    """The main window."""

    def __init__(
        self,
        config: Config,
        aggregator: Aggregator,
        credential_store: CredentialStore,
        icon_path: str | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.aggregator = aggregator
        self.credential_store = credential_store

        self._pool = QThreadPool.globalInstance()
        self._generation = 0
        self._last_search_at = 0.0
        self._searching = False
        self._rows: list[ResultRow] = []
        self._branch_popover: BranchPopover | None = None
        self._current_branch = None
        self._recent_branches: list = []

        self.setWindowTitle("BetterSearch")
        self.setMinimumSize(820, 480)
        self.resize(1020, 700)
        if icon_path:
            self.setWindowIcon(QIcon(icon_path))

        self._theme_preference = load_preference()
        self.palette_tokens = resolve_theme(self._theme_preference)

        self._build()
        self._centre()
        self.search_box.setFocus()
        self._load_branch_state()

        if not self._any_credentials_stored():
            # Inline, in the window's own empty space — not a modal popup over
            # a blank window. Deferred one event-loop turn so the window paints
            # first and the panel appears as part of it.
            QTimer.singleShot(0, self.open_credentials)

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)

        self.search_box = QLineEdit(central)
        self.search_box.setObjectName("searchBox")
        self.search_box.setPlaceholderText("Part number, model, or description…")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.returnPressed.connect(self.on_search)
        top.addWidget(self.search_box, 1)

        self.search_button = QPushButton("Search", central)
        self.search_button.setObjectName("primary")
        self.search_button.setDefault(True)
        self.search_button.clicked.connect(self.on_search)
        top.addWidget(self.search_button)

        # Always visible: whose stock figures the app is showing. Click to
        # change it, rather than making the user go to the supplier's site.
        self.branch_button = QPushButton("Branch —", central)
        self.branch_button.setObjectName("branchChip")
        self.branch_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.branch_button.setToolTip("Stock figures come from this branch. Click to switch.")
        self.branch_button.clicked.connect(self.open_branch_switcher)
        top.addWidget(self.branch_button)

        self.options_button = QPushButton("Options", central)
        self.options_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.options_button.setToolTip("Accounts, appearance and logs")
        self.options_button.clicked.connect(self.open_options)
        top.addWidget(self.options_button)

        layout.addLayout(top)

        status_row = QHBoxLayout()
        self.status_label = QLabel("Ready.", central)
        self.status_label.setObjectName("status")
        status_row.addWidget(self.status_label, 1)

        self.compare_button = QPushButton("Compare results", central)
        self.compare_button.setObjectName("linkButton")
        self.compare_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compare_button.setToolTip(
            "Tick two or more results, then open them side by side")
        self.compare_button.clicked.connect(self.open_compare)
        status_row.addWidget(self.compare_button)
        layout.addLayout(status_row)

        self.warning_label = QLabel("", central)
        self.warning_label.setObjectName("warning")
        self.warning_label.setWordWrap(True)
        self.warning_label.hide()
        layout.addWidget(self.warning_label)

        # Two pages share the space below the search box: the results list, and
        # the first-run account setup. On first run the results area is empty
        # anyway, so setup gets a full, unhurried page instead of a modal popup
        # thrown over an empty window.
        self.pages = QStackedWidget(central)

        self.scroll = QScrollArea(self.pages)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.results_host = QWidget()
        self.results_host.setObjectName("resultsHost")
        self.results_layout = QVBoxLayout(self.results_host)
        self.results_layout.setContentsMargins(0, 0, 6, 0)
        self.results_layout.setSpacing(8)
        self.results_layout.addStretch(1)
        self.scroll.setWidget(self.results_host)
        self.pages.addWidget(self.scroll)

        self.options_panel = OptionsPanel(
            self.config, self.credential_store, self._theme_preference, self.pages)
        self.options_panel.closed.connect(self._show_results_page)
        self.options_panel.accounts_saved.connect(self._on_accounts_saved)
        self.options_panel.theme_changed.connect(self._on_theme_changed)
        self.pages.addWidget(self.options_panel)

        self.compare_panel = ComparePanel(self.pages)
        self.compare_panel.closed.connect(self._show_results_page)
        self.pages.addWidget(self.compare_panel)

        layout.addWidget(self.pages, 1)

        self.toast = Toast(central)

    # ------------------------------------------------------------------ branch

    def _branch_provider(self):
        for provider in self.aggregator.providers:
            if hasattr(provider, "set_default_branch") and provider.config.extra.get(
                    "branch_update_url"):
                return provider
        return None

    def _load_branch_state(self) -> None:
        """Show the last known branch immediately, then confirm it in the
        background. Startup must not wait on the network."""
        remembered = branches_module.load_branches()
        self._recent_branches = remembered.recent
        if remembered.current:
            self._set_branch_label(remembered.current)

        provider = self._branch_provider()
        if provider is None:
            self.branch_button.setVisible(False)
            return
        task = CurrentBranchTask(provider)
        task.signals.current.connect(self._on_current_branch)
        self._pool.start(task)

    def _set_branch_label(self, branch) -> None:
        self._current_branch = branch
        if branch is None:
            self.branch_button.setText("Branch —")
            return
        # Keep the chip short. Branch names run long ("CHARLOTTE/PINEVILLE, NC")
        # and this sits next to the search box, which matters more.
        name = branch.name.split(",")[0].strip() if branch.name else ""
        if len(name) > 16:
            name = name.split("/")[-1].strip()[:16]
        self.branch_button.setText(f"Branch {branch.code}" + (f" · {name.title()}" if name else ""))
        self.branch_button.setToolTip(
            f"Stock figures come from #{branch.code} {branch.name}.\nClick to switch branch."
            if branch.name else "Click to switch branch."
        )

    @Slot(object)
    def _on_current_branch(self, branch) -> None:
        if branch is None:
            return
        self._set_branch_label(branch)
        branches_module.remember_current(branch)

    @Slot()
    def open_branch_switcher(self) -> None:
        provider = self._branch_provider()
        if provider is None:
            return
        if self._branch_popover is None:
            self._branch_popover = BranchPopover(self.palette_tokens, self)
            self._branch_popover.search_requested = self._search_branches
            self._branch_popover.switch_requested.connect(self._confirm_branch_switch)
        self._branch_popover.show_recent(
            [b for b in self._recent_branches
             if self._current_branch is None or b.code != self._current_branch.code]
        )
        self._branch_popover.open_at(self.branch_button)

    def _search_branches(self, query: str, by_number: bool) -> None:
        provider = self._branch_provider()
        if provider is None:
            return
        task = BranchListTask(provider, query, by_number)
        task.signals.listed.connect(self._on_branches_listed)
        self._pool.start(task)

    @Slot(object)
    def _on_branches_listed(self, branches) -> None:
        if self._branch_popover is not None:
            self._branch_popover.show_results(list(branches))

    def _confirm_branch_switch(self, branch) -> None:
        """Ask once, then remember the answer.

        This writes to the user's account, so it is not something to do
        silently. It is also not worth a modal every single time — asking on
        every switch is the friction that made the supplier's own dialog
        unpleasant, so the confirmation carries a "don't ask again".
        """
        if self._branch_popover is not None:
            self._branch_popover.hide()

        if branches_module.should_confirm():
            box = QMessageBox(self)
            box.setWindowTitle("Change branch")
            box.setIcon(QMessageBox.Icon.Question)
            box.setText(f"Switch to branch #{branch.code} {branch.name}?")
            box.setInformativeText(
                "This also changes your default branch on the supplier's website, "
                "not just inside BetterSearch."
            )
            box.setStandardButtons(
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
            skip = QCheckBox("Don't ask again", box)
            box.setCheckBox(skip)
            if box.exec() != QMessageBox.StandardButton.Ok:
                return
            if skip.isChecked():
                branches_module.set_confirm(False)

        provider = self._branch_provider()
        if provider is None:
            return
        self.status_label.setText(f"Switching to branch {branch.code}…")
        task = BranchSwitchTask(provider, branch)
        task.signals.switched.connect(self._on_branch_switched)
        self._pool.start(task)

    @Slot(str, object)
    def _on_branch_switched(self, confirmed: str, branch) -> None:
        if not confirmed:
            self._show_warning(
                f"Could not switch to branch #{branch.code}. The site did not confirm "
                "the change — your branch is unchanged."
            )
            self.status_label.setText("Branch unchanged.")
            return

        self._set_branch_label(branch)
        self._recent_branches = branches_module.remember_current(branch)
        self.status_label.setText(
            f"Now showing stock for branch {confirmed}. Search again to refresh results."
        )
        # Stock already on screen refers to the old branch, so it must not be
        # left sitting there looking current.
        for row in self._rows:
            row.invalidate_stock()

    # ------------------------------------------------------------------ theme

    @Slot(str)
    def _on_theme_changed(self, preference: str) -> None:
        if preference == self._theme_preference:
            return
        self._theme_preference = preference
        save_preference(preference)
        self.apply_theme()
        log.info("Appearance changed to %s.", preference)

    def apply_theme(self) -> None:
        """Re-resolve the palette and restyle everything currently on screen.

        Applied live rather than on next launch — an appearance setting that
        needs a restart to take effect is one the user assumes is broken.
        """
        self.palette_tokens = resolve_theme(self._theme_preference)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_stylesheet(self.palette_tokens))
        # Badges carry per-widget colour, so they are the one thing a global
        # stylesheet swap cannot reach.
        for row in self._rows:
            row.palette_tokens = self.palette_tokens
            row.badge.setStyleSheet(
                badge_style(self.palette_tokens, row.result.bucket())
            )

    @Slot()
    def _on_system_theme_changed(self) -> None:
        """Follow Windows when the preference is "Match Windows"."""
        if self._theme_preference == "auto":
            log.info("System appearance changed; following it.")
            self.apply_theme()

    def _centre(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geometry = self.frameGeometry()
        geometry.moveCenter(screen.availableGeometry().center())
        self.move(geometry.topLeft())

    # ------------------------------------------------------------------ search

    def _any_credentials_stored(self) -> bool:
        return any(
            self.credential_store.has_credentials(p.name)
            for p in self.config.enabled_providers
            if p.login_post_url
        )

    @Slot()
    def on_search(self) -> None:
        query = self.search_box.text().strip()
        if not query or self._searching:
            return

        # Debounce. Holding Enter down must not turn into a burst of requests
        # against either supplier.
        now = time.monotonic()
        if now - self._last_search_at < self.config.app.search_debounce_seconds:
            self.status_label.setText("Slow down a moment…")
            return
        self._last_search_at = now

        self._generation += 1
        self._set_searching(True)
        self.status_label.setText(f"Searching for “{query}”…")
        self.warning_label.hide()
        self._clear_results()

        task = SearchTask(self.aggregator, query, self._generation)
        task.signals.finished.connect(self._on_results)
        task.signals.failed.connect(self._on_failure)
        self._pool.start(task)

    @Slot(int, object)
    def _on_results(self, generation: int, outcome: SearchOutcome) -> None:
        if generation != self._generation:
            log.info("Discarding stale result set (generation %d).", generation)
            return
        self._set_searching(False)
        self._render(outcome)

    @Slot(int, str)
    def _on_failure(self, generation: int, message: str) -> None:
        if generation != self._generation:
            return
        self._set_searching(False)
        self.status_label.setText("Search failed.")
        self._show_warning(message)

    def _set_searching(self, searching: bool) -> None:
        self._searching = searching
        self.search_button.setEnabled(not searching)
        self.search_button.setText("Searching…" if searching else "Search")

    def _clear_results(self) -> None:
        for row in self._rows:
            self.results_layout.removeWidget(row)
            row.deleteLater()
        self._rows.clear()
        while self.results_layout.count() > 1:
            item = self.results_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _show_warning(self, text: str) -> None:
        self.warning_label.setText(text)
        self.warning_label.setVisible(bool(text))

    def _render(self, outcome: SearchOutcome) -> None:
        self._clear_results()
        self._update_compare_button()
        self._show_warning("   •   ".join(outcome.warnings))

        limit = self.config.app.max_results_displayed
        shown = outcome.results[:limit]

        if not shown:
            message = (
                "No results." if outcome.any_success
                else "No results — every source failed. See the warning above."
            )
            empty = QLabel(message, self.results_host)
            empty.setStyleSheet("color:#5f6368; padding:24px;")
            self.results_layout.insertWidget(0, empty)
            self.status_label.setText("Nothing found.")
            return

        stock = self._stock_provider()
        for index, result in enumerate(shown):
            row = ResultRow(
                result, self.palette_tokens, self._open_url,
                on_stock=self._check_stock if stock else None,
                on_details=self._load_details,
                parent=self.results_host,
            )
            row.copied.connect(self._on_copied)
            row.selection_changed.connect(self._update_compare_button)
            self.results_layout.insertWidget(index, row)
            self._rows.append(row)

        counts = ", ".join(
            f"{o.source}: {len(o.results)}" for o in outcome.provider_outcomes
        )
        more = f" (showing {limit})" if len(outcome.results) > limit else ""
        self.status_label.setText(
            f"{len(outcome.results)} results{more} in {outcome.elapsed_seconds:.1f}s  —  {counts}"
        )
        self.scroll.verticalScrollBar().setValue(0)

    @staticmethod
    @Slot(str)
    def _open_url(url: str) -> None:
        log.info("Opening result URL in browser.")
        webbrowser.open_new_tab(url)

    # ------------------------------------------------------------------ stock

    def _stock_provider(self):
        for provider in self.aggregator.providers:
            if provider.config.extra.get("inventory_url_template"):
                return provider
        return None

    # ------------------------------------------------------------------ details

    def _details_provider(self, result: MergedResult):
        """The provider that can supply cross references for this result.

        Only sources that both know how to parse a product page and actually
        contributed a hit to this row are eligible — there is no point fetching
        a cross-reference table from a supplier that never listed the part.
        """
        for provider in self.aggregator.providers:
            if not hasattr(provider, "fetch_details"):
                continue
            if not provider.config.extra.get("xref_headers"):
                continue
            for source, url in result.links:
                if source == provider.name:
                    return provider, url
        return None, None

    def _load_details(self, row: ResultRow) -> None:
        provider, url = self._details_provider(row.result)
        if provider is None:
            row.show_cross_references([])
            return
        task = DetailTask(provider, url, row)
        task.signals.finished.connect(self._on_details)
        self._pool.start(task)

    @Slot(object, object)
    def _on_details(self, row, refs) -> None:
        try:
            row.show_cross_references(list(refs))
        except RuntimeError:
            # The row was cleared by a newer search before the fetch returned.
            pass

    def _check_stock(self, row) -> None:
        """Branch availability for one expanded row.

        One part at a time, triggered by expanding a row. Fetching stock for
        every result of every search would multiply request volume against the
        supplier by the page size, for information nobody asked for.
        """
        provider = self._stock_provider()
        result = row.result
        if provider is None or not result.part_number:
            row.show_stock(None)
            return
        task = StockTask(provider, result.part_number, row)
        task.signals.finished.connect(self._on_stock)
        self._pool.start(task)

    @Slot(object, object)
    def _on_stock(self, row, info) -> None:
        try:
            row.show_stock(info)
        except RuntimeError:
            # The row was cleared by a newer search before the check returned.
            pass

    # ------------------------------------------------------------------ accounts

    # ----------------------------------------------------------------- compare

    def selected_results(self) -> list:
        return [row.result for row in self._rows if row.select_box.isChecked()]

    @Slot()
    def _update_compare_button(self) -> None:
        count = len(self.selected_results())
        self.compare_button.setText(
            "Compare results" if count < 2 else f"Compare {count} results"
        )

    @Slot()
    def open_compare(self) -> None:
        selected = self.selected_results()
        self.compare_panel.show_results(selected, self.palette_tokens)
        self.pages.setCurrentWidget(self.compare_panel)
        self.status_label.setText(
            "Select at least two results to compare." if len(selected) < 2
            else f"Comparing {len(selected)} results."
        )

    @Slot(str)
    def _on_copied(self, value: str) -> None:
        log.info("Copied a part number to the clipboard.")
        self.toast.show_message(f"Copied  {value}")

    @Slot()
    def open_options(self) -> None:
        self.pages.setCurrentWidget(self.options_panel)
        self.status_label.setText("Options.")

    @Slot()
    def open_credentials(self) -> None:
        self.open_options()
        self.options_panel.show_accounts()
        self.status_label.setText("Account setup.")

    @Slot()
    def _on_accounts_saved(self) -> None:
        # New credentials invalidate any saved session.
        for provider in self.aggregator.providers:
            provider.clear_session()
        self._show_results_page()
        self.status_label.setText("Accounts saved. Ready to search.")
        self.search_box.setFocus()

    @Slot()
    def _show_results_page(self) -> None:
        self.pages.setCurrentWidget(self.scroll)


    # ------------------------------------------------------------------ closing

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        if getattr(self, "toast", None) is not None and not self.toast.isHidden():
            self.toast._reposition()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        # Give an in-flight search a moment to finish so its store write is not
        # cut off mid-transaction. Daemon-style abandonment is fine after that.
        self._pool.waitForDone(1500)
        super().closeEvent(event)
        log.info("BetterSearch window closed.")


def run(
    config: Config,
    aggregator: Aggregator,
    credential_store: CredentialStore,
    icon_path: str | None = None,
) -> int:
    """Create the application, show the window, and run the event loop."""
    app = QApplication.instance() or QApplication([])
    app.setApplicationName("BetterSearch")
    if icon_path:
        app.setWindowIcon(QIcon(icon_path))

    window = BetterSearchWindow(config, aggregator, credential_store, icon_path)
    window.apply_theme()

    # Follow Windows live when the preference is "Match Windows". Available
    # from Qt 6.5; on older builds the theme is simply resolved at startup.
    hints = app.styleHints()
    if hasattr(hints, "colorSchemeChanged"):
        hints.colorSchemeChanged.connect(window._on_system_theme_changed)

    window.show()
    return app.exec()
