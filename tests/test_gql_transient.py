"""Transient Twitch GQL failures must not kill the miner.

Covers the per-request retry budget and the inventory/campaign loop that keeps
backing off until Twitch recovers, without logging out.
"""

from __future__ import annotations

import sys
import unittest
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from src.api.gql_client import GQL_TRANSIENT_ATTEMPTS, GQLClient, _parse_retry_after
from src.api.http_client import HTTPClient
from src.config import State
from src.config.client_info import ClientType
from src.core.client import Twitch, _twitch_unavailable_message
from src.exceptions import GQLException, TwitchUnavailableError
from src.models.channel import Channel
from src.services.message_handlers import MessageHandlerService
from src.utils import ExponentialBackoff


def _gql_error(message: str, operation: str = "DropCampaignDetails") -> dict:
    return {
        "errors": [{"message": message}],
        "extensions": {"operationName": operation},
        "data": None,
    }


def _ok_payload() -> dict:
    return {"data": {"currentUser": {"dropCampaigns": []}}}


class _ScriptedHttp:
    """HTTP client stand-in whose ``request`` yields scripted responses or raises."""

    def __init__(self, steps: list):
        self.steps = list(steps)
        self.calls: list[dict] = []

    def request(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        headers: dict[str, str] = {}
        if len(step) == 3:
            status, payload, headers = step
        else:
            status, payload = step
        response = SimpleNamespace(
            status=status, headers=headers, json=AsyncMock(return_value=payload)
        )
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=None)
        return context


def _auth_double():
    state = SimpleNamespace(headers=lambda **_kwargs: {"Authorization": "OAuth test"})
    return SimpleNamespace(
        validate=AsyncMock(return_value=state),
        invalidate=MagicMock(),
        clear=MagicMock(),
    )


def _gql_client(http: _ScriptedHttp, auth) -> GQLClient:
    return GQLClient(http, auth, ClientType.ANDROID_APP)  # type: ignore[arg-type]


async def _close_limiter(client: GQLClient) -> None:
    task = client._qgl_limiter._reset_task
    if task is not None and not task.done():
        task.cancel()
        with suppress(BaseException):
            await task


