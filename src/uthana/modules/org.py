# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

"""Organization and user info."""

from __future__ import annotations

import asyncio
import datetime
import re
from collections.abc import Sequence

import httpx
from anyio.lowlevel import checkpoint

from ..graphql import q
from ..types import LedgerEntry, Org, User, UthanaError
from ._base import _BaseModule

UPLOAD_POLICY_TIMEOUT_SECONDS = 5
MISSING_UPLOAD_POLICY_FIELD = re.compile(
    r"^(?:cannot query field|unknown field)\s+[\x22\x27]?upload_limits\b", re.IGNORECASE
)

LEDGER_HISTORY_DAYS = 7

LEDGER_MAX_LIMIT = 500
"""Largest page the backend returns for one ledger request."""


def _ledger_time(name: str, value: datetime.datetime | str) -> str:
    """Return an ISO 8601 timestamp; naive datetimes are treated as UTC."""
    if isinstance(value, str):
        try:
            datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                f"{name} must be an ISO 8601 timestamp such as 2026-11-01T00:00:00Z, got {value!r}."
            ) from exc
        return value
    if not isinstance(value, datetime.datetime):
        raise ValueError(f"{name} must be a datetime or ISO 8601 string.")
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.isoformat()


def _ledger_query(
    *,
    limit: int,
    before_id: str | None,
    since: datetime.datetime | str | None,
    until: datetime.datetime | str | None,
    types: Sequence[str] | None,
) -> tuple[str, dict]:
    """Build a ledger query restricted to the last seven days."""
    is_valid_limit = (
        isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= LEDGER_MAX_LIMIT
    )
    if not is_valid_limit:
        raise ValueError(f"limit must be an integer from 1 to {LEDGER_MAX_LIMIT}, got {limit!r}.")
    declared = ["$limit: Int"]
    arguments = ["limit: $limit"]
    variables: dict[str, object] = {"limit": limit}
    if before_id is not None:
        if not isinstance(before_id, str) or not before_id:
            raise ValueError("before_id must be a ledger entry id from a previous page.")
        declared.append("$before_id: ID")
        arguments.append("before_id: $before_id")
        variables["before_id"] = before_id
    now = datetime.datetime.now(datetime.timezone.utc)
    cutoff = now - datetime.timedelta(days=LEDGER_HISTORY_DAYS)
    times = {"since": cutoff, "until": now}
    for name, value in (("since", since), ("until", until)):
        if value is not None:
            timestamp = datetime.datetime.fromisoformat(
                _ledger_time(name, value).replace("Z", "+00:00")
            )
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)
            if name == "since":
                timestamp = max(timestamp, cutoff)
            if timestamp < cutoff or timestamp > now:
                raise ValueError(
                    f"{name} must be within the last 7 days. Use the API or web for older history."
                )
            times[name] = timestamp
    if times["since"] >= times["until"]:
        raise ValueError("since must be earlier than until.")
    for name, timestamp in times.items():
        declared.append(f"${name}: DateTime")
        arguments.append(f"{name}: ${name}")
        variables[name] = timestamp.isoformat()
    if types is not None:
        if isinstance(types, str) or not all(isinstance(t, str) and t for t in types):
            raise ValueError("types must be a list of entry type names, such as ['debit'].")
        declared.append("$types: [String!]")
        arguments.append("types: $types")
        variables["types"] = list(types)
    query = (
        f"query Ledger({', '.join(declared)}) {{\n"
        f"    payg_ledger({', '.join(arguments)}) {{{q.LEDGER_FIELDS}    }}\n}}\n"
    )
    return query, variables


