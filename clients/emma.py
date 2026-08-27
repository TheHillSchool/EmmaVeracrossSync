"""Emma API v1 client.

Auth is HTTP Basic: public key as username, private key as password, against
`https://api.e2ma.net/<account_id>/...`.

Emma pages with `start` and `end` query parameters rather than page numbers, and
caps a page at 500 records. Collection endpoints also accept `count=true`, which
returns just an integer -- ideal for a cheap connectivity probe that pulls no
personal data.

Note: the vendored `EmmaPython/` wrapper elsewhere in PycharmProjects targets
this same API but is Python 2 only and unmaintained since ~2014. This module
replaces it; that directory is reference material only.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Iterator, List, Sequence

import requests

from clients.base import (
    ApiError,
    AuthError,
    CheckResult,
    build_session,
    request_json,
)
from config import EmmaConfig, OptionsConfig

log = logging.getLogger(__name__)

EMMA_MAX_PAGE_SIZE = 500


class EmmaClient:
    def __init__(
        self,
        config: EmmaConfig,
        options: OptionsConfig,
        session: requests.Session | None = None,
    ) -> None:
        self.config = config
        self.options = options
        self.session = session or build_session(
            max_attempts=options.max_attempts,
            backoff_factor=options.backoff_base_seconds,
        )
        self.session.auth = (config.public_key, config.private_key)

    # ------------------------------------------------------------------ read --

    def _url(self, path: str) -> str:
        return "{0}/{1}".format(self.config.account_base, path.lstrip("/"))

    def get(self, path: str, params: Dict[str, Any] | None = None) -> Any:
        return request_json(
            self.session,
            "GET",
            self._url(path),
            timeout=self.options.request_timeout,
            params=params,
        )

    def count(self, path: str) -> int:
        """Return the size of a collection without fetching its records."""
        result = self.get(path, params={"count": "true"})
        if isinstance(result, bool):
            raise ApiError("Unexpected count response for /{0}: {1!r}".format(path, result))
        if isinstance(result, int):
            return result
        if isinstance(result, dict) and "count" in result:
            return int(result["count"])
        if isinstance(result, list):
            return len(result)
        raise ApiError("Unexpected count response for /{0}: {1!r}".format(path, result))

    def iter_records(
        self,
        path: str,
        params: Dict[str, Any] | None = None,
        page_size: int | None = None,
    ) -> Iterator[Dict[str, Any]]:
        """Yield every record in a collection using Emma's start/end paging."""
        size = min(page_size or self.config.page_size, EMMA_MAX_PAGE_SIZE)
        start = 0
        while True:
            page_params = dict(params or {})
            page_params.update({"start": start, "end": start + size})
            batch = self.get(path, params=page_params)
            if not batch:
                break
            for record in batch:
                yield record
            if len(batch) < size:
                break
            start += size

    def fields(self) -> List[Dict[str, Any]]:
        """Return the account's custom field definitions.

        Phase 2 needs these to know which Emma field receives the Veracross
        person id and which already exist before creating new ones.
        """
        result = self.get("fields")
        return result if isinstance(result, list) else []

    def groups(self) -> List[Dict[str, Any]]:
        """Return the account's groups, the sync targets for each population."""
        result = self.get("groups")
        return result if isinstance(result, list) else []

    # ----------------------------------------------------------------- write --

    def field_shortcuts(self) -> Dict[str, Dict[str, Any]]:
        """Return the account's custom fields keyed by shortcut_name.

        The import endpoint addresses fields by shortcut_name, not by
        display_name or field_id, so this is what a mapping must match.
        """
        return {
            str(f.get("shortcut_name")): f
            for f in self.fields()
            if f.get("shortcut_name")
        }

    def get_group(self, group_id: int) -> Dict[str, Any] | None:
        """Return one group, or None if Emma does not have it."""
        try:
            result = self.get("groups/{0}".format(group_id))
        except ApiError as exc:
            if exc.status_code == 404:
                return None
            raise
        return result if isinstance(result, dict) else None

    def import_members(
        self,
        members: Sequence[Dict[str, Any]],
        group_ids: Sequence[int] = (),
        add_only: bool = False,
        source_filename: str = "EmmaVeracrossSync",
    ) -> int:
        """Queue a member import and return its import_id.

        Emma processes imports asynchronously: a 200 here means accepted, not
        applied. Poll with wait_for_import to find out what actually happened.

        This POST is not covered by the session's automatic retries. A retried
        import whose first attempt actually succeeded would run twice, and
        while Emma keys on email and would treat the second pass as an update,
        the import history and counts would be wrong.
        """
        if not members:
            raise ApiError("import_members called with no members")

        payload: Dict[str, Any] = {
            "members": list(members),
            "source_filename": source_filename,
        }
        if group_ids:
            payload["group_ids"] = [int(g) for g in group_ids]
        if add_only:
            payload["add_only"] = True

        result = request_json(
            self.session,
            "POST",
            self._url("members"),
            timeout=self.options.request_timeout,
            json=payload,
        )
        if not isinstance(result, dict) or "import_id" not in result:
            raise ApiError(
                "Emma import response did not contain an import_id: {0!r}".format(result)
            )
        import_id = int(result["import_id"])
        log.info(
            "Emma import %d queued: %d member(s), group(s) %s",
            import_id,
            len(members),
            ", ".join(str(g) for g in group_ids) or "none",
        )
        return import_id

    def get_import(self, import_id: int) -> Dict[str, Any]:
        """Return the status record for one import."""
        result = self.get("members/imports/{0}".format(import_id))
        if not isinstance(result, dict):
            raise ApiError("Unexpected import status response: {0!r}".format(result))
        return result

    def wait_for_import(
        self,
        import_id: int,
        timeout: float = 300.0,
        poll_interval: float = 3.0,
    ) -> Dict[str, Any]:
        """Poll an import until it finishes, or until timeout.

        Returns the final status record. A timeout is not a failure of the
        import -- it is still running on Emma's side -- so it raises with the
        import_id so the caller can report where to look.
        """
        deadline = time.monotonic() + timeout
        last: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.get_import(import_id)
            status = str(last.get("status") or "").lower()
            log.debug("Emma import %d status: %s", import_id, status or "unknown")
            # Emma reports 'o'/'ok' when complete and 'e'/'error' on failure;
            # anything else means still queued or processing.
            if status in ("o", "ok", "complete", "completed"):
                return last
            if status in ("e", "error", "failed"):
                raise ApiError(
                    "Emma import {0} failed: {1!r}".format(import_id, last)
                )
            time.sleep(poll_interval)

        raise ApiError(
            "Emma import {0} did not finish within {1:.0f}s. It may still be "
            "processing -- check the import in Emma before retrying, or a "
            "second run could double-count it. Last status: {2!r}".format(
                import_id, timeout, last
            )
        )

    # ----------------------------------------------------------------- check --

    def check_connection(self) -> CheckResult:
        """Verify credentials and confirm the core collections are reachable.

        Uses count-only probes so nothing personally identifiable is retrieved
        just to prove the connection works.
        """
        notes = ["Account base: {0}".format(self.config.account_base)]

        try:
            member_count = self.count("members")
        except AuthError as exc:
            return CheckResult(
                "Emma",
                False,
                "authentication failed -- check emma.account_id / public_key / "
                "private_key",
                notes + [str(exc)],
            )
        except ApiError as exc:
            return CheckResult(
                "Emma",
                False,
                "could not reach the members endpoint",
                notes + [str(exc)],
            )

        notes.append(
            "GET /members?count=true: OK -- {0} member(s)".format(member_count)
        )

        failures: List[str] = []
        for label, path in (("group(s)", "groups"), ("custom field(s)", "fields")):
            try:
                value = self.count(path)
                notes.append(
                    "GET /{0}?count=true: OK -- {1} {2}".format(path, value, label)
                )
            except ApiError as exc:
                failures.append(path)
                notes.append("GET /{0}?count=true: FAILED -- {1}".format(path, exc))

        if failures:
            return CheckResult(
                "Emma",
                False,
                "authenticated, but {0} endpoint(s) unreachable".format(len(failures)),
                notes,
            )

        return CheckResult(
            "Emma",
            True,
            "authenticated, account has {0} member(s)".format(member_count),
            notes,
        )
