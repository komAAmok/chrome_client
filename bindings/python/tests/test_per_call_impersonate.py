"""Per-call ``impersonate=`` must change the whole profile, headers included.

Measured before ``_prepare_call`` stamped the profile onto the Request: on a
session with no profile, ``get(url, impersonate="chrome_158")`` ran Chrome 158
TLS (its engine key equalled the constructor path's) and sent four bare
headers; on ``Session(impersonate="chrome_155")`` the same call sent
chrome_155's headers on a chrome_158 engine. The per-call value reached the
options and the engine, but ``_browser_headers`` reads the profile off the
Request, so the captured set never saw it. The module-level API had been
routed around that -- ``impersonate`` in ``api._SESSION_ONLY``, a private
session and a fresh Chromium context per call, 8.60 ms/req against 2.66 for
the shared session -- instead of through it.

Every assertion decodes the wire through an echo server. None inspects the
option dictionaries: the bug was exactly that the dictionaries were right and
the wire was not.
"""
import asyncio
import json
import threading
import unittest
from unittest import mock

try:
    from http.server import ThreadingHTTPServer
except ImportError:  # Python 3.6
    from socketserver import ThreadingMixIn
    from http.server import HTTPServer

    class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

from http.server import BaseHTTPRequestHandler

import chrome_client
from chrome_client._python_impl import api
from chrome_client._python_impl.impersonate import LATEST_CHROME

NEW = "chrome_%d" % LATEST_CHROME
OLD = "chrome_%d" % (LATEST_CHROME - 3)

#: Fields only the captured set carries. The bare transport sends none of them,
#: so their presence is what "the profile reached the headers" means.
CAPTURED = ("sec-ch-ua", "Sec-Fetch-Dest", "Accept-Language",
            "Upgrade-Insecure-Requests")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    hits = 0

    def _send(self, body, extra=()):
        self.send_response(200)
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        Handler.hits += 1
        if self.path.startswith("/set-cookie"):
            return self._send(b"ok", [("Set-Cookie", "sid=ABC; Path=/")])
        if self.path.startswith("/echo-cookie"):
            return self._send(repr(self.headers.get("Cookie")).encode(),
                              [("Content-Type", "text/plain")])
        items = [[k, v] for k, v in self.headers.items()]
        self._send(json.dumps(items).encode(), [("Content-Type", "application/json")])

    def log_message(self, *_args):
        pass


def wire(response):
    """The ordered header list the server saw, as sent."""
    return [[k, v] for k, v in response.json()]


def names(response):
    return [k for k, _ in wire(response)]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d/" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    @staticmethod
    def run_async(coro):
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    def setUp(self):
        # Module-level tests count engine builds; start from a fresh shared
        # session so another test's slots cannot be credited to this one.
        api.close_shared_session()

    def tearDown(self):
        api.close_shared_session()