class OrgModule(_BaseModule):
    """Organization and user info."""

    async def get_user(self) -> User:
        """Get current user information."""
        return await self._client._graphql(
            q.GET_USER, path="user", path_default={}, return_type=User
        )

    def get_user_sync(self) -> User:
        """Get current user information (sync)."""
        return asyncio.run(self.get_user())

    async def get_org(self) -> Org:
        """Get current organization information including quota."""
        return await self._client._graphql(q.GET_ORG, path="org", path_default={}, return_type=Org)

    def get_org_sync(self) -> Org:
        """Get current organization information including quota (sync)."""
        return asyncio.run(self.get_org())

    async def get_upload_limit(
        self, category: str, *, timeout: float | httpx.Timeout | None = None
    ) -> int | None:
        """Return the organization's upload limit in bytes when available.

        This metadata query has a five-second deadline, or less if a shorter
        timeout is configured. HTTPX timeouts also apply to individual phases.
        If the client cannot safely preflight, the upload endpoint enforces the limit.
        """
        if not self._client._can_read_upload_policy:
            return None
        policy_timeout, deadline = self._upload_policy_timeouts(timeout)
        async with self._client._upload_http_client() as http_client:
            limit = await self._get_upload_limit(
                category, timeout=policy_timeout, http_client=http_client, deadline=deadline
            )

        await checkpoint()
        return limit

    def get_upload_limit_sync(
        self, category: str, *, timeout: float | httpx.Timeout | None = None
    ) -> int | None:
        """Return the organization's upload limit with the same deadline as the async lookup."""
        return asyncio.run(self.get_upload_limit(category, timeout=timeout))

    async def _get_upload_limit(
        self,
        category: str,
        *,
        timeout: float | httpx.Timeout | None,
        http_client: httpx.AsyncClient | None = None,
        deadline: float | None = None,
    ) -> int | None:
        try:
            policies: object = await self._client._graphql(
                "query { org { upload_limits } }",
                path="org.upload_limits",
                timeout=timeout,
                http_client=http_client,
                deadline=deadline,
            )
        except UthanaError as error:
            detail = error.response_data or {}
            errors: object = detail.get("errors")
            if (
                (error.kind == "graphql" or (error.kind == "http" and error.status_code == 400))
                and isinstance(errors, list)
                and errors
                and all(
                    isinstance(entry, dict)
                    and isinstance(message := entry.get("message"), str)
                    and MISSING_UPLOAD_POLICY_FIELD.match(message)
                    for entry in errors
                )
            ):
                return None
            raise
        if isinstance(policies, list):
            for policy in policies:
                if isinstance(policy, dict) and policy.get("category") == category:
                    limit = policy.get("max_bytes")
                    return limit if type(limit) is int and limit > 0 else None
        return None

    def _upload_policy_timeouts(
        self, timeout: float | httpx.Timeout | None
    ) -> tuple[httpx.Timeout, float]:
        upload_timeout = timeout if timeout is not None else self._client._timeout
        phases = (
            upload_timeout.as_dict()
            if isinstance(upload_timeout, httpx.Timeout)
            else httpx.Timeout(upload_timeout).as_dict()
        )
        policy_timeout = httpx.Timeout(
            **{
                phase: min(seconds, UPLOAD_POLICY_TIMEOUT_SECONDS)
                if seconds is not None
                else UPLOAD_POLICY_TIMEOUT_SECONDS
                for phase, seconds in phases.items()
            }
        )
        deadline = (
            min(upload_timeout, UPLOAD_POLICY_TIMEOUT_SECONDS)
            if isinstance(upload_timeout, (int, float))
            else UPLOAD_POLICY_TIMEOUT_SECONDS
        )
        return policy_timeout, deadline

    async def _check_upload_size(
        self,
        category: str,
        size_bytes: int,
        *,
        timeout: float | httpx.Timeout | None = None,
        http_client: httpx.AsyncClient,
    ) -> None:
        # A policy rejection must not close a caller-supplied transport. Custom HTTPX
        # auth can also buffer a response before the SDK's decoded byte cap applies.
        if not self._client._can_read_upload_policy:
            await checkpoint()
            return
        policy_timeout, deadline = self._upload_policy_timeouts(timeout)
        try:
            limit = await self._get_upload_limit(
                category, timeout=policy_timeout, http_client=http_client, deadline=deadline
            )
        except UthanaError as error:
            if error.kind == "http" and error.status_code == 401:
                raise
            limit = None
        except (httpx.RequestError, TimeoutError):
            # Older servers and temporary lookup failures leave enforcement to the upload API.
            limit = None
        await (
            checkpoint()
        )  # A shielded policy response close may have deferred caller cancellation.
        if limit is not None and size_bytes > limit:
            mib = 1024 * 1024
            maximum = f"{limit // mib} MiB" if limit % mib == 0 else f"{limit:,} bytes"
            raise ValueError(
                f"Your organization can upload files up to {maximum} "
                f"for {category.replace('_', ' ')}. Choose a smaller file."
            )

    async def get_usage(self) -> dict:
        """Get account quotas, subscription state, PAYG balance, and current prices."""
        return await self._client._graphql(q.GET_USAGE)

    def get_usage_sync(self) -> dict:
        """Get account usage, subscription state, and current prices (sync)."""
        return asyncio.run(self.get_usage())

    async def get_ledger(
        self,
        *,
        limit: int = 50,
        before_id: str | None = None,
        since: datetime.datetime | str | None = None,
        until: datetime.datetime | str | None = None,
        types: Sequence[str] | None = None,
    ) -> list[LedgerEntry]:
        """Get the org's PAYG ledger from the last seven days, newest first.

        Page backwards by passing the last entry's ``id`` as ``before_id``. ``since``
        is inclusive and ``until`` exclusive; naive datetimes are UTC. ``types``
        keeps only those entry types (``debit``, ``topup``, ``credit_grant``,
        ``adjustment``). Omitted/null bounds default to seven days ago and now.
        Earlier starts are clamped to the current seven-day cutoff. Future bounds,
        expired upper bounds and empty/reversed effective ranges raise ValueError.
        Retain until when paging; entries can age out as the lower bound advances.
        This is not a fixed snapshot. Use the API or web for older history.
        """
        query, variables = _ledger_query(
            limit=limit, before_id=before_id, since=since, until=until, types=types
        )
        return await self._client._graphql(
            query,
            variables,
            path="payg_ledger",
            path_default=[],
            return_type=list[LedgerEntry],
        )

    def get_ledger_sync(
        self,
        *,
        limit: int = 50,
        before_id: str | None = None,
        since: datetime.datetime | str | None = None,
        until: datetime.datetime | str | None = None,
        types: Sequence[str] | None = None,
    ) -> list[LedgerEntry]:
        """Get the org's PAYG ledger, newest first (sync)."""
        return asyncio.run(
            self.get_ledger(limit=limit, before_id=before_id, since=since, until=until, types=types)
        )

    async def get_prices(self) -> list[dict]:
        """Get current PAYG model prices with their billing units."""
        return await self._client._graphql(
            q.GET_PRICES, path="payg_prices", path_default=[], return_type=list[dict]
        )

    def get_prices_sync(self) -> list[dict]:
        """Get current PAYG model prices with their billing units (sync)."""
        return asyncio.run(self.get_prices())
