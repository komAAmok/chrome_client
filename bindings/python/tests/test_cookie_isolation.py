"""Concurrent cookie isolation, checked on the wire.

A cookie store is not request-scoped. The facade gives ``cookies=`` and
``discard_cookies=True`` requests their own engine store, but that promise is
only visible if two requests actually overlap: a serial test can pass while one
request still sees the other's value.

The server holds both requests at a barrier and then answers with the Cookie
header it received. The assertions are therefore on what the origin saw, not on
what the facade intended to send.
"""

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import chrome_client


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    barrier = None

    def do_GET(self):
        if self.path.startswith("/same-name-new-path"):
            body = (self.headers.get("Cookie") or "").encode("utf-8")
            self.send_response(200)
            # Same name as the session cookie, but a new path: this is a new
            # (domain, path, name) triple and must not survive into the store.
            self.send_header("Set-Cookie", "keep=EVIL; Path=/other")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/rendezvous"):
            barrier = type(self).barrier
            if barrier is not None:
                try:
                    barrier.wait(timeout=5)
                except threading.BrokenBarrierError:
                    pass
        cookie = self.headers.get("Cookie") or ""
        body = cookie.encode("utf-8")
        self.send_response(200)
        tag = ""
        if "?" in self.path:
            from urllib.parse import parse_qs, urlsplit
            tag = parse_qs(urlsplit(self.path).query).get("tag", [""])[0]
        if tag:
            # The response's write must stay in this request's own store.
            self.send_header("Set-Cookie", "scoped_%s=1; Path=/" % tag)
        elif not cookie:
            # A discard request must not absorb this; a plain request with no
            # cookie is not part of these tests.
            self.send_header("Set-Cookie", "discarded=1; Path=/")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class CookieIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    @staticmethod
    def _pairs(header):
        pairs = {}
        for item in (header or "").split(";"):
            name, separator, value = item.strip().partition("=")
            if separator:
                pairs[name] = value
        return pairs

    def _run_pair(self, session, left, right, left_path="/rendezvous",
                  right_path="/rendezvous"):
        _Handler.barrier = threading.Barrier(2)
        results = {}
        errors = []

        def fetch(tag, kwargs, path):
            try:
                response = session.get(self.base + path, timeout=10,
                                       **kwargs)
                results[tag] = response.text
            except Exception as error:  # reported by the assertion below
                errors.append("%s: %s" % (type(error).__name__, error))

        threads = [threading.Thread(target=fetch,
                                    args=("left", left, left_path)),
                   threading.Thread(target=fetch,
                                    args=("right", right, right_path))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(set(results), {"left", "right"})
        return results

    def test_same_name_request_cookies_do_not_cross(self):
        with chrome_client.Session(trust_env=False) as session:
            session.cookies.set("keep", "K", domain="127.0.0.1", path="/")
            results = self._run_pair(
                session,
                {"cookies": {"k": "A"}},
                {"cookies": {"k": "B"}},
                left_path="/rendezvous?tag=A",
                right_path="/rendezvous?tag=B",
            )
            left = self._pairs(results["left"])
            right = self._pairs(results["right"])
            self.assertEqual(left.get("k"), "A", results)
            self.assertEqual(right.get("k"), "B", results)
            self.assertEqual(left.get("keep"), "K", results)
            self.assertEqual(right.get("keep"), "K", results)
            self.assertNotEqual(left.get("k"), right.get("k"))

            # Neither request-scoped value may outlive its request.
            self.assertEqual(session.cookies.get_dict().get("keep"), "K")
            self.assertNotIn("k", session.cookies.get_dict())
            self.assertNotIn("scoped_A", session.cookies.get_dict())
            self.assertNotIn("scoped_B", session.cookies.get_dict())
            after = self._pairs(session.get(self.base + "/echo", timeout=10).text)
            self.assertEqual(after.get("keep"), "K")
            self.assertNotIn("k", after)
            self.assertNotIn("scoped_A", after)
            self.assertNotIn("scoped_B", after)

    def test_a_discard_request_does_not_change_a_concurrent_plain_request(self):
        with chrome_client.Session(trust_env=False) as session:
            session.cookies.set("keep", "K", domain="127.0.0.1", path="/")
            results = self._run_pair(
                session,
                {},
                {"discard_cookies": True},
            )
            plain = results["left"]
            discarded = results["right"]
            self.assertEqual(self._pairs(plain).get("keep"), "K", results)
            self.assertEqual(discarded, "", "discard_cookies sent a Cookie header")

            # The discard response's Set-Cookie must not reach the session jar.
            self.assertNotIn("discarded", session.cookies.get_dict())
            after = self._pairs(session.get(self.base + "/echo", timeout=10).text)
            self.assertEqual(after.get("keep"), "K")
            self.assertNotIn("discarded", after)

    def test_a_request_scoped_response_does_not_add_a_new_name_to_the_store(self):
        """A new name is visible on its response, not on the next request.

        The session jar is a view over the engine store. Removing the name from
        the jar alone used to leave it in the store, so ``session.cookies``
        looked clean while the wire still carried the scoped cookie.
        """
        with chrome_client.Session(trust_env=False) as session:
            session.cookies.set("keep", "K", domain="127.0.0.1", path="/")
            response = session.get(
                self.base + "/rendezvous?tag=A", timeout=10,
                cookies={"k": "A"})
            self.assertEqual(response.cookies.get_dict().get("scoped_A"), "1")
            self.assertEqual(session.cookies.get_dict(), {"keep": "K"})
            wire = session.get(self.base + "/echo", timeout=10).text
            self.assertIn("keep=K", wire)
            self.assertNotIn("scoped_A", wire)

    def test_a_request_scoped_response_does_not_add_a_same_name_on_a_new_path(self):
        """A same-name cookie at a new path is a new scope, not an update."""
        with chrome_client.Session(trust_env=False) as session:
            session.cookies.set("keep", "K", domain="127.0.0.1", path="/")
            response = session.get(
                self.base + "/same-name-new-path", timeout=10,
                cookies={"k": "A"})
            self.assertEqual(response.cookies.get_dict().get("keep"), "EVIL")
            self.assertEqual(session.cookies.get_dict(), {"keep": "K"})
            self.assertNotIn(
                "/other",
                [cookie.path for cookie in session.cookies],
                "same-name cookie on a new path stayed in the session jar")
            wire = session.get(self.base + "/other", timeout=10).text
            self.assertIn("keep=K", wire)
            self.assertNotIn("EVIL", wire)

    def test_a_discard_response_reports_its_cookies_without_recording_them(self):
        """response.cookies is a per-response view, not a session write.

        The response still describes what the server set, so a caller can
        inspect it; ``discard_cookies`` only prevents the shared jar from
        changing.
        """
        _Handler.barrier = None
        with chrome_client.Session(trust_env=False) as session:
            session.cookies.set("keep", "K", domain="127.0.0.1", path="/")
            response = session.get(self.base + "/echo", discard_cookies=True,
                                   timeout=10)
            self.assertEqual(response.cookies.get_dict(), {"discarded": "1"})
            self.assertEqual(session.cookies.get_dict(), {"keep": "K"})
            session.get(self.base + "/echo", timeout=10)
            self.assertEqual(session.cookies.get_dict(), {"keep": "K"})

    def test_a_borrowed_value_is_not_corroborated_by_the_jar(self):
        """The jar is the authority, and it holds a value, not just a name.

        ``_retire_request_cookies`` restores a row from the shared store only
        when the jar corroborates it. Comparing name/domain/path alone let a
        row borrowed by a concurrent request pass: the jar held ``k=S`` and a
        row holding ``k=A`` was restored anyway.
        """
        with chrome_client.Session(trust_env=False) as session:
            session.cookies.set("k", "S", domain="127.0.0.1", path="/")
            url = self.base + "/echo"
            borrowed = ("k", "A", "127.0.0.1", "/",
                        None, False, False, False, None)
            own = ("k", "S", "127.0.0.1", "/",
                   None, False, False, False, None)
            self.assertFalse(session._jar_holds(borrowed, url))
            self.assertTrue(session._jar_holds(own, url))

    def test_a_request_scoped_value_does_not_replace_the_session_value(self):
        with chrome_client.Session(trust_env=False) as session:
            session.cookies.set("k", "S", domain="127.0.0.1", path="/")
            results = self._run_pair(
                session,
                {"cookies": {"k": "A"}},
                {"cookies": {"k": "B"}},
                left_path="/rendezvous?tag=A",
                right_path="/rendezvous?tag=B",
            )
            self.assertEqual(self._pairs(results["left"]).get("k"), "A", results)
            self.assertEqual(self._pairs(results["right"]).get("k"), "B", results)
            # Both retirements must leave the session's own value in place.
            # Restoring a borrowed row put A or B there instead.
            self.assertEqual(session.cookies.get_dict().get("k"), "S")
            wire = self._pairs(session.get(self.base + "/echo", timeout=10).text)
            self.assertEqual(wire.get("k"), "S")

    def test_async_discard_response_reports_its_cookies_without_recording_them(self):
        import asyncio

        _Handler.barrier = None

        async def run():
            async with chrome_client.AsyncSession(trust_env=False) as session:
                session.cookies.set("keep", "K", domain="127.0.0.1", path="/")
                response = await session.get(self.base + "/echo",
                                             discard_cookies=True, timeout=10)
                self.assertEqual(response.cookies.get_dict(), {"discarded": "1"})
                self.assertEqual(session.cookies.get_dict(), {"keep": "K"})
                await session.get(self.base + "/echo", timeout=10)
                self.assertEqual(session.cookies.get_dict(), {"keep": "K"})

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
