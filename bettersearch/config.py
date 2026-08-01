"""Configuration loading.

Design note — why so little is hardcoded
----------------------------------------
Both suppliers are login-gated dealer portals. Publishing their endpoint
paths, DOM selectors and login field names in a public repository would hand
out a map of two private systems, so **no site-specific value appears in
Python source**. Domains, URL templates, selectors, login field names and
provider labels all live in ``bettersearch.toml``, which is gitignored. The
repository ships ``config.example.toml`` with placeholder suppliers so the
architecture is legible without publishing either portal's internals.

The practical consequence: the provider classes are structural (one knows how
to parse HTML product tiles, the other how to lift JSON out of a script tag)
and everything specific is injected. That turned out to be a feature — adding
a third supplier on the same platform is a config block, not a new module.

Credentials are never in any config file. They live in the OS keyring; see
:mod:`bettersearch.credentials`.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - older interpreters
    import tomli as tomllib  # type: ignore[no-redef]

from pathlib import Path
from typing import Any

__all__ = [
    "AppConfig",
    "RankingConfig",
    "MergeConfig",
    "ProviderConfig",
    "Config",
    "ConfigError",
    "load_config",
    "app_data_dir",
    "config_search_paths",
]

CONFIG_FILENAME = "bettersearch.toml"
EXAMPLE_FILENAME = "config.example.toml"
APP_NAME = "BetterSearch"


class ConfigError(RuntimeError):
    """Raised when configuration is missing or structurally invalid."""


def _base_dir() -> Path:
    """Directory the app considers "next to the executable".

    Under PyInstaller ``sys.frozen`` is set and ``sys.executable`` is the exe,
    so config sits beside ``BetterSearch.exe``. Running from source it is the
    repository root (the parent of the ``bettersearch`` package).
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def app_data_dir() -> Path:
    """Per-user writable directory for logs, cookies and the SQLite store."""
    if os.name == "nt":
        root = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    path = root / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_search_paths() -> list[Path]:
    """Where ``bettersearch.toml`` is looked for, in priority order."""
    return [
        _base_dir() / CONFIG_FILENAME,
        app_data_dir() / CONFIG_FILENAME,
    ]


@dataclass
class AppConfig:
    """Network politeness and general runtime tunables."""

    user_agent: str = "BetterSearch/2.0 (internal tool)"
    request_timeout: float = 6.0
    inter_page_delay: float = 0.3
    max_requests_per_search: int = 5
    search_debounce_seconds: float = 1.0
    max_results_displayed: int = 50
    log_level: str = "INFO"
    log_max_bytes: int = 1_048_576
    log_backup_count: int = 3


@dataclass
class RankingConfig:
    """Weights and penalty coefficients for :mod:`bettersearch.ranking`.

    Every number the ranker uses lives here so the score can be retuned at the
    counter without a rebuild — edit the TOML, restart, search again.
    """

    weight_title_fuzz: float = 0.45
    weight_part_number: float = 0.30
    weight_token_coverage: float = 0.15
    weight_cross_source: float = 0.10

    # Final score = blend * (penalty_floor + penalty_span * coverage).
    # A result matching every meaningful query term keeps its full score; one
    # matching none keeps only `penalty_floor` of it.
    penalty_floor: float = 0.35
    penalty_span: float = 0.65

    # An exact part-number hit is dispositive: the identifier has already
    # answered the question, so the fuzzy signals are not allowed to demote it
    # out of the high-confidence band. Without this floor a correct part-number
    # search on a single supplier tops out around 54/100, because the title
    # fuzz between a bare part number and a prose product name is near zero.
    exact_part_confidence_floor: float = 90.0

    token_present_threshold: int = 85
    min_token_length: int = 3
    part_number_min_length: int = 4
    stop_words: tuple[str, ...] = (
        "the", "and", "for", "with", "from", "any", "all", "new", "kit", "set",
    )

    def weights(self) -> dict[str, float]:
        return {
            "title_fuzz": self.weight_title_fuzz,
            "part_number": self.weight_part_number,
            "token_coverage": self.weight_token_coverage,
            "cross_source": self.weight_cross_source,
        }


@dataclass
class MergeConfig:
    """Dedupe thresholds. Conservative by design: a wrong merge — showing two
    different parts as one — is worse at a parts counter than a duplicate row.
    """

    title_similarity_threshold: int = 92
    require_same_manufacturer: bool = True


