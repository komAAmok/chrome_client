# coding=utf-8
"""Locks the body-lifetime budget added as ``max_active_streams``.

``max_clients`` stops covering a streaming request when its response head
arrives.  These tests drive the server to prove that the new budget does not
stop there: a stream holds a slot until EOF, ``aclose()`` or cancellation.
"""
import asyncio
import unittest
from unittest import mock

import chrome_client

from test_max_clients_gate import _Fixture


class StreamActiveBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = _Fixture()

    @classmethod
    def tearDownClass(cls):
        cls.fixture.stop()

    @staticmethod
    def run_async(coro):
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    def test_a_stream_holds_its_slot_until_the_body_is_closed(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                first = await session.get(self.fixture.base + "/first",
                                          stream=True)
                second = asyncio.ensure_future(
                    session.get(self.fixture.base + "/second", stream=True))
                await asyncio.sleep(0.15)
                self.assertFalse(second.done(),
                                 "the second stream got its headers while the "
                                 "first body was still open")
                self.assertEqual(self.fixture._state()["now"], 1,
                                 "the server saw two body phases under a "
                                 "max_active_streams=1 budget")
                await first.aclose()
                second_response = await asyncio.wait_for(second, timeout=4.0)
                await second_response.aclose()

        self.run_async(run())

    def test_the_slot_is_released_at_eof(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                first = await session.get(self.fixture.base + "/eof",
                                          stream=True)
                async for _ in first.aiter_content(65536):
                    pass
                second = await asyncio.wait_for(
                    session.get(self.fixture.base + "/after-eof", stream=True),
                    timeout=4.0)
                await second.aclose()

        self.run_async(run())

    def test_a_cancelled_waiter_does_not_leak_the_slot(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                first = await session.get(self.fixture.base + "/holder",
                                          stream=True)
                waiting = asyncio.ensure_future(
                    session.get(self.fixture.base + "/waiting", stream=True))
                await asyncio.sleep(0.10)
                self.assertFalse(waiting.done())
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                await first.aclose()
                third = await asyncio.wait_for(
                    session.get(self.fixture.base + "/third", stream=True),
                    timeout=4.0)
                await third.aclose()

        self.run_async(run())

    def test_a_failed_request_releases_the_slot(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                with self.assertRaises(chrome_client.RequestException):
                    await session.get("http://127.0.0.1:1/", stream=True)
                response = await asyncio.wait_for(
                    session.get(self.fixture.base + "/after-failure", stream=True),
                    timeout=4.0)
                await response.aclose()

        self.run_async(run())

    def test_timeout_before_headers_releases_the_slot(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                with self.assertRaises(chrome_client.RequestException):
                    await session.get(self.fixture.base + "/stall",
                                      stream=True, timeout=0.2)
                response = await asyncio.wait_for(
                    session.get(self.fixture.base + "/after-timeout",
                                stream=True), timeout=4.0)
                await response.aclose()

        self.run_async(run())

    def test_response_construction_failure_releases_the_slot(self):
        self.fixture.drain()

        async def boom(*args, **kwargs):
            raise RuntimeError("synthetic response construction failure")

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                with mock.patch.object(chrome_client.AsyncSession,
                                       "_perform_on_slot", boom):
                    with self.assertRaises(RuntimeError):
                        await session.get(self.fixture.base + "/boom",
                                          stream=True)
                response = await asyncio.wait_for(
                    session.get(self.fixture.base + "/after-construction",
                                stream=True), timeout=4.0)
                await response.aclose()

        self.run_async(run())

    def test_response_limit_releases_the_slot(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                response = await session.get(
                    self.fixture.base + "/too-large", stream=True,
                    max_response_bytes=1024)
                with self.assertRaises(chrome_client.ResponseTooLarge):
                    async for _ in response.aiter_content(65536):
                        pass
                response = await asyncio.wait_for(
                    session.get(self.fixture.base + "/after-limit",
                                stream=True), timeout=4.0)
                await response.aclose()

        self.run_async(run())

    def test_half_read_close_releases_the_slot(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                response = await session.get(
                    self.fixture.base + "/half-read", stream=True)
                async for _ in response.aiter_content(65536):
                    break
                await response.aclose()
                response = await asyncio.wait_for(
                    session.get(self.fixture.base + "/after-half-read",
                                stream=True), timeout=4.0)
                await response.aclose()

        self.run_async(run())

    def test_duplicate_close_releases_the_slot_once(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                response = await session.get(
                    self.fixture.base + "/close-twice", stream=True)
                await response.aclose()
                await response.aclose()
                response = await asyncio.wait_for(
                    session.get(self.fixture.base + "/after-double-close",
                                stream=True), timeout=4.0)
                await response.aclose()

        self.run_async(run())

    def test_buffered_requests_ignore_the_stream_budget(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1) as session:
                await asyncio.gather(
                    session.get(self.fixture.base + "/buffered-a"),
                    session.get(self.fixture.base + "/buffered-b"))

        self.run_async(run())
        self.assertEqual(self.fixture.peak_now(), 2,
                         "max_active_streams must not cap buffered requests")

    def test_the_sync_session_does_not_accept_the_async_stream_budget(self):
        with self.assertRaises(TypeError):
            chrome_client.Session(max_active_streams=1)

    def test_a_non_positive_budget_is_rejected(self):
        with self.assertRaises(ValueError):
            chrome_client.AsyncSession(max_active_streams=0)


if __name__ == "__main__":
    unittest.main()
