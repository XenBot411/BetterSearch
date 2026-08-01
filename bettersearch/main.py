"""Application entry point — the target of the PyInstaller build.

Kept deliberately thin: wire things up, put a window on screen, and make sure a
failure early enough to have no window still tells the user something useful.
A windowed exe has no console, so a silent exit is indistinguishable from the
app not launching at all.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from . import __version__, build_app
from .config import ConfigError
from .logging_setup import configure_logging, log_path

log = logging.getLogger(__name__)

ICON_NAME = "icon2.ico"


def _icon_path() -> str | None:
    """Locate the window icon whether running frozen or from source."""
    roots = []
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle:
            roots.append(Path(bundle))
    roots.append(Path(__file__).resolve().parent.parent)
    for root in roots:
        candidate = root / ICON_NAME
        if candidate.is_file():
            return str(candidate)
    return None


def _fatal(title: str, message: str) -> int:
    """Report a startup failure through a dialog, since there is no console."""
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance() or QApplication([])
        QMessageBox.critical(None, title, message)
        del app
    except Exception:  # pragma: no cover - no display, or Qt itself is missing
        print(f"{title}: {message}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]

    try:
        config, aggregator, credential_store = build_app()
    except ConfigError as exc:
        configure_logging()
        log.error("Startup failed: %s", exc)
        return _fatal("BetterSearch — configuration problem", str(exc))
    except Exception as exc:  # noqa: BLE001
        configure_logging()
        log.exception("Startup failed.")
        return _fatal("BetterSearch — startup failed", f"{type(exc).__name__}: {exc}")

    configure_logging(config.app)
    log.info("BetterSearch %s starting. Config: %s", __version__, config.source_path)
    log.info("Log file: %s", log_path())

    try:
        from .gui import run
    except ImportError as exc:
        log.exception("Qt could not be imported.")
        return _fatal(
            "BetterSearch — Qt missing",
            f"The Qt GUI libraries could not be loaded: {exc}\n\n"
            "Install them with:  pip install PySide6",
        )

    code = run(config, aggregator, credential_store, _icon_path())
    log.info("BetterSearch exiting with code %s.", code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
