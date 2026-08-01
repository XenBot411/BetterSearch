"""Remembered branch state.

Two things are persisted, both non-secret and both purely conveniences:

* the branch the app last saw the account signed in at, so the window can show
  it immediately at startup instead of waiting on a network round trip;
* recently used branches, so someone covering another counter can switch back
  and forth in one click rather than searching each time.

The remembered current branch is a *cache*, never the source of truth. The
supplier's site owns that value, and the app re-reads it on startup and after
every switch. If the two disagree, the site wins — showing stock figures
labelled with the wrong branch is worse than showing none.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from .config import app_data_dir

log = logging.getLogger(__name__)

__all__ = [
    "BranchState",
    "load_branches",
    "remember_current",
    "should_confirm",
    "set_confirm",
]

BRANCH_FILE = "branches.json"
MAX_RECENT = 6


@dataclass
class BranchState:
    current: object | None = None
    recent: list = field(default_factory=list)
    confirm_switch: bool = True


def _path() -> Path:
    return app_data_dir() / BRANCH_FILE


def _to_branch(data: dict):
    from .providers.uri_provider import Branch

    return Branch(
        code=str(data.get("code", "")),
        name=str(data.get("name", "")),
        is_home=bool(data.get("is_home", False)),
    )


def _to_dict(branch) -> dict:
    return {"code": branch.code, "name": branch.name, "is_home": bool(branch.is_home)}


def _read() -> dict:
    try:
        return json.loads(_path().read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def _write(data: dict) -> None:
    try:
        _path().write_text(json.dumps(data, indent=2), "utf-8")
    except OSError as exc:  # pragma: no cover - disk/permissions
        log.warning("Could not save branch state: %s", exc)


def load_branches() -> BranchState:
    raw = _read()
    current = raw.get("current")
    return BranchState(
        current=_to_branch(current) if isinstance(current, dict) and current.get("code") else None,
        recent=[_to_branch(b) for b in raw.get("recent", [])
                if isinstance(b, dict) and b.get("code")],
        confirm_switch=bool(raw.get("confirm_switch", True)),
    )


def remember_current(branch) -> list:
    """Record the active branch and push it onto the recent list.

    Returns the updated recent list, with the active branch excluded — there is
    no point offering a one-click switch to where you already are.
    """
    raw = _read()
    recent = [b for b in raw.get("recent", [])
              if isinstance(b, dict) and b.get("code") != branch.code]
    recent.insert(0, _to_dict(branch))
    raw["recent"] = recent[:MAX_RECENT]
    raw["current"] = _to_dict(branch)
    _write(raw)
    return [_to_branch(b) for b in raw["recent"] if b.get("code") != branch.code]


def should_confirm() -> bool:
    return bool(_read().get("confirm_switch", True))


def set_confirm(value: bool) -> None:
    raw = _read()
    raw["confirm_switch"] = bool(value)
    _write(raw)
