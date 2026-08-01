"""Provider registry.

Providers are selected by the ``kind`` key in their config block, not by their
module name. That indirection is what lets a third supplier on the same
e-commerce platform be added as a config block with no new code, and what lets
v3's local-index provider drop in behind the same interface.
"""

from __future__ import annotations

from ..config import AppConfig, Config, ProviderConfig
from ..credentials import CredentialStore
from .base import (
    AuthChallenge,
    AuthError,
    BudgetExhausted,
    MissingCredentials,
    RequestBudget,
    SearchProvider,
)
from .neuco_provider import NeucoProvider
from .uri_provider import UriProvider

__all__ = [
    "SearchProvider",
    "UriProvider",
    "NeucoProvider",
    "RequestBudget",
    "AuthError",
    "AuthChallenge",
    "MissingCredentials",
    "BudgetExhausted",
    "PROVIDER_KINDS",
    "build_provider",
    "build_providers",
]

PROVIDER_KINDS: dict[str, type[SearchProvider]] = {
    UriProvider.kind: UriProvider,
    NeucoProvider.kind: NeucoProvider,
}


def build_provider(
    provider_config: ProviderConfig,
    app: AppConfig,
    store: CredentialStore | None = None,
) -> SearchProvider:
    try:
        cls = PROVIDER_KINDS[provider_config.kind]
    except KeyError:
        raise ValueError(
            f"Unknown provider kind {provider_config.kind!r} for [{provider_config.name}]. "
            f"Known kinds: {', '.join(sorted(PROVIDER_KINDS))}"
        ) from None
    return cls(provider_config, app, store)


def build_providers(
    config: Config, store: CredentialStore | None = None
) -> list[SearchProvider]:
    store = store or CredentialStore()
    return [build_provider(pc, config.app, store) for pc in config.enabled_providers]
