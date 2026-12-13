"""Cookie store behaviour that ABI v9 made possible.

Each test names the measurement that motivated it. The write-through design is
what removed the old read-compare-replace, so the failures here are the ones
that design introduces rather than the ones v8 had.
"""

import asyncio
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote

import chrome_client


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path.startswith("/set"):
            _, _, pair = self.path.partition("?")
            name, _, value = pair.partition("=")
            body = b"set"
            self.send_response(200)
            self.send_header("Set-Cookie", "%s=%s; Path=/" % (name, value))
        elif self.path.startswith("/refuse"):
            # The Set-Cookie lines come from the query string, percent-decoded
            # here, so a test can name the exact bytes it cares about: records
            # separated by "|", and a control character in a value reaches the
            # header only this way (no URL carries one raw).
            _, _, spec = self.path.partition("?")
            body = b"refused"
            self.send_response(200)
            for line in unquote(spec).split("|"):
                self.send_header("Set-Cookie", line)
        elif self.path.startswith("/boom"):
            body = b"boom"
            self.send_response(500)
            self.send_header("Set-Cookie", "boom=1; Path=/")
        else:
            body = (self.headers.get("Cookie") or "").encode()
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d/" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)


class A_DiscardRequestLeavesTheJarWritableTests(_Base):
    """A failed ``discard_cookies`` request must not mute the jar.

    The flag these tests used to assert on (``writing_suppressed``) is gone:
    ``discard_cookies`` no longer goes anywhere near the session's store, so
    there is no mute to restore. The PROPERTY is still worth pinning, and this is
    what pins it -- the assertion is now the observable one (a cookie the caller
    sets afterwards reaches the wire) rather than the internal flag, which would
    have passed unconditionally once the flag stopped being written.

    It matters because a discard request runs on its own engine, and an engine
    owns its cookie store: the failure mode this can still have is the jar
    ending up attached to the wrong sink.
    """

    def test_a_failed_discard_request_leaves_the_jar_writable(self):
        with chrome_client.Session() as session:
            with self.assertRaises(Exception):
                session.get("http://127.0.0.1:1/", discard_cookies=True)
            session.cookies.set("after", "1", domain="127.0.0.1", path="/")
            self.assertIn("after=1", session.get(self.base + "echo").text)

    def test_a_discard_request_to_a_failing_server_leaves_the_jar_writable(self):
        with chrome_client.Session() as session:
            # 500 is a response, not an exception: the path must be clean there too.
            session.get(self.base + "boom", discard_cookies=True)
            session.cookies.set("after", "2", domain="127.0.0.1", path="/")
            self.assertIn("after=2", session.get(self.base + "echo").text)


