"""Provider abstraction: HTTP session handling, authentication, request budget.

Everything in here is site-agnostic. A concrete provider supplies only two
things: how to build the request URLs for a query, and how to turn a response
body into :class:`~bettersearch.models.SearchResult` objects.

Two invariants matter to the rest of the app:

1. **Providers never raise into the aggregator.** Network errors, parse errors
   and auth failures all come back as a :class:`ProviderOutcome` with an empty
   result list and an ``error`` string. One supplier being down degrades the
   search; it never breaks it.
2. **The tool maintains its own sessions, exclusively.** It logs in with the
   user's stored credentials and persists its own cookie jar. It does not read
   the browser's cookie store — Chrome's App-Bound Encryption exists to stop
   exactly that, and code that tries pattern-matches to credential-stealing
   malware as far as endpoint security is concerned.
"""

from __future__ import annotations

import http.cookiejar
import logging
import os
import time
from abc import ABC, abstractmethod
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from ..config import AppConfig, ProviderConfig, app_data_dir
from ..credentials import CredentialStore, Credentials
from ..models import ProviderOutcome, SearchResult

log = logging.getLogger(__name__)

__all__ = [
    "SearchProvider",
    "RequestBudget",
    "BudgetExhausted",
    "AuthError",
    "AuthChallenge",
    "MissingCredentials",
]


class BudgetExhausted(RuntimeError):
    """Raised internally when a search hits its per-search request cap."""


class AuthError(RuntimeError):
    """Login failed, or the session could not be re-established."""


class AuthChallenge(AuthError):
    """The login page presented a CAPTCHA or an external identity provider.

    Automating past either is out of scope by design: a CAPTCHA is an explicit
    request not to automate, and an SSO redirect means the credentials are not
    the portal's to check. Both stop the run with a message telling the user to
    log in manually.
    """


class MissingCredentials(AuthError):
    """No credentials are stored for this provider yet."""


class RequestBudget:
    """Hard cap on HTTP requests per user search, shared across providers.

    Login round-trips count. The point is that one Enter press can never turn
    into an unbounded number of hits on a supplier's site, however the
    pagination or retry logic behaves.
    """

    def __init__(self, limit: int) -> None:
        self.limit = max(1, int(limit))
        self.used = 0

    def spend(self, n: int = 1) -> None:
        if self.used + n > self.limit:
            raise BudgetExhausted(f"request budget of {self.limit} exhausted")
        self.used += n

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)


