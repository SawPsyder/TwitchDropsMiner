"""
GraphQL client for Twitch GQL API.

Handles GraphQL requests with rate limiting, error handling, and retry logic.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import abc
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from itertools import chain
from typing import TYPE_CHECKING, overload

import aiohttp

from src.exceptions import GQLException, MinerException, TwitchUnavailableError
from src.utils import ExponentialBackoff, RateLimiter


if TYPE_CHECKING:
    from src.api.http_client import HTTPClient
    from src.auth import _AuthState
    from src.config import ClientInfo, GQLRequest, JsonType


logger = logging.getLogger("TwitchDrops")
gql_logger = logging.getLogger("TwitchDrops.gql")

# Per-request budget for transient Twitch failures. The outer mining loop retries
# forever after this is exhausted; this bound only keeps a single call from spinning.
GQL_TRANSIENT_ATTEMPTS = 5
GQL_TRANSIENT_BACKOFF_BASE = 2
GQL_TRANSIENT_BACKOFF_MAX = 60

# Exact GQL ``errors[].message`` values Twitch uses when the API itself is down.
_TRANSIENT_MESSAGES = frozenset(
    {
        "service error",
        "service timeout",
        "service unavailable",
        "context deadline exceeded",
    }
)
# Substrings that are still clearly an outage when the wording varies.
_TRANSIENT_MARKERS = (
    "service error",
    "service timeout",
    "service unavailable",
    "context deadline exceeded",
    "bad gateway",
    "gateway timeout",
    "too many requests",
    "rate limit",
    "temporarily unavailable",
    "temporary failure",
    "internal server error",
    "timed out",
    "timeout",
)
# Auth / integrity failures keep today's behaviour: raise GQLException immediately,
# with no outage backoff and no extra login attempt from this layer.
_AUTH_MARKERS = (
    "unauthorized",
    "not authorized",
    "unauthenticated",
    "invalid token",
    "token invalid",
    "token expired",
    "expired token",
    "authentication failed",
    "login required",
    "must log in",
    "please log in",
    "bad auth",
    "oauth token",
    "integrity",
)


class _RetryableGQL(Exception):
    """Internal signal: this attempt failed transiently and may be retried."""

    def __init__(
        self,
        reason: str,
        *,
        persisted: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(reason)
        self.persisted = persisted
        self.retry_after = retry_after


def _message_text(message: object) -> str:
    return str(message).casefold()


def _is_auth_failure(message: object) -> bool:
    text = _message_text(message)
    return any(marker in text for marker in _AUTH_MARKERS)


def _is_transient_failure(message: object) -> bool:
    text = _message_text(message)
    if text in _TRANSIENT_MESSAGES:
        return True
    return any(marker in text for marker in _TRANSIENT_MARKERS)


def _http_status_is_transient(status: int) -> bool:
    return status == 408 or status == 429 or status >= 500


def _with_operation(operation: str, reason: str) -> str:
    """Prefix a failure with the operation once.

    Response bodies sometimes already name the operation, and the request does
    too. Keep a single ``Inventory: service error`` instead of repeating it.
    """
    prefix = f"{operation}: "
    if reason.startswith(prefix):
        return reason
    return f"{prefix}{reason}"


def _transport_reason(exc: BaseException) -> str:
    """Human reason for a transport failure. Bare TimeoutError has an empty message."""
    if isinstance(exc, TimeoutError):
        return "request timed out"
    detail = str(exc).strip()
    name = exc.__class__.__name__
    if not detail or detail == name:
        return name
    return f"{name}: {detail}"


def _parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds to wait from a Retry-After header, capped at the per-request maximum.

    Accepts delay-seconds or an HTTP-date. Missing, unparseable, non-finite,
    sub-second, negative, or already-past values return None so the caller
    keeps its exponential backoff. ``asyncio.sleep(0)`` and ``sleep(nan)``
    would otherwise either spin or raise.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        if not math.isfinite(seconds) or seconds < 1:
            return None
        return min(seconds, float(GQL_TRANSIENT_BACKOFF_MAX))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    current = now if now is not None else datetime.now(UTC)
    delay = (when - current).total_seconds()
    # Same floor as delay-seconds: under 1s is not a useful wait.
    if not math.isfinite(delay) or delay < 1:
        return None
    return min(delay, float(GQL_TRANSIENT_BACKOFF_MAX))


def _retry_after_header(response: aiohttp.ClientResponse) -> float | None:
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    return _parse_retry_after(str(raw))


def _operation_label(ops: GQLRequest | abc.Sequence[GQLRequest]) -> str:
    if isinstance(ops, abc.Sequence) and not isinstance(ops, (str, dict)):
        names = [
            str(op.get("operationName"))
            for op in ops
            if isinstance(op, dict) and op.get("operationName")
        ]
        return ", ".join(names) if names else "batch"
    if isinstance(ops, dict) and ops.get("operationName"):
        return str(ops["operationName"])
    return "gql"


def _nullify_server_error(response_json: JsonType, error_dict: JsonType) -> bool:
    """Apply the historical partial-success handling for a field-level server error."""
    try:
        data_dict: JsonType = response_json["data"]
        path = error_dict.get("path", [])
        if not isinstance(path, list) or not path:
            return False
        for key in path[:-1]:
            data_dict = data_dict[key]
        data_dict[path[-1]] = None
    except (KeyError, TypeError, IndexError):
        return False
    return True


class GQLClient:
    """
    GraphQL client for Twitch GQL API.

    This client provides:
    - Rate-limited GraphQL requests to prevent API bans
    - Automatic retry with exponential backoff on errors
    - Error handling for various GQL error types
    - Support for batched requests
    - Data merging utilities for campaign data
    """

    def __init__(
        self,
        http_client: HTTPClient,
        auth_state: _AuthState,
        client_type: ClientInfo,
    ):
        """
        Initialize the GraphQL client.

        Parameters
        ----------
        http_client : HTTPClient
            The HTTP client for making requests
        auth_state : _AuthState
            Authentication state manager
        client_type : ClientInfo
            Client type information (User-Agent, Client-ID, etc.)
        """
        self.http_client = http_client
        self._auth_state = auth_state
        self._client_type = client_type
        # NOTE: GQL is volatile and breaks everything if rate limited.
        # Do not modify these safe defaults.
        self._qgl_limiter = RateLimiter(capacity=5, window=1)

    @overload
    async def request(self, ops: GQLRequest) -> JsonType: ...

    @overload
    async def request(self, ops: abc.Sequence[GQLRequest]) -> list[JsonType]: ...

    async def request(
        self, ops: GQLRequest | abc.Sequence[GQLRequest]
    ) -> JsonType | list[JsonType]:
        """
        Execute one or more GraphQL operations.

        Parameters
        ----------
        ops : GQLRequest | abc.Sequence[GQLRequest]
            Single operation or sequence of operations to execute

        Returns
        -------
        JsonType | list[JsonType]
            Response data for the operation(s)

        Raises
        ------
        TwitchUnavailableError
            Transient Twitch failure (service error, HTTP 5xx/429, timeout) after
            ``GQL_TRANSIENT_ATTEMPTS`` tries. Auth state is left untouched.
        GQLException
            Non-transient GQL error, including auth and integrity failures.
        """
        gql_logger.debug(f"GQL Request: {ops}")
        backoff = ExponentialBackoff(
            base=GQL_TRANSIENT_BACKOFF_BASE,
            maximum=GQL_TRANSIENT_BACKOFF_MAX,
            variance=0.2,
        )
        # PersistedQueryNotFound is a bad hash, not an outage: one retry, then GQLException.
        persisted_retried = False
        operation = _operation_label(ops)
        last_reason = "transient GQL error"
        # Only the attempt that exhausts the budget can carry a Retry-After out.
        last_retry_after: float | None = None
        transient_attempts = 0

        while transient_attempts < GQL_TRANSIENT_ATTEMPTS:
            try:
                return await self._request_once(ops, persisted_retried=persisted_retried)
            except _RetryableGQL as exc:
                if exc.persisted:
                    # One retry, then the historical GQLException. Does not count as an outage.
                    if persisted_retried:
                        raise GQLException("PersistedQueryNotFound") from exc
                    persisted_retried = True
                    delay = max(5.0, next(backoff))
                    logger.error("Retrying a PersistedQueryNotFound for %s", operation)
                    await asyncio.sleep(delay)
                    continue

                transient_attempts += 1
                last_reason = str(exc)
                last_retry_after = exc.retry_after
                if transient_attempts >= GQL_TRANSIENT_ATTEMPTS:
                    break
                # 429 uses Retry-After when Twitch sent one; every other attempt
                # keeps the exponential delay.
                delay = (
                    exc.retry_after if exc.retry_after is not None else next(backoff)
                )
                logger.warning(
                    "Transient GQL error (%s) on %s; retrying in %.0fs (attempt %d/%d)",
                    last_reason,
                    operation,
                    delay,
                    transient_attempts,
                    GQL_TRANSIENT_ATTEMPTS,
                )
                await asyncio.sleep(delay)
            except aiohttp.ClientConnectorCertificateError:
                # SSL failures are not a Twitch outage. HTTPClient raises them
                # immediately; keep that here too (the class is a ClientConnectionError).
                raise
            except (
                TimeoutError,
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
            ) as exc:
                transient_attempts += 1
                last_reason = _transport_reason(exc)
                last_retry_after = None
                if transient_attempts >= GQL_TRANSIENT_ATTEMPTS:
                    break
                delay = next(backoff)
                logger.warning(
                    "Transient GQL transport error (%s) on %s; retrying in %.0fs "
                    "(attempt %d/%d)",
                    last_reason,
                    operation,
                    delay,
                    transient_attempts,
                    GQL_TRANSIENT_ATTEMPTS,
                )
                await asyncio.sleep(delay)

        raise TwitchUnavailableError(
            _with_operation(operation, last_reason),
            retry_after=last_retry_after,
        )

    async def _request_once(
        self,
        ops: GQLRequest | abc.Sequence[GQLRequest],
        *,
        persisted_retried: bool,
    ) -> JsonType | list[JsonType]:
        async with self._qgl_limiter:
            auth_state = await self._auth_state.validate()
            async with self.http_client.request(
                "POST",
                "https://gql.twitch.tv/gql",
                json=ops,
                headers=auth_state.headers(user_agent=self._client_type.USER_AGENT, gql=True),
                # Bounded retry lives here. The HTTP client must not swallow 5xx/timeouts.
                retry_transient=False,
            ) as response:
                payload = await self._read_gql_payload(response)

        gql_logger.debug(f"GQL Response: {payload}")
        self._raise_for_payload(payload, persisted_retried=persisted_retried)
        return payload

    async def _read_gql_payload(
        self, response: aiohttp.ClientResponse
    ) -> JsonType | list[JsonType]:
        status = response.status
        if status == 401:
            detail = await self._response_detail(response)
            raise GQLException(detail or "HTTP 401")
        if status == 429:
            raise _RetryableGQL("HTTP 429", retry_after=_retry_after_header(response))
        if _http_status_is_transient(status):
            raise _RetryableGQL(f"HTTP {status}")

        try:
            payload: JsonType | list[JsonType] = await response.json(content_type=None)
        except (json.JSONDecodeError, aiohttp.ContentTypeError, UnicodeDecodeError, ValueError) as exc:
            if status == 403:
                raise GQLException("HTTP 403") from exc
            raise

        if status == 403:
            # 403 is auth/integrity unless the body is an explicit outage message.
            items = payload if isinstance(payload, list) else [payload]
            if any(self._item_action(item, persisted_retried=True) == "retry" for item in items):
                raise _RetryableGQL("HTTP 403")
            raise GQLException(self._fatal_message(payload) or "HTTP 403")
        return payload

    @staticmethod
    async def _response_detail(response: aiohttp.ClientResponse) -> str:
        try:
            payload = await response.json(content_type=None)
        except (json.JSONDecodeError, aiohttp.ContentTypeError, UnicodeDecodeError, ValueError):
            return f"HTTP {response.status}"
        if isinstance(payload, dict):
            error = payload.get("error")
            message = payload.get("message")
            if error or message:
                return f"{error}: {message}" if message else str(error)
        return f"HTTP {response.status}"

    def _raise_for_payload(
        self,
        payload: JsonType | list[JsonType],
        *,
        persisted_retried: bool,
    ) -> None:
        items = payload if isinstance(payload, list) else [payload]
        # Auth and other fatal errors win over a transient sibling in the same batch,
        # so a bad token is never retried as downtime.
        fatal_item: JsonType | None = None
        retry_item: JsonType | None = None
        persisted = False
        for item in items:
            if not isinstance(item, dict):
                fatal_item = fatal_item if fatal_item is not None else {"errors": [str(item)]}
                continue
            action = self._item_action(item, persisted_retried=persisted_retried)
            if action == "fatal" and fatal_item is None:
                fatal_item = item
            elif action == "retry" and retry_item is None:
                retry_item = item
            elif action == "persisted":
                persisted = True
        if fatal_item is not None:
            raise GQLException(self._fatal_message(fatal_item))
        if retry_item is not None:
            raise _RetryableGQL(self._retry_reason(retry_item))
        if persisted:
            raise _RetryableGQL("PersistedQueryNotFound", persisted=True)

    @staticmethod
    def _fatal_message(item: JsonType | list[JsonType]) -> str:
        if isinstance(item, dict):
            if "errors" in item:
                return str(item["errors"])
            if "error" in item:
                return f"{item.get('error')}: {item.get('message', '')}"
        return str(item)

    @staticmethod
    def _retry_reason(item: JsonType) -> str:
        # Operation name is added once when the error is raised. Putting it here
        # as well logged "Inventory: Inventory: service error".
        messages: list[str] = []
        errors = item.get("errors")
        if isinstance(errors, list):
            for error_dict in errors:
                if isinstance(error_dict, dict) and "message" in error_dict:
                    messages.append(str(error_dict["message"]))
        elif "error" in item:
            messages.append(f"{item.get('error')}: {item.get('message', '')}")
        return "; ".join(messages) if messages else "transient GQL error"

    def _item_action(self, item: JsonType, *, persisted_retried: bool) -> str:
        """Classify one GQL result as ``ok``, ``retry``, ``persisted``, or ``fatal``."""
        if not isinstance(item, dict):
            return "fatal"
        if "errors" in item:
            errors = item["errors"]
            if not isinstance(errors, list):
                return "fatal"
            for error_dict in errors:
                if not isinstance(error_dict, dict) or "message" not in error_dict:
                    continue
                message = str(error_dict["message"])
                # Auth wins over outage wording so a bad token is never retried as downtime.
                if _is_auth_failure(message):
                    return "fatal"
                if message == "PersistedQueryNotFound":
                    return "fatal" if persisted_retried else "persisted"
                if message == "server error":
                    # Field-level server error is partial data, not an outage, when the
                    # path can be nullified. If it cannot, treat it as transient.
                    if _nullify_server_error(item, error_dict):
                        return "ok"
                    return "retry"
                if _is_transient_failure(message):
                    return "retry"
                return "fatal"
            return "fatal"

        if "error" in item:
            summary = f"{item.get('error')}: {item.get('message', '')}"
            if _is_auth_failure(summary) or _is_auth_failure(item.get("message", "")):
                return "fatal"
            if _is_transient_failure(summary) or _is_transient_failure(item.get("error", "")):
                return "retry"
            return "fatal"
        return "ok"

    @staticmethod
    def merge_data(primary_data: JsonType, secondary_data: JsonType) -> JsonType:
        """
        Recursively merge two JSON objects, preferring primary data.

        This is used to merge campaign data from inventory and general campaigns endpoints.

        Parameters
        ----------
        primary_data : JsonType
            Primary data source (takes precedence)
        secondary_data : JsonType
            Secondary data source (used when key missing in primary)

        Returns
        -------
        JsonType
            Merged data dictionary

        Raises
        ------
        MinerException
            If data types are inconsistent between sources
        """
        merged = {}
        for key in set(chain(primary_data.keys(), secondary_data.keys())):
            in_primary = key in primary_data
            if in_primary and key in secondary_data:
                vp = primary_data[key]
                vs = secondary_data[key]
                if not isinstance(vp, type(vs)) or not isinstance(vs, type(vp)):
                    raise MinerException("Inconsistent merge data")
                if isinstance(vp, dict):  # Both are dicts
                    merged[key] = GQLClient.merge_data(vp, vs)
                else:
                    # Use primary value
                    merged[key] = vp
            elif in_primary:
                merged[key] = primary_data[key]
            else:  # In secondary only
                merged[key] = secondary_data[key]
        return merged
