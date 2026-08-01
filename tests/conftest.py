"""Shared test fixtures.

The parser tests run against response bodies captured from the real sites. Those
captures are gitignored along with ``bettersearch.toml`` — they are pages from
login-gated dealer portals and do not belong in a public repository. Tests that
need them skip cleanly when they are absent, so a fresh clone still has a green
suite; the ranking tests, which are the interesting ones, need no fixtures at
all.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bettersearch.config import AppConfig, Config, MergeConfig, RankingConfig, load_config  # noqa: E402
from bettersearch.providers import build_provider  # noqa: E402


def fixture_text(name: str) -> str:
    path = FIXTURES / name
    if not path.is_file():
        pytest.skip(f"fixture {name} not present (gitignored capture)")
    return path.read_text(encoding="utf-8", errors="replace")


@pytest.fixture(scope="session")
def config() -> Config:
    path = ROOT / "bettersearch.toml"
    if not path.is_file():
        pytest.skip("bettersearch.toml not present (gitignored)")
    return load_config(path)


@pytest.fixture(scope="session")
def ranking_config() -> RankingConfig:
    """Defaults, deliberately independent of the local TOML.

    Ranking behaviour is a property of the code, not of one machine's tuning,
    so these tests pin the shipped defaults rather than whatever the counter
    machine happens to be running.
    """
    return RankingConfig()


@pytest.fixture(scope="session")
def merge_config() -> MergeConfig:
    return MergeConfig()


@pytest.fixture(scope="session")
def app_config() -> AppConfig:
    return AppConfig()


@pytest.fixture
def uri_provider(config, app_config):
    provider_config = config.provider("uri")
    if provider_config is None:
        pytest.skip("no [providers.uri] block configured")
    return build_provider(provider_config, app_config)


@pytest.fixture
def neuco_provider(config, app_config):
    provider_config = config.provider("neuco")
    if provider_config is None:
        pytest.skip("no [providers.neuco] block configured")
    return build_provider(provider_config, app_config)