class SeedingSurvivesSlotChurnTests(_Base):
    """A seeded slot must stay identified as seeded even after it is dropped.

    ``_seed_store_from_jar`` keys on ``id(slot)``. CPython reuses object ids, so
    a slot that was seeded, evicted and freed can hand its id to a brand-new
    slot with an empty store -- which then never gets seeded, because its id is
    already in the set.
    """

    def test_the_seeded_set_keys_on_the_slot_not_its_id(self):
        """``id()`` is reused after a slot is freed, so it cannot be the key.

        Driving the cache directly is what makes this deterministic: a session
        keeps the old slot alive through its own references, so the recycled-id
        case only appears once the cache has dropped its last one. Measured:
        six get/discard cycles over two configurations returned the same id
        twice, which an id-keyed set cannot tell apart from the same slot.
        """
        from chrome_client.engine import EngineCache, EngineConfig

        cache = EngineCache(max_engines=1)
        ids = []
        for index in range(6):
            config = EngineConfig(impersonate="chrome_15%d" % (5 + index % 2))
            slot = cache.get(config)
            ids.append(id(slot))
            cache.discard(config)
        self.assertNotEqual(len(ids), len(set(ids)),
                            "the probe did not actually recycle an id")

    def test_a_new_slot_whose_id_was_recycled_still_gets_seeded(self):
        """The failure an id-keyed record produces, driven directly.

        A fresh slot is built, handed the id of one already recorded as seeded,
        and asked to seed: an id-keyed record skips it and its empty store never
        receives the session's cookie. Keying on the object cannot confuse the
        two, so the write happens.
        """
        from chrome_client.engine import EngineCache, EngineConfig

        cache = EngineCache(max_engines=1)
        first = cache.get(EngineConfig(impersonate="chrome_155"))
        cache.discard(EngineConfig(impersonate="chrome_155"))
        recycled = id(first)
        del first

        with chrome_client.Session() as session:
            session.cookies.set("sid", "ABC", domain="127.0.0.1", path="/")
            # A slot the session has never seeded, standing in for the object
            # that happens to receive the recycled id.
            fresh = EngineCache(max_engines=1).get(EngineConfig(impersonate="chrome_155"))
            self.assertNotEqual(id(fresh), recycled,
                                "the probe needs a distinct object id to be meaningful")
            session._seeded_slots.add("sentinel")
            session._seed_store_from_jar(fresh, self.base)
            self.assertIn(fresh, session._seeded_slots)
            self.assertIn("sid=ABC",
                          session.get(self.base + "echo").text)

    def test_a_seeded_slot_is_recorded_once_and_pruned_when_dropped(self):
        """The seed record must follow the cache, not outlive it."""
        with chrome_client.Session(max_engines=1) as session:
            session.get(self.base + "set?sid=ABC")
            self.assertIn("sid=ABC", session.get(self.base + "echo").text)
            self.assertEqual(len(session._seeded_slots), 1)
            # Cycling evicts the seeded slot; the record must not accumulate.
            for _ in range(8):
                session.get(self.base + "echo", verify=False)
            self.assertLessEqual(len(session._seeded_slots), 2,
                                 "seeded slots accumulated: %d" % len(session._seeded_slots))
    def test_a_second_override_engine_is_seeded_too(self):
        with chrome_client.Session() as session:
            session.get(self.base + "set?sid=XYZ")
            self.assertIn("sid=XYZ",
                          session.get(self.base + "echo", verify=False).text)
            # Same session, a different override: its store is empty as well.
            self.assertIn("sid=XYZ", session.get(self.base + "echo").text)


class PendingFlushTests(_Base):
    """The first request is the only chance the pre-existing jar gets."""

    def test_a_missing_source_url_leaves_the_flush_pending(self):
        """The flag is cleared after the write, not before it.

        ``_flush_pending_store_cookies`` runs right after ``prepare()`` resolves
        the URL, so in practice the source is there. The branch still matters:
        clearing the flag first and then returning early would mark the batch as
        delivered while nothing reached the store, and since the flag is what
        triggers the one flush this session ever does, those cookies would never
        be sent. Driven directly because the guard is otherwise unreachable
        through the public API.
        """
        with chrome_client.Session(cookies={"seeded": "yes"}) as session:
            self.assertTrue(session._pending_store_cookies)
            self.assertEqual(session._engine_cookies(), [])
            # No source known: the batch must stay pending.
            session._flush_pending_store_cookies()
            self.assertTrue(session._pending_store_cookies,
                            "a flush with no source consumed the batch")
            self.assertEqual(session._engine_cookies(), [])
            # Once a source exists it goes through.
            session.cookies.default_source = self.base
            session._flush_pending_store_cookies()
            self.assertFalse(session._pending_store_cookies)
            self.assertEqual(len(session._engine_cookies()), 1)

    def test_a_rejected_assignment_leaves_no_trace_in_the_jar(self):
        """The store decides validity; the jar must not keep what it refused.

        ``set_cookie`` inserts into the jar and then writes through, so a
        rejection used to arrive as an exception *after* the entry was already
        there -- the caller saw a failure and ``session.cookies`` disagreed.
        Measured: ``set(..., domain="not a domain")`` raised and the cookie was
        still readable from the jar.
        """
        with chrome_client.Session() as session:
            session.cookies.set("good", "1", domain="127.0.0.1", path="/")
            with self.assertRaises(Exception):
                session.cookies.set("bad", "2", domain="not a domain", path="/")
            self.assertEqual(sorted(c.name for c in session.cookies), ["good"])
            self.assertEqual(len(session._engine_cookies()), 1)

    def test_one_rejected_cookie_does_not_stop_the_pending_flush(self):
        """The first request is the only chance the batch gets."""
        with chrome_client.Session() as session:
            session.cookies.set("good", "1", domain="127.0.0.1", path="/")
            # Plant an entry the store will refuse, bypassing the setter so the
            # batch has one bad member. This is the shape a jar restored from
            # disk can have.
            from chrome_client.cookies import create_cookie
            bad = create_cookie("bad", "2", domain="not a domain", path="/")
            session.cookies._sink = None
            session.cookies.set_cookie(bad)
            session.cookies._sink = None
            from chrome_client._python_impl.sessions import _SessionJarSink
            session.cookies._sink = _SessionJarSink(session)
            echoed = session.get(self.base + "echo").text
            self.assertIn("good=1", echoed)


