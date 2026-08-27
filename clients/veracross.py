"""Veracross API v3 client.

OAuth 2.0 client credentials. Tokens last an hour and cannot be refreshed, so
expiry means a fresh client-credentials request; the token is cached for its
stated lifetime rather than re-minted per page.

Two API behaviours drive the design here:

* Pagination goes in the X-Page-Number / X-Page-Size request headers. Unknown
  query parameters are rejected outright with a 400, so `page` and `page_size`
  must never appear in a population's `params` (config.py rejects them early).
* Responses wrap records in a "data" key alongside a "value_lists" block that
  maps coded integers to their labels. Fields like enrollment_status come back
  as bare codes, so value_lists is captured and carried alongside the records.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Tuple

import requests

from clients.base import (
    ApiError,
    AuthError,
    CheckResult,
    build_session,
    request_json,
)
from config import OptionsConfig, PopulationConfig, VeracrossConfig

log = logging.getLogger(__name__)

PAGE_NUMBER_HEADER = "X-Page-Number"
PAGE_SIZE_HEADER = "X-Page-Size"

RECORD_KEY = "data"
VALUE_LISTS_KEY = "value_lists"

# Refresh this far before actual expiry, so a long page loop never sends a
# token that expires mid-flight.
TOKEN_EXPIRY_SKEW_SECONDS = 60.0


@dataclass
class FetchResult:
    """Everything one population pull produced."""

    population: str
    endpoint: str
    records: List[Dict[str, Any]] = field(default_factory=list)
    value_lists: Dict[str, Any] = field(default_factory=dict)
    pages: int = 0
    truncated: bool = False
    """True if the max_pages ceiling stopped paging before the data ran out."""

    @property
    def count(self) -> int:
        return len(self.records)


def extract_records(payload: Any) -> List[Dict[str, Any]]:
    """Pull the record list out of the response envelope."""
    if isinstance(payload, dict):
        value = payload.get(RECORD_KEY)
        if isinstance(value, list):
            return [r for r in value if isinstance(r, dict)]
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    return []


def extract_value_lists(payload: Any) -> Dict[str, Any]:
    """Pull the code-to-label maps out of the response envelope."""
    if isinstance(payload, dict):
        value = payload.get(VALUE_LISTS_KEY)
        if isinstance(value, dict):
            return value
    return {}


class VeracrossClient:
    def __init__(
        self,
        config: VeracrossConfig,
        options: OptionsConfig,
        session: requests.Session | None = None,
    ) -> None:
        self.config = config
        self.options = options
        self.session = session or build_session(
            max_attempts=options.max_attempts,
            backoff_factor=options.backoff_base_seconds,
        )
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._granted_scopes: Tuple[str, ...] = ()

    # ------------------------------------------------------------------ auth --

    @property
    def granted_scopes(self) -> Tuple[str, ...]:
        """Scopes the last token grant actually returned."""
        return self._granted_scopes

    def token(self) -> str:
        """Return a valid access token, minting or refreshing as needed."""
        if self._token and time.monotonic() < self._token_expires_at:
            return self._token

        log.info(
            "Requesting Veracross access token for school route '%s'",
            self.config.school_route,
        )
        # POST is excluded from the session's automatic retries, so this gets
        # one shot -- correct for a token mint we do not want duplicated.
        payload = request_json(
            self.session,
            "POST",
            self.config.token_endpoint,
            timeout=self.options.request_timeout,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "client_credentials",
                "client_id": self.config.client_id,
                "client_secret": self.config.client_secret,
                "scope": " ".join(self.config.scopes),
            },
        )

        if not isinstance(payload, dict) or not payload.get("access_token"):
            raise ApiError("Veracross token response did not contain an access_token")

        expires_in = float(payload.get("expires_in") or 3600)
        self._token = str(payload["access_token"])
        self._token_expires_at = time.monotonic() + max(
            0.0, expires_in - TOKEN_EXPIRY_SKEW_SECONDS
        )
        self._granted_scopes = tuple(str(payload.get("scope") or "").split())

        log.info(
            "Veracross token acquired (expires in %ds, %d scope(s) granted)",
            int(expires_in),
            len(self._granted_scopes),
        )
        return self._token

    def _headers(self, page: int | None = None, page_size: int | None = None):
        headers = {"Authorization": "Bearer {0}".format(self.token())}
        if page is not None:
            headers[PAGE_NUMBER_HEADER] = str(page)
        if page_size is not None:
            headers[PAGE_SIZE_HEADER] = str(page_size)
        return headers

    # ------------------------------------------------------------------ read --

    def get(
        self,
        endpoint: str,
        params: Dict[str, Any] | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> Any:
        """GET one page of a data endpoint and return the parsed envelope."""
        url = "{0}/{1}".format(self.config.data_base, endpoint.lstrip("/"))
        return request_json(
            self.session,
            "GET",
            url,
            timeout=self.options.request_timeout,
            headers=self._headers(page, page_size),
            params=params or {},
        )

    def iter_pages(self, population: PopulationConfig) -> Iterator[Tuple[int, Any]]:
        """Yield (page_number, payload) for a population until the data runs out.

        Stops at the population's max_pages ceiling. Hitting it is logged as an
        error rather than passing silently, because a truncated pull looks
        exactly like a smaller population.
        """
        page = 1
        seen = 0
        while page <= population.max_pages:
            payload = self.get(
                population.endpoint,
                population.params,
                page=page,
                page_size=population.page_size,
            )
            records = extract_records(payload)
            seen += len(records)
            log.info(
                "Veracross %s page %d: %d record(s) (%d so far)",
                population.endpoint,
                page,
                len(records),
                seen,
            )
            yield page, payload

            if not records or len(records) < population.page_size:
                return
            page += 1

        log.error(
            "Stopped paginating Veracross %s at the %d-page ceiling (%d records). "
            "This is a truncated pull -- raise max_pages for the '%s' population "
            "or narrow it with params.",
            population.endpoint,
            population.max_pages,
            seen,
            population.name,
        )

    def fetch(self, population: PopulationConfig) -> FetchResult:
        """Pull a full population into memory, with its value_lists."""
        result = FetchResult(population=population.name, endpoint=population.endpoint)
        last_page = 0

        for page, payload in self.iter_pages(population):
            last_page = page
            result.records.extend(extract_records(payload))
            # value_lists repeat on every page; the last one wins, and they are
            # identical in practice.
            value_lists = extract_value_lists(payload)
            if value_lists:
                result.value_lists = value_lists

        result.pages = last_page
        result.truncated = last_page >= population.max_pages
        return result

    def iter_records(self, population: PopulationConfig) -> Iterator[Dict[str, Any]]:
        """Stream records without holding the whole population in memory."""
        for _page, payload in self.iter_pages(population):
            for record in extract_records(payload):
                yield record

    # ----------------------------------------------------------------- check --

    def check_connection(self) -> CheckResult:
        """Verify auth, reconcile scopes, and probe each enabled population."""
        notes: List[str] = []

        try:
            self.token()
        except AuthError as exc:
            return CheckResult(
                "Veracross",
                False,
                "authentication failed -- check veracross.client_id / client_secret",
                [str(exc)],
            )
        except ApiError as exc:
            return CheckResult(
                "Veracross", False, "could not obtain a token", [str(exc)]
            )

        requested = set(self.config.scopes)
        granted = set(self._granted_scopes)

        notes.append("Token endpoint: {0}".format(self.config.token_endpoint))
        notes.append("API base:       {0}".format(self.config.data_base))
        if granted:
            notes.append("Scopes granted: {0}".format(", ".join(sorted(granted))))

        missing = sorted(requested - granted)
        if missing:
            notes.append(
                "Scopes REQUESTED BUT NOT GRANTED: {0} -- enable them on the "
                "Veracross OAuth application".format(", ".join(missing))
            )

        # Probe each population with a one-record page. Cheap, and it proves the
        # endpoint path and scope work together rather than just parsing.
        failures: List[str] = []
        populations = self.config.enabled_populations
        for pop in populations:
            try:
                payload = self.get(pop.endpoint, pop.params, page=1, page_size=1)
                records = extract_records(payload)
                value_lists = extract_value_lists(payload)
                detail = (
                    "{0} field(s) on first record".format(len(records[0]))
                    if records
                    else "reachable, no records returned"
                )
                if value_lists:
                    detail += ", {0} value list(s)".format(len(value_lists))
                notes.append(
                    "GET /{0} ({1}): OK -- {2}".format(pop.endpoint, pop.name, detail)
                )
            except ApiError as exc:
                failures.append(pop.name)
                notes.append(
                    "GET /{0} ({1}): FAILED -- {2}".format(pop.endpoint, pop.name, exc)
                )

        if failures:
            return CheckResult(
                "Veracross",
                False,
                "authenticated, but {0} of {1} population(s) unreachable: {2}".format(
                    len(failures), len(populations), ", ".join(failures)
                ),
                notes,
            )

        if missing:
            return CheckResult(
                "Veracross",
                False,
                "authenticated, but not all requested scopes were granted",
                notes,
            )

        return CheckResult(
            "Veracross",
            True,
            "authenticated, {0} population(s) reachable".format(len(populations)),
            notes,
        )