class SearchProvider(ABC):
    """Base class for a single supplier's search integration."""

    def __init__(
        self,
        config: ProviderConfig,
        app: AppConfig,
        store: CredentialStore | None = None,
        cookie_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.app = app
        self.credential_store = store or CredentialStore()
        self._cookie_dir = cookie_dir or app_data_dir()
        self._session: requests.Session | None = None
        self._logged_in = False

    # ------------------------------------------------------------------ identity

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def display_name(self) -> str:
        return self.config.display_name

    @property
    def timeout(self) -> float:
        """Per-request timeout, provider override taking precedence.

        One supplier's search is much slower on broad queries than the other's.
        A single global value either cuts the slow one off mid-search or makes
        the fast one's failures take too long to surface.
        """
        return self.config.request_timeout or self.app.request_timeout

    # ------------------------------------------------------------------ session

    @property
    def cookie_path(self) -> Path:
        return self._cookie_dir / f"{self.name}.cookies"

    @property
    def session(self) -> requests.Session:
        """Lazily built session. No network happens here — startup stays instant."""
        if self._session is None:
            s = requests.Session()
            s.headers.update({
                "User-Agent": self.app.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            })
            self._session = s
            self._load_cookies(s)
        return self._session

    def _load_cookies(self, session: requests.Session) -> None:
        """Restore a previously saved jar so the tool logs in rarely, not hourly."""
        path = self.cookie_path
        if not path.is_file():
            return
        jar = http.cookiejar.LWPCookieJar(str(path))
        try:
            jar.load(ignore_discard=True, ignore_expires=False)
        except Exception as exc:
            log.info("Could not load saved session for %s (%s); will log in fresh.",
                     self.name, type(exc).__name__)
            return
        for cookie in jar:
            session.cookies.set_cookie(cookie)
        log.info("Restored %d saved cookies for %s.", len(jar), self.name)

    def _save_cookies(self) -> None:
        """Persist the jar. Cookie *values* are never logged."""
        if self._session is None:
            return
        jar = http.cookiejar.LWPCookieJar(str(self.cookie_path))
        for cookie in self._session.cookies:
            jar.set_cookie(cookie)
        try:
            jar.save(ignore_discard=True, ignore_expires=False)
            if os.name != "nt":
                os.chmod(self.cookie_path, 0o600)
        except Exception as exc:
            log.warning("Could not save session for %s: %s", self.name, type(exc).__name__)

    def clear_session(self) -> None:
        self._logged_in = False
        if self._session is not None:
            self._session.cookies.clear()
        try:
            self.cookie_path.unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------------ auth

    def _credentials(self) -> Credentials:
        creds = self.credential_store.get(self.name)
        if creds is None:
            raise MissingCredentials(
                f"No stored credentials for {self.display_name} "
                f"({self.config.credential_label}). Open Settings to add them."
            )
        return creds

    def _detect_challenge(self, html: str) -> None:
        """Stop rather than guess when the login page escalates.

        ``challenge_markers`` in config lists the strings that mean "this login
        is not a plain form POST any more" — a CAPTCHA widget, an identity
        provider's domain. If one shows up, the honest move is to tell the user
        to log in through their browser, not to attempt a workaround.
        """
        for marker in self.config.challenge_markers:
            if marker and marker in html:
                raise AuthChallenge(
                    f"{self.display_name} presented an additional login challenge "
                    "(CAPTCHA or single sign-on). Automated login is disabled for "
                    "safety — sign in through your browser, then try again."
                )

    def is_logged_out_response(self, text: str) -> bool:
        """True when a response is a login page rather than the content asked for.

        Only ``logged_out_markers`` are consulted. ``logged_in_markers`` are
        deliberately *not* used here: several endpoints return HTML fragments
        that legitimately contain neither marker, and treating "no logged-in
        marker" as expiry would send the provider into a pointless re-login on
        every search.
        """
        if not text:
            return False
        return any(m and m in text for m in self.config.logged_out_markers)

    def login(self, budget: RequestBudget) -> None:
        """Authenticate and persist the resulting session.

        Flow, as captured from the real login in Phase 0b: fetch the login page
        (establishes the session cookie and, on one portal, a per-session CSRF
        token), post the form, then verify the response actually looks logged
        in rather than trusting a 200.
        """
        cfg = self.config
        if not cfg.login_post_url:
            self._logged_in = True
            return

        creds = self._credentials()
        session = self.session
        payload: dict[str, str] = {}

        if cfg.login_page_url:
            budget.spend()
            page = session.get(cfg.login_page_url, timeout=self.timeout)
            page.raise_for_status()
            self._detect_challenge(page.text)
            if cfg.login_csrf_field:
                token = self._extract_hidden_field(page.text, cfg.login_csrf_field)
                if token is None:
                    raise AuthError(
                        f"{self.display_name}: could not find the '{cfg.login_csrf_field}' "
                        "token on the login page — the site's login form has probably "
                        "changed and the provider needs updating."
                    )
                payload[cfg.login_csrf_field] = token

        payload.update(cfg.login_extra_fields)
        payload[cfg.login_user_field] = creds.username
        payload[cfg.login_password_field] = creds.password
        # Non-secret companion fields the form requires (e.g. a display name).
        for form_field, cred_key in cfg.login_prompt_fields.items():
            value = creds.field(cred_key)
            if value:
                payload[form_field] = value

        budget.spend()
        log.info("Logging in to %s as configured user.", self.display_name)
        resp = session.post(
            cfg.login_post_url,
            data=payload,
            timeout=self.timeout,
            headers={"Referer": cfg.login_page_url or cfg.base_url},
            allow_redirects=True,
        )
        # Drop every reference to the plaintext password as soon as it is sent.
        payload.clear()
        del creds

        if resp.status_code >= 400:
            raise AuthError(
                f"{self.display_name} rejected the login request (HTTP {resp.status_code})."
            )
        if not self._login_succeeded(resp.text):
            raise AuthError(
                f"Could not sign in to {self.display_name} — check the stored "
                f"credentials for '{cfg.credential_label}'."
            )

        self._logged_in = True
        self._save_cookies()
        log.info("Signed in to %s.", self.display_name)

    def _login_succeeded(self, text: str) -> bool:
        if self.config.logged_in_markers:
            return any(m and m in text for m in self.config.logged_in_markers)
        return not self.is_logged_out_response(text)

    @staticmethod
    def _extract_hidden_field(html: str, field_name: str) -> str | None:
        soup = BeautifulSoup(html, "lxml")
        tag = soup.find("input", attrs={"name": field_name})
        if tag is None:
            return None
        value = tag.get("value")
        return value if value else None

    # ------------------------------------------------------------------ fetching

    def fetch(
        self,
        url: str,
        budget: RequestBudget,
        params: dict[str, str] | None = None,
        *,
        allow_relogin: bool = True,
    ) -> requests.Response:
        """GET a URL, re-authenticating exactly once if the session has expired.

        "Exactly once" is the whole contract: an expired cookie should be
        invisible to the user, but a wrong password must not turn into a login
        loop against the supplier's site.
        """
        budget.spend()
        resp = self.session.get(url, params=params, timeout=self.timeout)
        resp.raise_for_status()

        if allow_relogin and self.is_logged_out_response(resp.text):
            log.info("%s session expired; re-authenticating.", self.display_name)
            self._logged_in = False
            self.login(budget)
            budget.spend()
            resp = self.session.get(url, params=params, timeout=self.timeout)
            resp.raise_for_status()
            if self.is_logged_out_response(resp.text):
                raise AuthError(
                    f"Session expired for {self.display_name} — check stored credentials."
                )
        self._save_cookies()
        return resp

    def ensure_logged_in(self, budget: RequestBudget) -> None:
        """Log in only when there is no usable saved session."""
        if self._logged_in or not self.config.login_post_url:
            return
        if self.cookie_path.is_file() and len(self.session.cookies) > 0:
            # Assume the restored jar is good; ``fetch`` will detect otherwise
            # and re-authenticate on the first real request.
            self._logged_in = True
            return
        self.login(budget)

    # ------------------------------------------------------------------ search

    def search(self, query: str, budget: RequestBudget | None = None) -> ProviderOutcome:
        """Run a search, converting every failure into a reportable outcome."""
        budget = budget or RequestBudget(self.app.max_requests_per_search)
        outcome = ProviderOutcome(source=self.name)
        started = time.monotonic()
        try:
            self.ensure_logged_in(budget)
            outcome.results = self._search(query, budget)
        except MissingCredentials as exc:
            outcome.error, outcome.error_kind = str(exc), "auth"
            log.warning("%s: %s", self.name, exc)
        except AuthChallenge as exc:
            outcome.error, outcome.error_kind = str(exc), "auth"
            log.warning("%s: login challenge detected.", self.name)
        except AuthError as exc:
            outcome.error, outcome.error_kind = str(exc), "auth"
            log.warning("%s: authentication failed.", self.name)
        except BudgetExhausted:
            # Not an error the user needs to see if we already have results.
            log.info("%s: request budget exhausted; returning partial results.", self.name)
        except requests.Timeout:
            outcome.error, outcome.error_kind = (
                f"{self.display_name} timed out after {self.timeout:.0f}s. "
                "Try a narrower query, or raise request_timeout in bettersearch.toml.",
                "network")
            log.warning("%s: request timed out.", self.name)
        except requests.RequestException as exc:
            outcome.error, outcome.error_kind = (
                f"{self.display_name} unavailable ({type(exc).__name__}).", "network")
            log.warning("%s: network failure: %s", self.name, type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 - parse errors must not escape
            outcome.error, outcome.error_kind = (
                f"{self.display_name} returned something this build could not parse. "
                "The site's markup may have changed.", "parse")
            log.exception("%s: parse failure: %s", self.name, exc)
        finally:
            outcome.requests_made = budget.used
            outcome.elapsed_seconds = time.monotonic() - started
        return outcome

    @abstractmethod
    def _search(self, query: str, budget: RequestBudget) -> list[SearchResult]:
        """Provider-specific search. May raise; :meth:`search` contains the fallout."""

    @abstractmethod
    def parse(self, body: str) -> list[SearchResult]:
        """Turn one response body into results.

        Kept separate from any I/O so the parser tests can run it directly
        against the saved Phase 0 fixtures. When a site changes its markup,
        this function plus a fresh fixture is the entire repair loop.
        """

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def dedupe(results: list[SearchResult]) -> list[SearchResult]:
        """Collapse a candidate pool by URL/part number, preserving order."""
        seen: set[str] = set()
        out: list[SearchResult] = []
        for r in results:
            key = r.merge_key()
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
        return out

    def polite_pause(self) -> None:
        if self.app.inter_page_delay > 0:
            time.sleep(self.app.inter_page_delay)