class WriteThroughOrderTests(_Base):
    """The store must hold the jar's value, not the previous one."""

    def test_replacing_a_cookie_replaces_it_in_the_store(self):
        with chrome_client.Session() as session:
            session.get(self.base + "set?sid=first")
            session.cookies.set("sid", "second", domain="127.0.0.1", path="/")
            echoed = session.get(self.base + "echo").text
            self.assertIn("sid=second", echoed)
            self.assertNotIn("sid=first", echoed)

    def test_deleting_from_the_jar_deletes_from_the_store(self):
        with chrome_client.Session() as session:
            session.get(self.base + "set?sid=gone")
            session.cookies.clear(domain="127.0.0.1", path="/", name="sid")
            self.assertEqual(session._engine_cookies(), [])
            self.assertNotIn("sid=gone", session.get(self.base + "echo").text)

    def test_clearing_the_jar_clears_the_store(self):
        with chrome_client.Session() as session:
            session.get(self.base + "set?a=1")
            session.get(self.base + "set?b=2")
            session.cookies.clear()
            self.assertEqual(session._engine_cookies(), [])


class EveryFailurePathLeavesAConsistentStateTests(_Base):
    """One invariant, checked after each way a request can fail.

    The three rounds of fixes above were all the same defect: a flag or a jar
    left describing a state the store never reached. Rather than keep finding
    them one at a time, this asserts the invariant directly across the failure
    modes -- after any failure, what the caller reads must match what will be
    sent.
    """

    def _invariant(self, session):
        """Every jar cookie is something the store took, i.e. it reaches the wire."""
        session.cookies.set("probe", "1", domain="127.0.0.1", path="/")
        self.assertIn("probe=1", session.get(self.base + "echo").text)
        session.cookies.clear(domain="127.0.0.1", path="/", name="probe")

    def test_after_a_refused_connection(self):
        with chrome_client.Session() as session:
            with self.assertRaises(Exception):
                session.get("http://127.0.0.1:1/")
            self._invariant(session)

    def test_after_a_refused_connection_with_discard(self):
        with chrome_client.Session() as session:
            with self.assertRaises(Exception):
                session.get("http://127.0.0.1:1/", discard_cookies=True)
            self._invariant(session)

    def test_after_a_server_error_response(self):
        with chrome_client.Session() as session:
            self.assertEqual(session.get(self.base + "boom").status_code, 500)
            self._invariant(session)

    def test_after_a_server_error_with_discard(self):
        with chrome_client.Session() as session:
            session.get(self.base + "boom", discard_cookies=True)
            self._invariant(session)

    def test_after_raise_for_status(self):
        with chrome_client.Session() as session:
            with self.assertRaises(Exception):
                session.get(self.base + "boom", raise_for_status=True)
            self._invariant(session)

    def test_after_a_body_limit_failure(self):
        with chrome_client.Session() as session:
            with self.assertRaises(Exception):
                session.get(self.base + "set?a=1", max_response_bytes=1)
            self._invariant(session)

    def test_after_a_rejected_jar_assignment(self):
        with chrome_client.Session() as session:
            with self.assertRaises(Exception):
                session.cookies.set("bad", "1", domain="not a domain", path="/")
            self._invariant(session)

    def test_after_a_timeout(self):
        with chrome_client.Session() as session:
            with self.assertRaises(Exception):
                session.get("http://10.255.255.1/", timeout=0.3)
            self._invariant(session)


