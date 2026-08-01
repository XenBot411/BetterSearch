"""Credential storage.

Rules this module exists to enforce:

* Passwords go to the OS keyring (Windows Credential Manager via ``keyring``)
  and nowhere else. Never a config file, never the SQLite store, never a log
  line, never source.
* Non-secret companions to a password — the login ID, and the display name one
  portal's form wants alongside it — are ordinary settings and live in a small
  JSON file in the app-data directory. They are separated from the password so
  the app can show "logged in as X" and pre-fill the dialog without touching
  the keyring.
* Nothing in here ever returns a password into a log, an exception message or
  a ``repr``. :class:`Credentials` overrides ``__repr__`` for that reason.

The user types their password into the running application's first-run dialog,
once. It is never requested anywhere else.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from .config import APP_NAME, app_data_dir

log = logging.getLogger(__name__)

__all__ = ["Credentials", "CredentialStore", "KeyringUnavailable"]

SETTINGS_FILENAME = "accounts.json"


class KeyringUnavailable(RuntimeError):
    """Raised when no OS keyring backend is usable on this machine."""


@dataclass
class Credentials:
    """One provider's login. ``extra`` holds non-secret companion fields."""

    username: str
    password: str
    extra: dict[str, str] | None = None

    def __repr__(self) -> str:  # pragma: no cover - trivial, but load-bearing
        # Deliberate: a stray repr() in a log line or traceback must not leak
        # the password.
        return f"Credentials(username={self.username!r}, password=<hidden>)"

    def field(self, key: str, default: str = "") -> str:
        return (self.extra or {}).get(key, default)


class CredentialStore:
    """Keyring-backed credential storage, one entry per provider.

    Service names are namespaced per provider so the two accounts stay
    visibly distinct in Windows Credential Manager — the URI entry is a
    personal login, the Neuco entry a shared branch login, and mixing them up
    would be an easy and annoying mistake to make.
    """

    def __init__(self, settings_path: Path | None = None) -> None:
        self._settings_path = settings_path or (app_data_dir() / SETTINGS_FILENAME)
        self._settings_cache: dict[str, dict[str, str]] | None = None

    # ------------------------------------------------------------------ keyring

    @staticmethod
    def service_name(provider_name: str) -> str:
        return f"{APP_NAME}:{provider_name}"

    @staticmethod
    def _keyring():
        try:
            import keyring
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise KeyringUnavailable(
                "The 'keyring' package is not installed, so credentials cannot be "
                "stored securely. Install it with: pip install keyring"
            ) from exc
        return keyring

    def available(self) -> bool:
        """True when a real keyring backend is present and usable."""
        try:
            keyring = self._keyring()
            from keyring.backends.fail import Keyring as FailKeyring

            return not isinstance(keyring.get_keyring(), FailKeyring)
        except Exception:  # pragma: no cover - environment dependent
            return False

    # ------------------------------------------------------------------ settings

    def _load_settings(self) -> dict[str, dict[str, str]]:
        if self._settings_cache is None:
            try:
                self._settings_cache = json.loads(self._settings_path.read_text("utf-8"))
            except (OSError, ValueError):
                self._settings_cache = {}
        return self._settings_cache

    def _save_settings(self, data: dict[str, dict[str, str]]) -> None:
        self._settings_cache = data
        try:
            self._settings_path.parent.mkdir(parents=True, exist_ok=True)
            self._settings_path.write_text(json.dumps(data, indent=2), "utf-8")
        except OSError as exc:  # pragma: no cover - disk/permissions
            log.warning("Could not write account settings: %s", exc)

    # ------------------------------------------------------------------ API

    def has_credentials(self, provider_name: str) -> bool:
        entry = self._load_settings().get(provider_name) or {}
        return bool(entry.get("username"))

    def get(self, provider_name: str) -> Credentials | None:
        """Return stored credentials, or ``None`` if the provider is unconfigured."""
        entry = self._load_settings().get(provider_name) or {}
        username = entry.get("username")
        if not username:
            return None
        try:
            password = self._keyring().get_password(self.service_name(provider_name), username)
        except KeyringUnavailable:
            raise
        except Exception as exc:  # pragma: no cover - environment dependent
            log.warning("Keyring lookup failed for %s: %s", provider_name, type(exc).__name__)
            return None
        if password is None:
            log.warning(
                "Account for %s is configured but no password is stored in the keyring.",
                provider_name,
            )
            return None
        extra = {k: v for k, v in entry.items() if k != "username"}
        return Credentials(username=username, password=password, extra=extra)

    def set(self, provider_name: str, credentials: Credentials) -> None:
        """Persist a credential set. The password goes only to the keyring."""
        keyring = self._keyring()
        keyring.set_password(
            self.service_name(provider_name), credentials.username, credentials.password
        )
        settings = dict(self._load_settings())
        entry = {"username": credentials.username}
        entry.update(credentials.extra or {})
        settings[provider_name] = entry
        self._save_settings(settings)
        log.info("Stored credentials for %s (password held in OS keyring).", provider_name)

    def delete(self, provider_name: str) -> None:
        entry = self._load_settings().get(provider_name) or {}
        username = entry.get("username")
        if username:
            try:
                self._keyring().delete_password(self.service_name(provider_name), username)
            except Exception as exc:  # pragma: no cover - environment dependent
                log.warning("Could not delete keyring entry for %s: %s", provider_name, type(exc).__name__)
        settings = dict(self._load_settings())
        settings.pop(provider_name, None)
        self._save_settings(settings)