class PerCallProfileHeaders(Base):
    def test_auth_cannot_change_engine_after_headers_are_prepared(self):
        def change_default(session):
            def apply(request):
                session.impersonate = 'edge_159'
                return request
            return apply

        async def run():
            async with chrome_client.AsyncSession(
                    impersonate='chrome_97', trust_env=False) as session:
                expected = wire(await session.get(self.url))
                result = await session.get(self.url, auth=change_default(session))
                self.assertEqual(wire(result), expected)
                self.assertEqual(session.stats['builds'], 1)
                self.assertNotEqual(wire(await session.get(self.url)), expected)

        self.run_async(run())
        with chrome_client.Session(impersonate='chrome_97', trust_env=False) as session:
            expected = wire(session.get(self.url))
            result = session.get(self.url, auth=change_default(session))
            self.assertEqual(wire(result), expected)
            self.assertEqual(session.stats['builds'], 1)
            self.assertNotEqual(wire(session.get(self.url)), expected)

    def test_conflicting_prepared_identity_is_refused_before_io(self):
        with chrome_client.Session(impersonate='chrome_97', trust_env=False) as source:
            prepared = source.prepare_request(chrome_client.Request('GET', self.url))
            expected = wire(source.get(self.url))
            self.assertEqual(wire(source.send(prepared.copy(), impersonate='CHROME-97')),
                             expected)
            before = Handler.hits
            with self.assertRaises(chrome_client.ImpersonateError):
                source.send(prepared.copy(), impersonate='edge_159')
            self.assertEqual(Handler.hits, before)

        async def run():
            async with chrome_client.AsyncSession(trust_env=False, platform='linux') as session:
                with self.assertRaises(chrome_client.ImpersonateError):
                    await session.send(prepared.copy())
                self.assertEqual(session.stats['inflight'], 0)

        self.run_async(run())
        self.assertEqual(Handler.hits, before)

    def test_session_removal_survives_unrelated_headers_and_cache_hits(self):
        profiles = ('chrome_159', 'chrome_158', 'edge_159', 'brave_121')

        def check(response, restored):
            fields = [(k.lower(), v) for k, v in wire(response)]
            self.assertEqual([v for k, v in fields if k == 'sec-fetch-user'],
                             ['?1'] if restored else [])
            self.assertIn(('x-client', 'test'), fields)

        def cases():
            for profile in profiles * 2:
                for restored in (False, True):
                    headers = {'X-Client': 'test'}
                    if restored:
                        headers['Sec-Fetch-User'] = '?1'
                    yield profile, headers, restored

        options = dict(trust_env=False, headers={'Sec-Fetch-User': None})
        with chrome_client.Session(**options) as session:
            for profile, headers, restored in cases():
                with self.subTest(mode='sync', profile=profile, restored=restored):
                    check(session.get(self.url, impersonate=profile, headers=headers),
                          restored)

        async def run():
            async with chrome_client.AsyncSession(**options) as session:
                async def one(index, profile, headers, restored):
                    result = await session.get(self.url + '?n=%d' % index,
                                               impersonate=profile, headers=headers)
                    check(result, restored)

                await asyncio.gather(*(one(i, *case) for i, case in enumerate(cases())))

        self.run_async(run())

    def test_resending_a_prepared_override_keeps_the_engine_identity(self):
        # A legacy Chrome block already contains a UA, which can hide a
        # different engine under apparently correct HTTP/1.1 headers. Check
        # the actual selected engine too. The family UA comes from Core.
        profiles = ('chrome_97', 'edge_159', '')

        def check(session, first, again):
            self.assertEqual(wire(again), wire(first))
            self.assertEqual(session.stats['builds'], 1)

        async def run(profile):
            async with chrome_client.AsyncSession(trust_env=False) as session:
                first = await session.get(self.url, impersonate=profile)
                again = await session.send(first.request.copy())
                check(session, first, again)

        for profile in profiles:
            with self.subTest(mode='sync', profile=profile), \
                    chrome_client.Session(trust_env=False) as session:
                first = session.get(self.url, impersonate=profile)
                check(session, first, session.send(first.request.copy()))
            with self.subTest(mode='async', profile=profile):
                self.run_async(run(profile))

    def test_one_profile_resolution_for_the_headers_and_engine(self):
        class Profile:
            reads = 0

            @property
            def profile(self):
                self.reads += 1
                return 'edge_159' if self.reads == 1 else 'chrome_97'

        with chrome_client.Session(trust_env=False) as session:
            target = Profile()
            result = session.get(self.url, impersonate=target)
            self.assertEqual(target.reads, 1)
            self.assertEqual(wire(result), wire(session.get(self.url, impersonate='edge_159')))
            self.assertEqual(session.stats['builds'], 1)

    def test_per_call_profile_on_a_plain_session_sends_the_captured_set(self):
        """The whole point: per-call impersonate= must inject the captured set.

        Before the fix this sent Host, Connection, User-Agent and
        Accept-Encoding -- Chrome 158 TLS under four bare headers.
        """
        with chrome_client.Session(impersonate="") as plain:
            per_call = wire(plain.get(self.url, impersonate=NEW))
        with chrome_client.Session(impersonate=NEW) as built:
            constructor = wire(built.get(self.url))
        sent = [k for k, _ in per_call]
        for name in CAPTURED:
            self.assertIn(name, sent)
        self.assertEqual(per_call, constructor)

    def test_per_call_profile_overrides_the_session_profile_for_headers(self):
        """session=OLD plus per-call NEW must send NEW's headers, not OLD's.

        Before the fix the headers followed the session while TLS followed the
        per-call profile: chrome_155 headers on a chrome_158 engine.
        """
        with chrome_client.Session(impersonate=OLD) as mixed:
            got = wire(mixed.get(self.url, impersonate=NEW))
        with chrome_client.Session(impersonate=NEW) as fresh:
            want = wire(fresh.get(self.url))
        with chrome_client.Session(impersonate=OLD) as stale_session:
            stale = wire(stale_session.get(self.url))
        self.assertEqual(got, want)
        self.assertNotEqual(got, stale)
        self.assertIn("Chrome/%d.0.0.0" % LATEST_CHROME, dict(got)["User-Agent"])

    def test_a_blank_profile_stays_a_bare_transport(self):
        """The fix must not make a profile-less call look like Chrome."""
        with chrome_client.Session(impersonate="") as plain:
            got = names(plain.get(self.url))
        for name in CAPTURED:
            self.assertNotIn(name, got)

    def test_blank_per_call_disables_the_session_profile_headers(self):
        """``impersonate=""`` is explicit even when the session named a profile.

        Normalising the blank override to None used to make ``_browser_headers``
        read it as "not supplied" and fall back to the session profile: the
        engine went bare while the wire kept Chrome 158's captured block.
        """
        with chrome_client.Session(impersonate=NEW) as session:
            got = names(session.get(self.url, impersonate=""))
        for name in ("sec-ch-ua", "Sec-Fetch-Dest", "Upgrade-Insecure-Requests"):
            self.assertNotIn(name, got)

    def test_async_blank_per_call_claim_is_refused_by_profile_policy(self):
        """The async send path must give the blank override the same meaning."""
        async def run():
            async with chrome_client.AsyncSession(
                    impersonate=NEW, header_policy="profile") as session:
                with self.assertRaises(chrome_client.UnsupportedFeature):
                    await session.get(self.url, impersonate="")

        self.run_async(run())

    def test_async_per_call_profile_matches_the_sync_wire(self):
        """Both sessions pass through _prepare_call; the wire must agree."""
        with chrome_client.Session(impersonate=NEW) as built:
            want = wire(built.get(self.url))

        async def run():
            async with chrome_client.AsyncSession(impersonate="") as session:
                return wire(await session.get(self.url, impersonate=NEW))

        self.assertEqual(self.run_async(run()), want)

    def test_hand_built_prepared_request_keeps_the_session_profile(self):
        """send() has no options to stamp from; the session profile still applies."""
        with chrome_client.Session(impersonate=NEW) as session:
            prepared = session.prepare_request(
                chrome_client.Request("GET", self.url))
            got = wire(session.send(prepared))
        with chrome_client.Session(impersonate=NEW) as built:
            want = wire(built.get(self.url))
        self.assertEqual(got, want)

    def test_bad_per_call_profile_is_rejected_before_anything_is_sent(self):
        """Normalising at the new site keeps the existing refusal, and keeps it
        ahead of the request: the server sees nothing."""
        before = Handler.hits
        with chrome_client.Session() as plain:
            with self.assertRaises(chrome_client.ImpersonateError):
                plain.get(self.url, impersonate="chrome")
        self.assertEqual(Handler.hits, before)


