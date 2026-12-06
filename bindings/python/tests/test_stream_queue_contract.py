"""Locks the caller-side bounded queue contract around ``AsyncSession``.

The library deliberately has no ``max_pending``: a second semaphore cannot stop
``asyncio.gather()`` from creating every task first.  The supported shape is a
fixed worker count plus a bounded ``asyncio.Queue``.  These tests exercise that
shape against the same slow-body fixture used by the max-active-stream tests:

* 16 workers + queue 32 turn 128 requests into 16 active bodies, with the
  remaining work waiting in the queue rather than in the transport;
* a rejection policy reports queue-full separately from network errors, and a
  later batch still runs after the first one drains;
* cancelling a producer while it is waiting for queue room does not consume a
  slot or body, and the next batch still runs.

The timings are recorded but only bounded loosely: this is a contract test, not
a performance benchmark.  ``tools``/``docs`` carry the measured numbers.
"""
import asyncio
import time
import unittest

import chrome_client

from test_max_clients_gate import _Fixture


class _Dispatcher(object):
    """Fixed workers + bounded queue over the public ``AsyncSession`` API."""

    def __init__(self, session, fixture, workers=16, queue_size=32,
                 policy="wait"):
        self.session = session
        self.fixture = fixture
        self.policy = policy
        self.queue = asyncio.Queue(maxsize=queue_size)
        self.accepted = 0
        self.rejected = 0
        self.completed = 0
        self.errors = []
        self.queue_peak = 0
        self.queue_wait_s = []
        self.network_s = []
        self.tasks = [asyncio.ensure_future(self._worker())
                      for _ in range(workers)]

    async def submit(self, path):
        item = (path, time.perf_counter())
        if self.policy == "reject":
            try:
                self.queue.put_nowait(item)
            except asyncio.QueueFull:
                self.rejected += 1
                return False
        else:
            await self.queue.put(item)
        self.accepted += 1
        self.queue_peak = max(self.queue_peak, self.queue.qsize())
        return True

    async def _worker(self):
        while True:
            item = await self.queue.get()
            if item is None:
                self.queue.task_done()
                return
            path, queued_at = item
            started = time.perf_counter()
            self.queue_wait_s.append(started - queued_at)
            try:
                response = await self.session.get(
                    self.fixture.base + path, stream=True)
                total = 0
                async for chunk in response.aiter_content(65536):
                    total += len(chunk)
                    await asyncio.sleep(0.005)
                await response.aclose()
                if total != self.fixture.CHUNKS * self.fixture.CHUNK:
                    raise AssertionError("short body: %d" % total)
                self.completed += 1
            except Exception as error:  # the test asserts this stays empty
                self.errors.append("%s: %s" % (type(error).__name__, error))
            finally:
                self.network_s.append(time.perf_counter() - started)
                self.queue.task_done()

    async def close(self):
        for _ in self.tasks:
            await self.queue.put(None)
        await asyncio.gather(*self.tasks)


class StreamQueueContractTests(unittest.TestCase):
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

    def _session(self):
        return chrome_client.AsyncSession(
            max_clients=32, max_active_streams=16,
            max_sockets_per_group=16, http_version="v1")

    async def _small_batch(self, session, prefix):
        dispatcher = _Dispatcher(session, self.fixture, workers=4, queue_size=4)
        for index in range(8):
            self.assertTrue(await dispatcher.submit(
                "/%s?i=%d" % (prefix, index)))
        await dispatcher.close()
        return dispatcher

    def test_wait_policy_holds_active_at_16_with_32_waiting(self):
        self.fixture.drain()

        async def run():
            async with self._session() as session:
                dispatcher = _Dispatcher(session, self.fixture,
                                         workers=16, queue_size=32)
                for index in range(128):
                    self.assertTrue(await dispatcher.submit(
                        "/wait?i=%d" % index))
                await dispatcher.close()
                peak = self.fixture.peak_now()
                self.fixture.drain()
                self.assertEqual(session.stats["inflight"], 0)
                self.assertEqual(session._stream_gate._value, session.max_active_streams)
                self.assertTrue(dispatcher.queue.empty())
                later = await self._small_batch(session, "after-wait")
                return dispatcher, peak, later

        dispatcher, peak, later = self.run_async(run())
        self.assertEqual(dispatcher.accepted, 128)
        self.assertEqual(dispatcher.rejected, 0)
        self.assertEqual(dispatcher.completed, 128)
        self.assertEqual(dispatcher.errors, [])
        self.assertLessEqual(dispatcher.queue_peak, 32)
        self.assertLessEqual(peak, 16,
                             "the active stream budget was exceeded")
        self.assertGreater(peak, 0)
        self.assertTrue(any(wait > 0.05 for wait in dispatcher.queue_wait_s),
                        "no request waited for queue room")
        self.assertEqual(later.completed, 8)
        self.assertEqual(later.errors, [])

    def test_reject_policy_keeps_rejections_out_of_network_errors(self):
        self.fixture.drain()

        async def run():
            async with self._session() as session:
                dispatcher = _Dispatcher(session, self.fixture, workers=16,
                                         queue_size=32, policy="reject")
                for index in range(128):
                    await dispatcher.submit("/reject?i=%d" % index)
                await dispatcher.close()
                peak = self.fixture.peak_now()
                self.fixture.drain()
                self.assertEqual(session.stats["inflight"], 0)
                self.assertEqual(session._stream_gate._value, session.max_active_streams)
                self.assertTrue(dispatcher.queue.empty())
                later = await self._small_batch(session, "after-reject")
                return dispatcher, peak, later

        dispatcher, peak, later = self.run_async(run())
        self.assertGreater(dispatcher.rejected, 0)
        self.assertLessEqual(dispatcher.accepted, 48)
        self.assertEqual(dispatcher.accepted + dispatcher.rejected, 128)
        self.assertEqual(dispatcher.completed, dispatcher.accepted)
        self.assertEqual(dispatcher.errors, [])
        self.assertLessEqual(dispatcher.queue_peak, 32)
        self.assertLessEqual(peak, 16)
        self.assertEqual(later.completed, 8)
        self.assertEqual(later.errors, [])

    def test_cancelling_a_producer_waiting_for_queue_room_is_clean(self):
        self.fixture.drain()

        async def run():
            async with chrome_client.AsyncSession(
                    max_clients=32, max_active_streams=1,
                    max_sockets_per_group=1, http_version="v1") as session:
                dispatcher = _Dispatcher(session, self.fixture, workers=1,
                                         queue_size=1)
                self.assertTrue(await dispatcher.submit("/holder"))
                second = asyncio.ensure_future(dispatcher.submit("/queued"))
                self.assertTrue(await second)
                third = asyncio.ensure_future(dispatcher.submit("/waiting"))
                await asyncio.sleep(0.05)
                third.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await third
                await dispatcher.close()
                peak = self.fixture.peak_now()
                self.fixture.drain()
                self.assertEqual(session.stats["inflight"], 0)
                self.assertEqual(session._stream_gate._value, session.max_active_streams)
                self.assertTrue(dispatcher.queue.empty())
                later = await self._small_batch(session, "after-cancel")
                return dispatcher, peak, later

        dispatcher, peak, later = self.run_async(run())
        self.assertEqual(dispatcher.accepted, 2)
        self.assertEqual(dispatcher.rejected, 0)
        self.assertEqual(dispatcher.completed, 2)
        self.assertEqual(dispatcher.errors, [])
        self.assertLessEqual(peak, 1)
        self.assertEqual(later.completed, 8)
        self.assertEqual(later.errors, [])


if __name__ == "__main__":
    unittest.main()