class TestGqlTransientRetry(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._sleeps: list[float] = []

        async def _fast_sleep(delay: float) -> None:
            self._sleeps.append(delay)

        patcher = patch("src.api.gql_client.asyncio.sleep", side_effect=_fast_sleep)
        self.addCleanup(patcher.stop)
        patcher.start()

    async def _run(self, http: _ScriptedHttp, auth):
        client = _gql_client(http, auth)
        try:
            return await client.request({"operationName": "DropCampaignDetails"})
        finally:
            await _close_limiter(client)

    async def test_service_error_then_success_recovers_without_relogin(self):
        auth = _auth_double()
        http = _ScriptedHttp(
            [
                (200, _gql_error("service error")),
                (200, _gql_error("service error")),
                (200, _ok_payload()),
            ]
        )
        result = await self._run(http, auth)
        self.assertEqual(result, _ok_payload())
        self.assertEqual(len(http.calls), 3)
        self.assertEqual(len(self._sleeps), 2)
        self.assertTrue(all(call["kwargs"]["retry_transient"] is False for call in http.calls))
        auth.invalidate.assert_not_called()
        auth.clear.assert_not_called()

    async def test_each_known_outage_message_is_retried(self):
        for message in (
            "service error",
            "service timeout",
            "service unavailable",
            "context deadline exceeded",
        ):
            with self.subTest(message=message):
                self._sleeps.clear()
                auth = _auth_double()
                http = _ScriptedHttp([(200, _gql_error(message)), (200, _ok_payload())])
                result = await self._run(http, auth)
                self.assertEqual(result, _ok_payload())
                self.assertEqual(len(http.calls), 2)
                auth.invalidate.assert_not_called()

    async def test_repeated_service_error_raises_unavailable_after_budget(self):
        auth = _auth_double()
        http = _ScriptedHttp([(200, _gql_error("service error", "ViewerDropsDashboard"))] * 6)
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError) as caught:
            try:
                await client.request({"operationName": "ViewerDropsDashboard"})
            finally:
                await _close_limiter(client)
        self.assertIn("service error", str(caught.exception))
        self.assertEqual(len(http.calls), GQL_TRANSIENT_ATTEMPTS)
        self.assertEqual(len(self._sleeps), GQL_TRANSIENT_ATTEMPTS - 1)
        self.assertTrue(all(delay <= 60 for delay in self._sleeps))
        auth.invalidate.assert_not_called()
        auth.clear.assert_not_called()

    async def test_http_5xx_and_timeout_use_the_same_budget(self):
        auth = _auth_double()
        http = _ScriptedHttp([(503, {"error": "unavailable"})] * GQL_TRANSIENT_ATTEMPTS)
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError):
            try:
                await client.request({"operationName": "Campaigns"})
            finally:
                await _close_limiter(client)
        self.assertEqual(len(http.calls), GQL_TRANSIENT_ATTEMPTS)

        self._sleeps.clear()
        auth = _auth_double()
        http = _ScriptedHttp([TimeoutError("timed out")] * GQL_TRANSIENT_ATTEMPTS)
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError):
            try:
                await client.request({"operationName": "Campaigns"})
            finally:
                await _close_limiter(client)
        self.assertEqual(len(http.calls), GQL_TRANSIENT_ATTEMPTS)
        auth.invalidate.assert_not_called()

    async def test_auth_and_integrity_errors_stay_on_the_fatal_path(self):
        for payload in (
            {"error": "Unauthorized", "message": "invalid token", "status": 401},
            _gql_error("failed integrity check"),
            {"errors": [{"message": "Unauthorized"}]},
        ):
            with self.subTest(payload=payload):
                self._sleeps.clear()
                auth = _auth_double()
                status = 401 if "status" in payload else 200
                http = _ScriptedHttp([(status, payload)] * 3)
                client = _gql_client(http, auth)
                with self.assertRaises(GQLException) as caught:
                    try:
                        await client.request({"operationName": "Inventory"})
                    finally:
                        await _close_limiter(client)
                self.assertNotIsInstance(caught.exception, TwitchUnavailableError)
                self.assertEqual(len(http.calls), 1)
                self.assertEqual(self._sleeps, [])
                auth.invalidate.assert_not_called()
                auth.clear.assert_not_called()

    async def test_unknown_gql_error_is_not_retried_as_an_outage(self):
        auth = _auth_double()
        http = _ScriptedHttp([(200, _gql_error("something unexpected"))] * 3)
        client = _gql_client(http, auth)
        with self.assertRaises(GQLException) as caught:
            try:
                await client.request({"operationName": "Inventory"})
            finally:
                await _close_limiter(client)
        self.assertNotIsInstance(caught.exception, TwitchUnavailableError)
        self.assertEqual(len(http.calls), 1)

    async def test_persisted_query_not_found_retries_once_then_raises_gql(self):
        auth = _auth_double()
        missing = _gql_error("PersistedQueryNotFound")
        http = _ScriptedHttp([(200, missing), (200, missing)])
        client = _gql_client(http, auth)
        with self.assertRaises(GQLException) as caught:
            try:
                await client.request({"operationName": "Inventory"})
            finally:
                await _close_limiter(client)
        self.assertNotIsInstance(caught.exception, TwitchUnavailableError)
        self.assertEqual(len(http.calls), 2)
        self.assertGreaterEqual(self._sleeps[0], 5)

    async def test_field_server_error_is_still_nullified(self):
        auth = _auth_double()
        payload = {
            "data": {"user": {"dropCampaign": {"id": "c1", "details": "keep-me-not"}}},
            "errors": [
                {"message": "server error", "path": ["user", "dropCampaign", "details"]}
            ],
        }
        http = _ScriptedHttp([(200, payload)])
        result = await self._run(http, auth)
        self.assertIsNone(result["data"]["user"]["dropCampaign"]["details"])
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(self._sleeps, [])

    async def test_server_error_without_a_path_is_transient(self):
        auth = _auth_double()
        http = _ScriptedHttp([(200, _gql_error("server error"))] * GQL_TRANSIENT_ATTEMPTS)
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError):
            try:
                await client.request({"operationName": "Campaigns"})
            finally:
                await _close_limiter(client)
        self.assertEqual(len(http.calls), GQL_TRANSIENT_ATTEMPTS)

    async def test_http_429_uses_the_transient_budget(self):
        auth = _auth_double()
        http = _ScriptedHttp([(429, {"error": "Too Many Requests"})] * GQL_TRANSIENT_ATTEMPTS)
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError) as caught:
            try:
                await client.request({"operationName": "Campaigns"})
            finally:
                await _close_limiter(client)
        self.assertIn("HTTP 429", str(caught.exception))
        self.assertEqual(len(http.calls), GQL_TRANSIENT_ATTEMPTS)
        auth.invalidate.assert_not_called()

    async def test_service_error_message_prefixes_the_operation_once(self):
        auth = _auth_double()
        http = _ScriptedHttp(
            [(200, _gql_error("service error", "Inventory"))] * GQL_TRANSIENT_ATTEMPTS
        )
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError) as caught:
            try:
                await client.request({"operationName": "Inventory"})
            finally:
                await _close_limiter(client)
        self.assertEqual(str(caught.exception), "Inventory: service error")

    async def test_timeout_reason_names_the_operation(self):
        auth = _auth_double()
        http = _ScriptedHttp([TimeoutError()] * GQL_TRANSIENT_ATTEMPTS)
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError) as caught:
            try:
                await client.request({"operationName": "ViewerDropsDashboard"})
            finally:
                await _close_limiter(client)
        self.assertEqual(str(caught.exception), "ViewerDropsDashboard: request timed out")
        self.assertNotIn("TimeoutError", str(caught.exception))

    async def _raise_on_429(self, steps: list) -> tuple[list[float], BaseException]:
        self._sleeps.clear()
        auth = _auth_double()
        http = _ScriptedHttp(steps)
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError) as caught:
            try:
                await client.request({"operationName": "Campaigns"})
            finally:
                await _close_limiter(client)
        return list(self._sleeps), caught.exception

    async def test_retry_after_seconds_are_capped_at_the_request_maximum(self):
        step = (429, {"error": "Too Many Requests"}, {"Retry-After": "120"})
        sleeps, exc = await self._raise_on_429([step] * GQL_TRANSIENT_ATTEMPTS)
        self.assertEqual(sleeps, [60.0, 60.0, 60.0, 60.0])
        self.assertIn("HTTP 429", str(exc))

    async def test_retry_after_seconds_replace_the_backoff(self):
        step = (429, {"error": "Too Many Requests"}, {"Retry-After": "9"})
        sleeps, _exc = await self._raise_on_429([step] * GQL_TRANSIENT_ATTEMPTS)
        self.assertEqual(sleeps, [9.0, 9.0, 9.0, 9.0])

    async def test_retry_after_http_date_is_capped(self):
        when = datetime.now(UTC) + timedelta(seconds=90)
        step = (
            429,
            {"error": "Too Many Requests"},
            {"Retry-After": format_datetime(when, usegmt=True)},
        )
        sleeps, _exc = await self._raise_on_429([step] * GQL_TRANSIENT_ATTEMPTS)
        self.assertEqual(len(sleeps), 4)
        for delay in sleeps:
            self.assertGreater(delay, 59)
            self.assertLessEqual(delay, 60)

    def test_retry_after_http_date_under_one_second_is_rejected(self):
        when = datetime(2026, 12, 16, 20, 0, 1, tzinfo=UTC)
        header = format_datetime(when, usegmt=True)
        self.assertIsNone(
            _parse_retry_after(header, now=when - timedelta(milliseconds=300))
        )
        self.assertEqual(_parse_retry_after(header, now=when - timedelta(seconds=2)), 2.0)

    async def test_retry_after_http_date_sleeps_until_that_time(self):
        when = datetime.now(UTC) + timedelta(seconds=25)
        http = _ScriptedHttp(
            [
                (
                    429,
                    {"error": "Too Many Requests"},
                    {"Retry-After": format_datetime(when, usegmt=True)},
                ),
                (200, _ok_payload()),
            ]
        )
        await self._run(http, _auth_double())
        self.assertEqual(len(self._sleeps), 1)
        self.assertGreater(self._sleeps[0], 20)
        self.assertLessEqual(self._sleeps[0], 60)

    async def test_missing_or_invalid_retry_after_uses_backoff(self):
        for headers in ({}, {"Retry-After": "soon"}, {"Retry-After": "-5"}):
            with self.subTest(headers=headers):
                http = _ScriptedHttp(
                    [
                        (429, {"error": "Too Many Requests"}, headers),
                        (200, _ok_payload()),
                    ]
                )
                self._sleeps.clear()
                await self._run(http, _auth_double())
                self.assertEqual(len(self._sleeps), 1)
                self.assertGreaterEqual(self._sleeps[0], 0.8)
                self.assertLessEqual(self._sleeps[0], 1.2)

    async def test_subsecond_or_non_finite_retry_after_uses_backoff(self):
        for headers in (
            {"Retry-After": "0"},
            {"Retry-After": "-1"},
            {"Retry-After": "0.5"},
            {"Retry-After": "nan"},
            {"Retry-After": "inf"},
            {"Retry-After": "-inf"},
        ):
            with self.subTest(headers=headers):
                http = _ScriptedHttp(
                    [
                        (429, {"error": "Too Many Requests"}, headers),
                        (200, _ok_payload()),
                    ]
                )
                self._sleeps.clear()
                await self._run(http, _auth_double())
                self.assertEqual(len(self._sleeps), 1)
                self.assertGreaterEqual(self._sleeps[0], 0.8)
                self.assertLessEqual(self._sleeps[0], 1.2)

    async def test_last_429_retry_after_extends_the_outer_wait(self):
        auth = _auth_double()
        steps: list = [(503, {"error": "unavailable"})] * (GQL_TRANSIENT_ATTEMPTS - 1)
        steps.append((429, {"error": "Too Many Requests"}, {"Retry-After": "3"}))
        http = _ScriptedHttp(steps)
        client = _gql_client(http, auth)
        with self.assertRaises(TwitchUnavailableError) as caught:
            try:
                await client.request({"operationName": "Inventory"})
            finally:
                await _close_limiter(client)
        self.assertEqual(caught.exception.retry_after, 3.0)
        self.assertEqual(len(http.calls), GQL_TRANSIENT_ATTEMPTS)

        loop = _loop_client()
        outer_sleeps: list[float] = []

        async def _record(delay: float) -> None:
            outer_sleeps.append(delay)

        with patch("src.core.client.asyncio.sleep", side_effect=_record):
            await loop._wait_out_twitch_outage(caught.exception)
        self.assertEqual(len(outer_sleeps), 1)
        self.assertGreaterEqual(outer_sleeps[0], 3)

    async def test_retry_after_of_one_second_is_honoured(self):
        step = (429, {"error": "Too Many Requests"}, {"Retry-After": "1"})
        sleeps, _exc = await self._raise_on_429([step] * GQL_TRANSIENT_ATTEMPTS)
        self.assertEqual(sleeps, [1.0, 1.0, 1.0, 1.0])

    async def test_ssl_errors_are_not_retried_as_an_outage(self):
        class _CertificateError(aiohttp.ClientConnectorCertificateError):
            def __init__(self) -> None:
                Exception.__init__(self, "certificate verify failed")

        auth = _auth_double()
        http = _ScriptedHttp([_CertificateError()])
        client = _gql_client(http, auth)
        with self.assertRaises(aiohttp.ClientConnectorCertificateError):
            try:
                await client.request({"operationName": "Campaigns"})
            finally:
                await _close_limiter(client)
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(self._sleeps, [])
        auth.invalidate.assert_not_called()

    async def test_auth_error_in_a_batch_wins_over_a_transient_sibling(self):
        auth = _auth_double()
        http = _ScriptedHttp(
            [
                (
                    200,
                    [
                        _gql_error("service error", "DropCampaignDetails"),
                        _gql_error("Unauthorized", "ViewerDropsDashboard"),
                    ],
                )
            ]
        )
        client = _gql_client(http, auth)
        with self.assertRaises(GQLException) as caught:
            try:
                await client.request(
                    [
                        {"operationName": "DropCampaignDetails"},
                        {"operationName": "ViewerDropsDashboard"},
                    ]
                )
            finally:
                await _close_limiter(client)
        self.assertNotIsInstance(caught.exception, TwitchUnavailableError)
        self.assertIn("Unauthorized", str(caught.exception))
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(self._sleeps, [])