class ModuleLevelImpersonate(Base):
    def test_runs_on_the_shared_session_and_caches_the_profile(self):
        """No private session; the profile's engine is built once, then reused.

        Before: impersonate sat in api._SESSION_ONLY, so every module-level
        call built a private Session and a fresh Chromium context.
        """
        shared = api.shared_session()
        with chrome_client.Session(impersonate=NEW) as built:
            want = wire(built.get(self.url))
        before = shared.stats
        with mock.patch.object(api, "Session",
                               side_effect=AssertionError("private session built")):
            first = wire(api.get(self.url, impersonate=NEW))
            after_first = shared.stats
            second = wire(api.get(self.url, impersonate=NEW))
        self.assertEqual(first, want)
        self.assertEqual(second, want)
        self.assertEqual(after_first["builds"], before["builds"] + 1)
        self.assertEqual(shared.stats["builds"], after_first["builds"])
        self.assertEqual(shared.stats["hits"], after_first["hits"] + 1)

    def test_seeds_the_session_jar_into_a_new_profile_slot(self):
        """A cookie set under one profile is sent under another at module level.

        Module-level calls share the jar. The per-profile engine slot starts
        empty, and _seed_store_from_jar is what carries the cookie over.
        """
        api.get(self.url + "set-cookie", impersonate=OLD)
        echoed = api.get(self.url + "echo-cookie", impersonate=NEW).text
        self.assertIn("sid=ABC", echoed)


if __name__ == "__main__":
    unittest.main()
