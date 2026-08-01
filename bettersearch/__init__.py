"""BetterSearch — federated parts search across two supplier catalogs.

Public surface is deliberately small: :func:`build_app` wires configuration,
credentials, providers and the result store into an
:class:`~bettersearch.aggregator.Aggregator`, and everything else — the GUI,
the CLI, the tests — works through that.
"""

from __future__ import annotations

from .aggregator import Aggregator, SearchOutcome
from .config import Config, ConfigError, load_config
from .credentials import CredentialStore
from .models import MergedResult, SearchResult
from .providers import build_providers
from .store import ResultStore

__version__ = "2.0.0"

__all__ = [
    "__version__",
    "Aggregator",
    "SearchOutcome",
    "Config",
    "ConfigError",
    "CredentialStore",
    "MergedResult",
    "ResultStore",
    "SearchResult",
    "build_app",
    "load_config",
]


def build_app(config_path=None, *, enable_store: bool = True):
    """Wire the application together.

    Returns ``(config, aggregator, credential_store)``. No network happens
    here — providers build their sessions lazily — so both the GUI and the CLI
    can call this at startup and stay instant.
    """
    config = load_config(config_path)
    credential_store = CredentialStore()
    providers = build_providers(config, credential_store)
    store = ResultStore() if enable_store else None
    aggregator = Aggregator(config, providers, store=store)
    return config, aggregator, credential_store
