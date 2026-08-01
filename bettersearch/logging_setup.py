"""Rotating file logging.

Logs exist for one reason: when a supplier changes its markup, the app starts
returning nothing and the log is the only way to tell "the site is down" from
"the parser broke" from "the session expired". Search timings and per-provider
counts go in at INFO; provider failures at WARNING.

Nothing sensitive is ever logged. No passwords, no cookie values, no session
tokens, no raw response bodies. The formatter below cannot enforce that on its
own, so it is a rule the call sites keep — see :mod:`bettersearch.credentials`
and :mod:`bettersearch.providers.base`.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import AppConfig, app_data_dir

__all__ = ["configure_logging", "log_path"]

LOG_FILENAME = "bettersearch.log"
_configured = False


def log_path() -> Path:
    return app_data_dir() / LOG_FILENAME


def configure_logging(app: AppConfig | None = None, console: bool = False) -> Path:
    """Install the rotating file handler. Safe to call more than once."""
    global _configured
    path = log_path()
    if _configured:
        return path

    app = app or AppConfig()
    root = logging.getLogger()
    root.setLevel(getattr(logging, app.log_level.upper(), logging.INFO))

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)-28s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        handler = RotatingFileHandler(
            path, maxBytes=app.log_max_bytes, backupCount=app.log_backup_count,
            encoding="utf-8",
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)
    except OSError:
        # A read-only or unwritable app-data directory must not stop the app
        # from starting; the console handler below still gives us something.
        console = True

    if console:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        root.addHandler(stream)

    # Third-party libraries are chatty at DEBUG and urllib3 will happily log
    # request URLs, which for these endpoints include the search terms.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)

    _configured = True
    return path