class _FakeResponse:
    def __init__(self, status: int):
        self.status = status

    async def read(self):
        return b"{}"

    def release(self):
        return None


class _FakeSession:
    def __init__(self, results: list):
        self.results = list(results)
        self.calls = 0
        self.timeout = SimpleNamespace(total=10)

    async def request(self, method, url, **kwargs):
        self.calls += 1
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return _FakeResponse(result)


class TestHttpTransientPropagation(unittest.IsolatedAsyncioTestCase):
    def _client(self, session: _FakeSession) -> HTTPClient:
        http = HTTPClient.__new__(HTTPClient)
        http._twitch = SimpleNamespace(_state=State.IDLE)  # type: ignore[assignment]
        http.settings = SimpleNamespace(proxy="")  # type: ignore[assignment]
        http.gui = SimpleNamespace(print=MagicMock())  # type: ignore[assignment]
        http.get_session = AsyncMock(return_value=session)  # type: ignore[method-assign]
        return http

    async def test_disabled_retry_yields_5xx_and_reraises_connection_errors(self):
        session = _FakeSession([503])
        http = self._client(session)

        async def _fail_if_slept(_delay: float) -> None:
            raise AssertionError("HTTP layer slept on a caller-handled 5xx")

        with patch("src.api.http_client.asyncio.sleep", side_effect=_fail_if_slept):
            async with http.request(
                "POST", "https://gql.twitch.tv/gql", retry_transient=False
            ) as response:
                self.assertEqual(response.status, 503)
        self.assertEqual(session.calls, 1)

        session = _FakeSession([aiohttp.ClientConnectionError("reset")])
        http = self._client(session)
        with (
            patch("src.api.http_client.asyncio.sleep", side_effect=_fail_if_slept),
            self.assertRaises(aiohttp.ClientConnectionError),
        ):
            async with http.request("POST", "https://gql.twitch.tv/gql", retry_transient=False):
                pass
        self.assertEqual(session.calls, 1)


