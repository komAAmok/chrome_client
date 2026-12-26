"""Boundary tests for the shared internal request-execution layer.

The refactor deliberately keeps two drivers: ``Session`` blocks and
``AsyncSession`` waits on native wakeups.  What it shares is the work after a
lease has been pinned -- cookie resolution on that slot, lease rebinding,
per-request certificates, native request construction, final response assembly,
and one-shot retirement.  These tests pin the boundary rather than the
implementation: both drivers must go through it, while the module-level API and
its shared session must keep the semantics callers already observe.
"""

import asyncio
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import chrome_client
from chrome_client._python_impl import api
from chrome_client._python_impl import sessions as sessions_module


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path.startswith("/redirect-set-cookie"):
            self.send_response(302)
            self.send_header("Location", "/echo-cookie")
            self.send_header("Set-Cookie", "hop=1; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = (self.headers.get("Cookie") or "").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class ModuleLevelSemanticsTests(unittest.TestCase):
    """The module-level API keeps sharing one session, as before."""

    def test_sync_module_api_rejects_async_only_limits(self):
        with chrome_client.Session() as shared:
            with mock.patch.object(api, "shared_session", return_value=shared):
                for name in ("max_clients", "max_active_streams"):
                    with self.subTest(option=name):
                        with self.assertRaisesRegex(TypeError, name):
                            api.request("GET", "http://example.test/",
                                        **{name: 4})

    def test_a_supplied_constructor_option_still_builds_a_private_session(self):
        sentinel = object()
        private = mock.MagicMock()
        private.__enter__.return_value = private
        private.request.return_value = sentinel
        with mock.patch.object(api, "Session", return_value=private) as session_type:
            result = api.request("GET", "http://example.test/", trust_env=False)
        self.assertIs(result, sentinel)
        # False is a supplied value, not "absent": it must reach the
        # constructor rather than silently reverting to the shared default.
        session_type.assert_called_once_with(trust_env=False)
        private.request.assert_called_once_with("GET", "http://example.test/")
        private.__exit__.assert_called_once()

    def test_none_constructor_option_is_consumed_without_a_private_session(self):
        shared = mock.Mock()
        with mock.patch.object(api, "shared_session", return_value=shared):
            api.request("GET", "http://example.test/", base_url=None)
        shared.request.assert_called_once_with("GET", "http://example.test/")

    def test_close_shared_session_resets_the_singleton(self):
        shared = mock.Mock()
        with mock.patch.dict(api._shared, {"session": shared, "pid": os.getpid()}):
            api.close_shared_session()
            self.assertIsNone(api._shared["session"])
            self.assertIsNone(api._shared["pid"])
        shared.close.assert_called_once()


class ExecutionLayerRoutingTests(unittest.TestCase):
    """Both drivers use the shared layer; neither loses its own wait model."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        # Let the one-shot engines built by the discard tests finish retiring
        # before the next test file measures process-wide descriptors.
        sessions_module._RETIRED.join()

    @staticmethod
    def run_async(coro):
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    def test_both_drivers_prepare_and_finalize_through_the_shared_layer(self):
        prepared = []
        finalized = []
        original_prepare = sessions_module._RequestExecution.prepare
        original_finalize = sessions_module._RequestExecution.finalize

        def tracking_prepare(execution):
            prepared.append(type(execution.session).__name__)
            return original_prepare(execution)

        def tracking_finalize(execution, *args, **kwargs):
            finalized.append(type(execution.session).__name__)
            return original_finalize(execution, *args, **kwargs)

        with mock.patch.object(sessions_module._RequestExecution, "prepare",
                               tracking_prepare), \
                mock.patch.object(sessions_module._RequestExecution, "finalize",
                                  tracking_finalize):
            with chrome_client.Session(trust_env=False) as session:
                self.assertEqual(session.get(self.base + "/ok").content, b"")
            self.run_async(self._async_get())

        self.assertEqual(prepared, ["Session", "AsyncSession"])
        self.assertEqual(finalized, ["Session", "AsyncSession"])

    async def _async_get(self):
        async with chrome_client.AsyncSession(trust_env=False) as session:
            self.assertEqual((await session.get(self.base + "/ok")).content, b"")

    def test_failed_stream_finalization_releases_the_lease_before_reraising(self):
        # Keep the traceback (and its response) alive. GC must not be needed
        # to let the next request through max_active_streams=1.
        with chrome_client.Session(trust_env=False) as session:
            with mock.patch.object(session, '_finalize', side_effect=ValueError('head')):
                try:
                    session.get(self.base + '/sync', stream=True)
                except ValueError as error:
                    self.assertEqual(str(error), 'head')
                    self.assertEqual(session.stats['inflight'], 0)
                else:
                    self.fail('the finalizer error was lost')

    def test_async_failed_stream_finalization_releases_the_body_budget(self):
        async def run():
            async with chrome_client.AsyncSession(
                    trust_env=False, max_active_streams=1) as session:
                try:
                    with mock.patch.object(session, '_finalize', side_effect=ValueError('head')):
                        await session.get(self.base + '/async', stream=True)
                except ValueError as error:
                    self.assertEqual(str(error), 'head')
                    self.assertEqual(session.stats['inflight'], 0)
                    response = await asyncio.wait_for(
                        session.get(self.base + '/next', stream=True), 2)
                    await response.aclose()
                    self.assertEqual(session._stream_gate._value, 1)
                else:
                    self.fail('the finalizer error was lost')

        self.run_async(run())

    def test_a_streaming_constructor_failure_detaches_the_native_bridge(self):
        def reject():
            raise ValueError('constructor')

        async def run():
            async with chrome_client.AsyncSession(
                    trust_env=False, response_class=reject) as session:
                with mock.patch.object(sessions_module._AsyncState, 'finish',
                                       autospec=True, side_effect=finish) as cleanup:
                    with self.assertRaisesRegex(ValueError, 'constructor'):
                        await session.get(self.base + '/async', stream=True)
                    cleanup.assert_called_once_with(mock.ANY, cancel=True)

        finish = sessions_module._AsyncState.finish
        self.run_async(run())

    def test_hook_failure_gives_the_stream_budget_back_immediately(self):
        def reject(response):
            raise ValueError('response hook')

        async def run():
            async with chrome_client.AsyncSession(
                    trust_env=False, max_active_streams=1) as session:
                try:
                    await session.get(self.base, stream=True, hooks={'response': reject})
                except ValueError as error:
                    self.assertEqual(str(error), 'response hook')
                    self.assertEqual(session.stats['inflight'], 0)
                    self.assertEqual(session._stream_gate._value, 1)
                else:
                    self.fail('the hook error was lost')

        self.run_async(run())

    def test_discard_cookies_still_retires_the_request_scoped_engine(self):
        """The layer retires the one-shot engine once, on both drivers."""
        with chrome_client.Session(trust_env=False) as session:
            session.get(self.base + "/ok")
            before = len(session._engines)
            response = session.get(self.base + "/echo-cookie",
                                   discard_cookies=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(session._engines), before,
                             "a discard engine must not remain cached")

        async def run():
            async with chrome_client.AsyncSession(trust_env=False) as session:
                await session.get(self.base + "/ok")
                before = len(session._engines)
                response = await session.get(self.base + "/echo-cookie",
                                             discard_cookies=True)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(session._engines), before)

        self.run_async(run())

    def test_discard_does_not_mean_cookie_free_for_every_redirect_hop(self):
        """The request does not persist cookies, but a hop still sees its own.

        ``discard_cookies`` starts on an empty engine and does not absorb into
        the Python session.  It is not a per-hop CookieMonster switch: when the
        throwaway engine receives ``302 + Set-Cookie``, the next hop of the same
        request carries it.  Persisting that distinction in a test keeps the
        public wording honest: isolation after the call, not silence on the wire.
        """
        with chrome_client.Session(trust_env=False) as session:
            response = session.get(self.base + "/redirect-set-cookie",
                                   discard_cookies=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text, "hop=1")
            self.assertNotIn("hop", session.cookies.get_dict())


if __name__ == "__main__":
    unittest.main()