@dataclass
class ProviderConfig:
    """Everything site-specific about one supplier, straight from TOML.

    ``extra`` carries the fields only one provider kind needs (selectors for
    the HTML provider, the JSON marker for the other) so this dataclass does
    not have to grow a union of every provider's options.
    """

    name: str
    kind: str  # "html_tiles" | "embedded_json"
    display_name: str
    credential_label: str
    enabled: bool = True
    base_url: str = ""
    # Per-provider timeout override. One supplier's search is markedly slower
    # than the other's on broad queries, and a single global timeout either
    # cuts the slow one off or makes the fast one's failures take too long to
    # surface. Falls back to AppConfig.request_timeout when unset.
    request_timeout: float | None = None
    search_url: str = ""
    search_params: dict[str, str] = field(default_factory=dict)
    query_param: str = "q"
    max_pages: int = 1
    page_param: str | None = None
    page_start: int = 0
    page_url_template: str | None = None
    page_params: dict[str, str] = field(default_factory=dict)
    page_size_param: str | None = None
    page_size_default: int = 12
    page_size_overfetch: int | None = None
    part_query_variant: bool = False

    # --- authentication ---
    login_page_url: str = ""
    login_post_url: str = ""
    login_user_field: str = ""
    login_password_field: str = ""
    login_extra_fields: dict[str, str] = field(default_factory=dict)
    login_csrf_field: str | None = None
    login_prompt_fields: dict[str, str] = field(default_factory=dict)
    logged_out_markers: list[str] = field(default_factory=list)
    logged_in_markers: list[str] = field(default_factory=list)
    challenge_markers: list[str] = field(default_factory=list)

    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Config:
    app: AppConfig
    ranking: RankingConfig
    merge: MergeConfig
    providers: list[ProviderConfig]
    source_path: Path | None = None

    def provider(self, name: str) -> ProviderConfig | None:
        for p in self.providers:
            if p.name == name:
                return p
        return None

    @property
    def enabled_providers(self) -> list[ProviderConfig]:
        return [p for p in self.providers if p.enabled]


def _apply(target: Any, data: dict[str, Any], *, alias: dict[str, str] | None = None) -> None:
    """Overlay TOML keys onto a dataclass instance, ignoring unknown keys.

    Unknown keys are tolerated rather than fatal so that a config written for a
    newer build does not stop an older exe from starting.
    """
    alias = alias or {}
    for key, value in data.items():
        attr = alias.get(key, key)
        if hasattr(target, attr):
            current = getattr(target, attr)
            if isinstance(current, tuple) and isinstance(value, list):
                value = tuple(value)
            setattr(target, attr, value)


def _build_provider(name: str, data: dict[str, Any]) -> ProviderConfig:
    known = {f for f in ProviderConfig.__dataclass_fields__ if f != "extra"}
    missing = [k for k in ("kind", "display_name", "search_url") if not data.get(k)]
    if missing:
        raise ConfigError(
            f"Provider [{name}] is missing required key(s): {', '.join(missing)}. "
            f"See {EXAMPLE_FILENAME}."
        )
    kwargs = {k: v for k, v in data.items() if k in known}
    kwargs.setdefault("name", name)
    kwargs.setdefault("credential_label", data.get("display_name", name))
    provider = ProviderConfig(**kwargs)
    provider.extra = {k: v for k, v in data.items() if k not in known}
    return provider


def load_config(path: str | Path | None = None) -> Config:
    """Load configuration, raising :class:`ConfigError` with actionable text.

    Generic tunables (weights, timeouts) have sane built-in defaults, so a
    minimal TOML only has to describe the providers. Provider blocks have no
    defaults on purpose — there is nothing sensible to guess, and silently
    guessing an endpoint is exactly the failure mode this codebase avoids.
    """
    candidates = [Path(path)] if path else config_search_paths()
    found = next((p for p in candidates if p.is_file()), None)
    if found is None:
        locations = "\n  ".join(str(p) for p in candidates)
        raise ConfigError(
            f"No {CONFIG_FILENAME} found. Looked in:\n  {locations}\n\n"
            f"Copy {EXAMPLE_FILENAME} to {CONFIG_FILENAME} and fill in the real "
            "endpoints for your suppliers."
        )

    try:
        with found.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{found} is not valid TOML: {exc}") from exc

    app = AppConfig()
    _apply(app, raw.get("app", {}))

    ranking = RankingConfig()
    ranking_raw = raw.get("ranking", {})
    _apply(ranking, {k: v for k, v in ranking_raw.items() if not isinstance(v, dict)})
    _apply(ranking, ranking_raw.get("weights", {}), alias={
        "title_fuzz": "weight_title_fuzz",
        "part_number": "weight_part_number",
        "token_coverage": "weight_token_coverage",
        "cross_source": "weight_cross_source",
    })
    _apply(ranking, ranking_raw.get("penalty", {}), alias={
        "floor": "penalty_floor",
        "span": "penalty_span",
    })

    merge = MergeConfig()
    _apply(merge, raw.get("merge", {}))

    providers_raw = raw.get("providers", {})
    if not providers_raw:
        raise ConfigError(
            f"{found} defines no [providers.*] blocks — there is nothing to search. "
            f"See {EXAMPLE_FILENAME}."
        )
    providers = [_build_provider(name, block) for name, block in providers_raw.items()]

    return Config(app=app, ranking=ranking, merge=merge, providers=providers, source_path=found)