def _loop_client() -> Twitch:
    client = Twitch.__new__(Twitch)
    client._state = State.IDLE
    client._state_change = __import__("asyncio").Event()
    client._twitch_outage_backoff = ExponentialBackoff(base=2, maximum=600, variance=0)
    client.gui = SimpleNamespace(  # type: ignore[assignment]
        status=SimpleNamespace(update=MagicMock()),
        print=MagicMock(),
    )
    client._auth_state = SimpleNamespace(  # type: ignore[assignment]
        invalidate=MagicMock(),
        clear=MagicMock(),
    )
    client._run_setup = AsyncMock()  # type: ignore[method-assign]
    return client


class TestInventoryLoopOutage(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._sleeps: list[float] = []

        async def _fast_sleep(delay: float) -> None:
            self._sleeps.append(delay)

        patcher = patch("src.core.client.asyncio.sleep", side_effect=_fast_sleep)
        self.addCleanup(patcher.stop)
        patcher.start()

    async def test_loop_recovers_after_service_errors_and_stays_alive(self):
        client = _loop_client()
        calls = {"n": 0}

        async def _fetch() -> None:
            calls["n"] += 1
            if calls["n"] < 3:
                raise TwitchUnavailableError("DropCampaignDetails: service error")
            client.change_state(State.EXIT)

        client._state_inventory_fetch = _fetch  # type: ignore[method-assign]
        with patch.object(sys, "exit") as exit_mock:
            await client._run()
        exit_mock.assert_not_called()
        self.assertEqual(calls["n"], 3)
        self.assertEqual(self._sleeps, [1, 2])
        self.assertEqual(client._twitch_outage_backoff.steps, 0)
        client._auth_state.invalidate.assert_not_called()
        client._auth_state.clear.assert_not_called()
        status_texts = [call.args[0] for call in client.gui.status.update.call_args_list]
        self.assertIn("Twitch API unavailable, retrying in 1s", status_texts)
        self.assertIn("Twitch API unavailable, retrying in 2s", status_texts)

    async def test_loop_keeps_backing_off_on_indefinite_failure(self):
        client = _loop_client()
        calls = {"n": 0}

        async def _fetch() -> None:
            calls["n"] += 1
            # Stop the test ourselves after several outage cycles. The error never
            # escapes, and nothing here asks the process to exit.
            if calls["n"] > 6:
                client.change_state(State.EXIT)
                return
            raise TwitchUnavailableError("ViewerDropsDashboard: service error")

        client._state_inventory_fetch = _fetch  # type: ignore[method-assign]
        with patch.object(sys, "exit") as exit_mock:
            await client._run()
        exit_mock.assert_not_called()
        self.assertEqual(calls["n"], 7)
        self.assertEqual(self._sleeps, [1, 2, 4, 8, 16, 32])
        self.assertTrue(all(delay <= 600 for delay in self._sleeps))
        self.assertLess(self._sleeps[0], self._sleeps[-1])
        client._auth_state.invalidate.assert_not_called()
        client._auth_state.clear.assert_not_called()
        client.gui.status.update.assert_any_call("Twitch API unavailable, retrying in 32s")

    async def test_auth_error_still_propagates_out_of_the_loop(self):
        client = _loop_client()

        async def _fetch() -> None:
            raise GQLException("Unauthorized: token expired")

        client._state_inventory_fetch = _fetch  # type: ignore[method-assign]
        with (
            patch.object(sys, "exit") as exit_mock,
            self.assertRaises(GQLException) as caught,
        ):
            await client._run()
        self.assertNotIsInstance(caught.exception, TwitchUnavailableError)
        self.assertIn("Unauthorized", str(caught.exception))
        self.assertEqual(self._sleeps, [])
        exit_mock.assert_not_called()
        client._auth_state.invalidate.assert_not_called()
        client._auth_state.clear.assert_not_called()
        client.gui.status.update.assert_not_called()


class TestOutageHandlers(unittest.IsolatedAsyncioTestCase):
    async def test_online_delay_logs_an_outage_instead_of_escaping(self):
        channel = SimpleNamespace(name="example", _pending_stream_up=object())

        async def _update_stream() -> bool:
            raise TwitchUnavailableError("service error")

        channel.update_stream = _update_stream
        with patch("src.models.channel.asyncio.sleep", new=AsyncMock()):
            await Channel._online_delay(channel)
        self.assertIsNone(channel._pending_stream_up)

    async def test_drop_handler_schedules_inventory_fetch_on_outage(self):
        twitch = SimpleNamespace(change_state=MagicMock())
        drop = SimpleNamespace(
            update_claim=MagicMock(),
            claim=AsyncMock(side_effect=TwitchUnavailableError("service error")),
            display=MagicMock(),
            campaign=SimpleNamespace(),
        )
        twitch.get_drop = MagicMock(return_value=drop)
        twitch.watching_channel = SimpleNamespace(get_with_default=MagicMock(return_value=None))
        handler = MessageHandlerService.__new__(MessageHandlerService)
        handler._twitch = twitch  # type: ignore[assignment]
        await handler.process_drops(
            1,
            {"type": "drop-claim", "data": {"drop_id": "d1", "drop_instance_id": "c1"}},
        )
        twitch.change_state.assert_called_once_with(State.INVENTORY_FETCH)

    async def test_notification_delete_schedules_inventory_fetch_on_outage(self):
        twitch = SimpleNamespace(
            change_state=MagicMock(),
            gql_request=AsyncMock(side_effect=TwitchUnavailableError("service error")),
        )
        handler = MessageHandlerService.__new__(MessageHandlerService)
        handler._twitch = twitch  # type: ignore[assignment]
        await handler.process_notifications(
            1,
            {
                "type": "create-notification",
                "data": {
                    "notification": {
                        "type": "user_drop_reward_reminder_notification",
                        "id": "n1",
                    }
                },
            },
        )
        twitch.change_state.assert_called_with(State.INVENTORY_FETCH)
        self.assertGreaterEqual(twitch.change_state.call_count, 1)


class TestUnavailableStatusText(unittest.TestCase):
    def test_english_template_is_used(self):
        self.assertEqual(
            _twitch_unavailable_message(9),
            "Twitch API unavailable, retrying in 9s",
        )

    def test_missing_translation_falls_back_to_english(self):
        with patch("src.core.client._") as translator:
            translator.t = {"gui": {"status": {}}}
            self.assertEqual(
                _twitch_unavailable_message(4),
                "Twitch API unavailable, retrying in 4s",
            )
