"""A failed notification must not discard other requests in a Core batch."""

import queue
import time
import unittest

from chrome_client._python_impl.engine import EngineConfig


class _QueuedLoop(object):
    def __init__(self):
        self.callbacks = queue.Queue()

    def call_soon_threadsafe(self, callback, *args):
        self.callbacks.put((callback, args))


class BatchWakeupTests(unittest.TestCase):
    def test_detach_releases_a_queued_callback_before_the_loop_resumes(self):
        import weakref

        engine = EngineConfig().build()
        if not hasattr(engine, "set_wakeup_batch"):
            self.skipTest("this extension uses direct per-request notifications")
        loop = _QueuedLoop()
        engine.set_wakeup_batch(loop, lambda *_args: None)
        request = engine.request("GET", "http://127.0.0.1:1/", timeout=2)

        def notify():
            self.fail("detached notification ran")

        observer = weakref.ref(notify)
        request.start_async(loop, notify)
        del notify
        try:
            callback, args = loop.callbacks.get(timeout=5)
        finally:
            request.detach_callback()
        self.assertIsNone(observer())
        callback(*args)

    def test_callback_failure_does_not_skip_other_pending_requests(self):
        engine = EngineConfig().build()
        if not hasattr(engine, "set_wakeup_batch"):
            self.skipTest("this extension uses direct per-request notifications")
        loop = _QueuedLoop()
        engine.set_wakeup_batch(loop, lambda *_args: None)
        seen = []

        def fail():
            seen.append("first")
            raise ValueError("notification failed")

        def succeed():
            seen.append("second")

        # A refused loopback port reaches terminal state without an external
        # endpoint. Hold the loop callback until both notifications are ready.
        requests = [engine.request("GET", "http://127.0.0.1:1/%d" % index,
                                   timeout=2) for index in range(2)]
        try:
            requests[0].start_async(loop, fail)
            callback, args = loop.callbacks.get(timeout=5)
            requests[1].start_async(loop, succeed)
            deadline = time.monotonic() + 5
            while not all(request.is_finished() for request in requests):
                self.assertLess(time.monotonic(), deadline, "native requests stalled")
                time.sleep(0.001)
            # These synchronous Core calls fence the completion task and the
            # batch flush it posts; the second notification is now queued.
            engine.clear_cookies()
            engine.clear_cookies()
            with self.assertRaisesRegex(ValueError, "notification failed"):
                callback(*args)
            self.assertEqual(seen, ["first", "second"])
            self.assertTrue(loop.callbacks.empty(), "Core batches did not coalesce")
        finally:
            for request in requests:
                request.detach_callback()


if __name__ == "__main__":
    unittest.main()