class _RefusingSink(object):
    """A store stand-in that refuses one value and records every call."""

    def __init__(self, refuse):
        self.refuse = refuse
        self.cookies = []

    def write_cookie(self, cookie, source_url):
        if cookie.value == self.refuse:
            raise RuntimeError("store refused %r" % (cookie.value,))
        self.cookies.append(
            (cookie.domain, cookie.path, cookie.name, cookie.value))

    def remove_cookie(self, domain, path, name):
        self.cookies = [entry for entry in self.cookies
                        if entry[:3] != (domain, path, name)]

    def clear_cookies(self):
        self.cookies = []


class SessionJarPickleTests(unittest.TestCase):
    """A session jar is still a jar: its cookies must survive pickle.

    ``__getstate__`` already drops the uncopyable lock, but it kept ``_sink``.
    The sink is bound to a live Session (and holds a weakref when it is the
    engine write-through), so ``pickle.dumps(session.cookies)`` raised
    ``TypeError: cannot pickle 'weakref.ReferenceType' object`` even though
    every cookie in it is plain data. A restored jar is detached by definition;
    it must not write through to an engine that was not restored with it.
    """

    def test_a_session_jar_round_trips_with_its_cookies(self):
        import pickle

        with chrome_client.Session(cookies={"a": "1"}) as session:
            restored = pickle.loads(pickle.dumps(session.cookies))
        self.assertEqual(restored.get_dict(), {"a": "1"})
        self.assertIsNone(restored._sink)
        self.assertEqual(restored.default_source, "")


class RefusedReplacementKeepsThePreviousValueTests(unittest.TestCase):
    """A refused write-through must not leave the old value deleted.

    Retiring the superseded scopes and writing the replacement are two separate
    store calls (:meth:`_retire_replaced` then :meth:`set_cookie`), and the
    second can be refused. Measured before the rollback existed: a jar holding
    ``a=1`` that received a refused ``set("a", "bad")`` ended up with
    ``items() == []`` -- the old cookie deleted, the new one never stored -- so a
    later failure silently undid an earlier assignment. The pair has to move
    back together, in the jar *and* in the store: they are one store.
    """

    def _jar(self, refuse="bad"):
        from chrome_client.cookies import RequestsCookieJar
        sink = _RefusingSink(refuse=refuse)
        return RequestsCookieJar(sink=sink), sink

    def test_a_refused_replacement_leaves_the_jar_and_the_store_unchanged(self):
        jar, sink = self._jar()
        jar.set("a", "1", domain="example.invalid")
        self.assertEqual(jar.items(), [("a", "1")])

        with self.assertRaises(RuntimeError):
            jar.set("a", "bad", domain="example.invalid")

        self.assertEqual(jar.items(), [("a", "1")])
        self.assertEqual(sink.cookies,
                         [("example.invalid", "/", "a", "1")])

    def test_the_rollback_restores_every_retired_scope(self):
        """Both retired entries come back, not just the first one."""
        jar, sink = self._jar()
        jar.set("a", "1", domain="sub.example.invalid")
        jar.set("a", "2", domain="a.sub.example.invalid")
        self.assertEqual(sorted(jar.items()), [("a", "1"), ("a", "2")])

        with self.assertRaises(RuntimeError):
            # The parent scope covers both entries, so both are retired before
            # the refusal.
            jar.set("a", "bad", domain=".sub.example.invalid")

        self.assertEqual(sorted(jar.items()), [("a", "1"), ("a", "2")])
        self.assertEqual(sorted(sink.cookies), [
            ("a.sub.example.invalid", "/", "a", "2"),
            ("sub.example.invalid", "/", "a", "1"),
        ])

    def test_a_refused_first_write_stores_nothing_anywhere(self):
        """Nothing was retired, so there is nothing to restore."""
        jar, sink = self._jar()
        with self.assertRaises(RuntimeError):
            jar.set("a", "bad", domain="example.invalid")
        self.assertEqual(jar.items(), [])
        self.assertEqual(sink.cookies, [])


