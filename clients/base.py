"""Shared HTTP plumbing for both platform clients.

Retries are deliberately limited to idempotent methods. Phase 2 will POST and
PUT real records into Emma and Veracross, and an automatic retry on a write that
actually succeeded but whose response was lost would create duplicate contacts.
Writes must handle their own retries with an idempotency key or a pre-check.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Union

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

USER_AGENT = "TheHill-EmmaVeracrossSync/0.2"

# Transient statuses worth retrying. 429 is included because both platforms rate
# limit, and Retry honors the Retry-After header they send back.
RETRY_STATUSES = (429, 500, 502, 503, 504)

Timeout = Union[float, "tuple[float, float]"]


class ApiError(RuntimeError):
    """A request to a platform API failed unrecoverably."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class AuthError(ApiError):
    """Credentials were rejected (401/403). Almost always a config problem."""


@dataclass
class CheckResult:
    """Outcome of one platform's connectivity check."""

    platform: str
    ok: bool
    summary: str
    notes: list[str] = field(default_factory=list)

    def render(self) -> str:
        status = "[ OK ]" if self.ok else "[FAIL]"
        lines = ["{0} {1}: {2}".format(status, self.platform, self.summary)]
        lines.extend("         " + note for note in self.notes)
        return "\n".join(lines)


def build_session(
    max_attempts: int = 5,
    backoff_factor: float = 1.0,
    user_agent: str = USER_AGENT,
) -> requests.Session:
    """Return a Session with bounded retries and sane defaults."""
    # max_attempts counts the first try; Retry counts only the retries.
    retries = max(0, max_attempts - 1)
    retry = Retry(
        total=retries,
        connect=retries,
        read=retries,
        status=retries,
        status_forcelist=RETRY_STATUSES,
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
        backoff_factor=backoff_factor,
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=10)

    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": user_agent, "Accept": "application/json"})
    return session


def _truncate(text: str, limit: int = 500) -> str:
    return text if len(text) <= limit else text[:limit] + "... (truncated)"


def log_rate_limit(response: requests.Response) -> None:
    """Log remaining rate-limit budget when the platform reports it."""
    remaining = response.headers.get("X-RateLimit-Remaining") or response.headers.get(
        "RateLimit-Remaining"
    )
    if remaining is None:
        return
    try:
        left = int(remaining)
    except ValueError:
        return
    if left <= 25:
        log.warning("Rate limit budget low: %s request(s) remaining", left)
    else:
        log.debug("Rate limit remaining: %s", left)


def request(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: Timeout,
    **kwargs: Any,
) -> requests.Response:
    """Perform a request, raising ApiError on transport failure or non-2xx."""
    try:
        response = session.request(method, url, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        raise ApiError("{0} {1} failed: {2}".format(method, url, exc)) from exc

    log_rate_limit(response)

    if response.status_code in (401, 403):
        raise AuthError(
            "{0} {1} returned {2} -- credentials rejected or scope missing".format(
                method, url, response.status_code
            ),
            status_code=response.status_code,
            body=_truncate(response.text),
        )

    if not response.ok:
        raise ApiError(
            "{0} {1} returned {2}: {3}".format(
                method, url, response.status_code, _truncate(response.text, 200)
            ),
            status_code=response.status_code,
            body=_truncate(response.text),
        )

    return response


def request_json(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: Timeout,
    **kwargs: Any,
) -> Any:
    """Perform a request and return parsed JSON."""
    response = request(session, method, url, timeout=timeout, **kwargs)

    if not response.content:
        return None

    try:
        return response.json()
    except ValueError as exc:
        raise ApiError(
            "{0} {1} returned non-JSON body: {2}".format(
                method, url, _truncate(response.text, 200)
            ),
            status_code=response.status_code,
            body=_truncate(response.text),
        ) from exc