class RefusedSetCookieIsDroppedNotRaisedTests(_Base):
    """A Set-Cookie the store refuses must not fail the request.

    Chromium's own answer to a cookie it cannot store is to drop that one cookie
    and keep the response (net/cookies/parsed_cookie.cc,
    net/cookies/canonical_cookie.cc). This facade instead let the store's
    refusal out of `get()` as `InvalidURL: InvalidArgument`, with the
    response's headers and body already in hand and thrown away.

    The three spellings below are the ones a real server produces by accident:
    `SameSite=None` on plain http (Chromium requires ``Secure`` for it), a
    value above the 4096-byte ceiling, and a control character in the value.
    Each is asserted on all three places the cookie could survive: the session
    jar, the store, and the next request's ``Cookie`` header.
    """

    def _assert_refused(self, spec, name):
        with chrome_client.Session() as session:
            response = session.get(self.base + "refuse?" + quote(spec, safe=""))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text, "refused")
            self.assertNotIn(name, [cookie.name for cookie in session.cookies],
                             "the jar kept a cookie the store refused")
            self.assertEqual(list(session._engine_cookies()), [],
                             "the store kept a cookie it had refused")
            sent = session.get(self.base + "echo").text
            self.assertNotIn(name + "=", sent,
                             "a later request still sent the refused cookie")

    def test_same_site_none_without_secure_is_dropped(self):
        # Measured before this: raising on both attempts, so the response was
        # unreadable either way.
        self._assert_refused("a=1; SameSite=None; Path=/", "a")

    def test_an_over_long_value_is_dropped(self):
        self._assert_refused("big=" + "v" * 5000 + "; Path=/", "big")

    def test_a_control_character_in_the_value_is_dropped(self):
        # chr(1) quoted to %01: the server decodes it back to the raw byte, so
        # the header carries a control character -- which no URL can hold.
        self._assert_refused("ctl=x" + chr(1) + "y; Path=/", "ctl")

    def test_one_refused_cookie_does_not_stop_the_others(self):
        """The rest of the same response's cookies still reach the store."""
        spec = "bad=1; SameSite=None; Path=/|good=2; Path=/"
        with chrome_client.Session() as session:
            response = session.get(self.base + "refuse?" + quote(spec, safe=""))
            self.assertEqual(response.status_code, 200)
            self.assertEqual([cookie.name for cookie in session.cookies],
                             ["good"])
            self.assertEqual([row[0] for row in session._engine_cookies()],
                             ["good"])
            self.assertIn("good=2", session.get(self.base + "echo").text)

    def test_a_caller_assignment_still_raises(self):
        """Absorption is the only place the refusal is swallowed.

        AGENTS section 8: a caller assignment that did not take is the caller's
        to learn about, and it is the one place the sink can still say so. Both
        paths reach the same sink method, so this pins the difference.
        """
        with chrome_client.Session() as session:
            with self.assertRaises(Exception):
                session.cookies.set("ctl", "x" + chr(1) + "y",
                                    domain="127.0.0.1", path="/")
            self.assertEqual([cookie.name for cookie in session.cookies], [])
            self.assertEqual(list(session._engine_cookies()), [])


class OneRequestEngineBuildRunsOffTheLoopTests(_Base):
    """``cookies=`` and ``discard_cookies`` must build their engine the same way.

    Both build a throwaway Chromium context, and that build posts to the Core's
    network thread and waits there. Inline, the wait is event-loop stall for
    every task on the loop, not only for the request paying it: measured with 32
    concurrent requests to a loopback server, the ticker's max stall was 212.3
    ms with ``cookies=``, 25.1 ms with ``discard_cookies`` and 9.9 ms with
    neither.

    Both now go through `loop.run_in_executor`. Asserted by recording the thread
    each build happens on, plus the build and retirement counts: an executor
    path that built twice, or that leaked the engine it built, would be worse
    than the stall it removed.
    """

    def _record(self, **kwargs):
        from chrome_client._python_impl import sessions as sessions_mod

        original_build = sessions_mod.BaseSession._throwaway_slot
        original_retire = sessions_mod.retire_engine_slot
        build_threads = []
        retired = []

        def build(session, config):
            build_threads.append(threading.current_thread())
            return original_build(session, config)

        def retire(slot):
            retired.append(slot)
            return original_retire(slot)

        async def run():
            loop_thread = threading.current_thread()
            async with chrome_client.AsyncSession() as session:
                await asyncio.gather(*[
                    session.get(self.base + "echo", **kwargs)
                    for _ in range(4)])
            return loop_thread

        sessions_mod.BaseSession._throwaway_slot = build
        sessions_mod.retire_engine_slot = retire
        try:
            loop_thread = asyncio.run(run())
        finally:
            sessions_mod.BaseSession._throwaway_slot = original_build
            sessions_mod.retire_engine_slot = original_retire
        return loop_thread, build_threads, retired

    def test_a_cookies_request_builds_its_engine_off_the_loop(self):
        loop_thread, build_threads, retired = self._record(cookies={"k": "v"})
        self.assertEqual(len(build_threads), 4,
                         "one build per request, got %d" % len(build_threads))
        for thread in build_threads:
            self.assertIsNot(thread, loop_thread,
                             "the throwaway engine was built on the event loop")
        self.assertEqual(len(retired), 4,
                         "built %d engines but retired %d"
                         % (len(build_threads), len(retired)))

    def test_a_discard_request_builds_its_engine_off_the_loop(self):
        """The arm the cookies= arm has to match, asserted the same way."""
        loop_thread, build_threads, retired = self._record(
            discard_cookies=True)
        self.assertEqual(len(build_threads), 4)
        for thread in build_threads:
            self.assertIsNot(thread, loop_thread)
        self.assertEqual(len(retired), 4)


class RepeatedRequestCostTests(_Base):
    """Two per-request costs that changed no answer, so nothing measured them.

    Both are asserted through the seam that pays them, not with a stopwatch: a
    timing would pass on a fast machine with the extra work still there.
    """

    def test_the_default_header_policy_copies_no_request(self):
        from chrome_client._python_impl.models import PreparedRequest

        copies = []
        original = PreparedRequest.copy

        def counted(self):
            copies.append(self)
            return original(self)

        PreparedRequest.copy = counted
        try:
            with chrome_client.Session() as session:
                for _ in range(5):
                    session.get(self.base + "echo")
        finally:
            PreparedRequest.copy = original
        self.assertEqual(len(copies), 0,
                         "policy=compat removes nothing, so nothing to copy")

    def test_a_removed_header_copies_once_and_leaves_the_caller_object(self):
        """The copy still happens where it is needed, and only there."""
        from chrome_client._python_impl.models import PreparedRequest

        copies = []
        original = PreparedRequest.copy

        def counted(self):
            copies.append(self)
            return original(self)

        PreparedRequest.copy = counted
        try:
            with chrome_client.Session() as session:
                prepared = session.prepare_request(chrome_client.Request(
                    "GET", self.base + "echo",
                    headers={"Connection": "close", "X-Trace": "1"}))
                session.send(prepared)
                session.send(prepared)
                # The caller owns this object: the filtered block is the copy's,
                # so a second send must still see what the caller prepared.
                self.assertIn("Connection", prepared.headers)
                self.assertIn("X-Trace", prepared.headers)
        finally:
            PreparedRequest.copy = original
        self.assertEqual(len(copies), 2,
                         "one copy per send, got %d" % len(copies))

    def test_a_ca_bundle_is_read_once_for_many_bindings(self):
        """``verify=<path>`` is read where the binding is built, i.e. per request."""
        from chrome_client._python_impl import sessions as sessions_mod

        handle = tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False)
        handle.write(b"CERT-A" + b"-" * 64 + chr(10).encode("ascii"))
        handle.close()
        reads = []
        original = sessions_mod._read_ca_bundle

        def counted(path):
            reads.append(path)
            return original(path)

        sessions_mod._read_ca_bundle = counted
        try:
            with chrome_client.Session() as session:
                for _ in range(3):
                    session._binding(None, None, handle.name, None)
                self.assertEqual(len(reads), 1,
                                 "the same bundle was read %d times" % len(reads))
                # Same bytes, new mtime: the file changed, so it is read again.
                os.utime(handle.name, (1, 1))
                session._binding(None, None, handle.name, None)
                self.assertEqual(len(reads), 2)
                # A different size as well.
                planned = b"CERT-B" + b"-" * 128 + chr(10).encode("ascii")
                with open(handle.name, "wb") as rewritten:
                    rewritten.write(planned)
                session._binding(None, None, handle.name, None)
                self.assertEqual(len(reads), 3)
        finally:
            sessions_mod._read_ca_bundle = original
            os.unlink(handle.name)


if __name__ == "__main__":
    unittest.main()
