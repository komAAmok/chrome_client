"""Wire-order checks for the Chrome 158 per-context header plans.

The expected lists are the raw request headers recorded from Chrome
158.0.8127.37 on Windows (``header_evidence/chrome158_windows_requests.jsonl``),
not a hand-written "looks like Chrome" order.  Host and Connection are included
because the probe server sees the final wire, including net's prefix block.
"""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import chrome_client


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _record(self):
        lines = [self.requestline]
        for name, value in self.headers.items():
            lines.append("%s: %s" % (name, value))
        self.server.seen.append(lines)
        return lines

    def _send(self, body, ctype="text/html; charset=utf-8", status=200):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self._record()
        self._send(b"ok")

    def do_POST(self):
        lines = self._record()
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self._send(b"ok", "application/json")


class HeaderPlan158Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.seen = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.seen = []

    def _names(self):
        return [line.split(":", 1)[0] for line in self.server.seen[-1][1:]]

    def _values(self):
        return dict(line.split(": ", 1) for line in self.server.seen[-1][1:])

    def test_navigation_document_matches_capture(self):
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.get(self.base + "/")
        self.assertEqual(self._names(), [
            "Host", "Connection", "sec-ch-ua", "sec-ch-ua-mobile",
            "sec-ch-ua-platform", "Upgrade-Insecure-Requests", "User-Agent",
            "Accept", "Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-User",
            "Sec-Fetch-Dest", "Accept-Encoding", "Accept-Language",
        ])
        values = self._values()
        self.assertEqual(values["Sec-Fetch-Site"], "none")
        self.assertEqual(values["Sec-Fetch-Mode"], "navigate")
        self.assertEqual(values["Sec-Fetch-Dest"], "document")

    def test_legacy_context_keeps_the_captured_profile_path(self):
        """The ABI zero value must not erase the profile header block."""
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.get(self.base + "/", request_context="legacy")
        self.assertEqual(self._names(), [
            "Host", "Connection", "sec-ch-ua", "sec-ch-ua-mobile",
            "sec-ch-ua-platform", "Upgrade-Insecure-Requests", "User-Agent",
            "Accept", "Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-User",
            "Sec-Fetch-Dest", "Accept-Encoding", "Accept-Language",
        ])

    def test_image_subresource_has_image_values_and_referer_before_tail(self):
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.get(self.base + "/img.png",
                        headers={"Referer": self.base + "/"})
        self.assertEqual(self._names(), [
            "Host", "Connection", "sec-ch-ua-platform", "User-Agent",
            "sec-ch-ua", "sec-ch-ua-mobile", "Accept", "Sec-Fetch-Site",
            "Sec-Fetch-Mode", "Sec-Fetch-Dest", "Referer",
            "Accept-Encoding", "Accept-Language",
        ])
        values = self._values()
        self.assertEqual(values["Accept"],
                         "image/jxl,image/avif,image/webp,image/apng,"
                         "image/svg+xml,image/*,*/*;q=0.8")
        self.assertEqual(values["Sec-Fetch-Mode"], "no-cors")
        self.assertEqual(values["Sec-Fetch-Dest"], "image")

    def test_signed_image_keeps_image_context_precedence(self):
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.get(self.base + "/signed.png",
                        headers={"x-signature": "sig"})
        values = self._values()
        self.assertEqual(values["Sec-Fetch-Dest"], "image")
        self.assertEqual(values["Sec-Fetch-Mode"], "no-cors")
        self.assertEqual(values["Accept"],
                         "image/jxl,image/avif,image/webp,image/apng,"
                         "image/svg+xml,image/*,*/*;q=0.8")

    def test_json_post_places_content_type_and_origin(self):
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.post(self.base + "/api/json", json={"a": 1},
                        headers={"Referer": self.base + "/"})
        self.assertEqual(self._names(), [
            "Host", "Connection", "Content-Length", "sec-ch-ua-platform",
            "User-Agent", "sec-ch-ua", "Content-Type", "sec-ch-ua-mobile",
            "Accept", "Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode",
            "Sec-Fetch-Dest", "Referer", "Accept-Encoding", "Accept-Language",
        ])
        values = self._values()
        self.assertEqual(values["Content-Type"], "application/json")
        self.assertEqual(values["Origin"], self.base)
        self.assertEqual(values["Accept"], "*/*")

    def test_signed_fetch_keeps_signature_anchors(self):
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.request("GET", self.base + "/api/signed", headers={
                "x-signature": "sig", "x-timestamp": "123",
                "x-api-key": "key", "Referer": self.base + "/",
            })
        names = self._names()
        self.assertLess(names.index("x-signature"), names.index("User-Agent"))
        self.assertLess(names.index("x-timestamp"), names.index("x-api-key"))
        self.assertLess(names.index("x-api-key"), names.index("Accept"))

    def test_media_uses_identity_encoding_and_range(self):
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.get(self.base + "/media/sample.webm", stream=True)
        values = self._values()
        self.assertEqual(values["Sec-Fetch-Dest"], "video")
        self.assertEqual(values["Accept-Encoding"], "identity")
        self.assertEqual(values["Range"], "bytes=0-")
        self.assertEqual(self._names()[-1], "Range")


    def test_oklink_signature_fields_keep_their_measured_anchors(self):
        headers = {
            "X-Id-Group": "g", "X-Sec-Token": "tok",
            "Ok-Verify-Sign": "sig", "X-Site-Info": "info",
            "X-Simulated-Trading": "undefined", "X-Locale": "zh_CN",
            "Platform": "web", "X-Zkdex-Env": "0", "X-Cdn": "cdn",
            "X-Utc": "8", "Ok-Timestamp": "123", "Devid": "d",
            "X-Apikey": "k", "Ok-Verify-Token": "t",
            "Referer": self.base + "/",
        }
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.request("GET", self.base + "/api/xhr", headers=headers)
        names = self._names()
        self.assertEqual(names[:7], [
            "Host", "Connection", "X-Id-Group", "sec-ch-ua-platform",
            "X-Sec-Token", "sec-ch-ua", "sec-ch-ua-mobile",
        ])
        self.assertLess(names.index("Ok-Verify-Sign"), names.index("X-Site-Info"))
        self.assertLess(names.index("X-Apikey"), names.index("User-Agent"))
        self.assertLess(names.index("User-Agent"), names.index("Ok-Verify-Token"))
        self.assertLess(names.index("Ok-Verify-Token"), names.index("Sec-Fetch-Site"))

    def test_an_unknown_header_uses_the_conservative_slot(self):
        """The 158 evidence has no unknown custom header.

        The slot after Connection and before sec-ch-ua-platform is a
        deterministic fallback; this test pins the fallback, not a captured
        Chrome position.
        """
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.request("GET", self.base + "/api/echo",
                            headers={"x-custom": "one"})
        names = self._names()
        self.assertEqual(names[:4], ["Host", "Connection", "x-custom",
                                     "sec-ch-ua-platform"])

    def test_api_and_image_contexts_are_inferred(self):
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.request("GET", self.base + "/api/json")
        self.assertEqual(self._values()["Sec-Fetch-Mode"], "cors")
        self.assertEqual(self._values()["Accept"], "*/*")

    def test_navigation_click_matches_the_hotlink_pdf_capture(self):
        """The click plan's only capture is /hotlink.pdf in the 158 evidence.

        That request kept Upgrade-Insecure-Requests and omitted Sec-Fetch-User;
        the previous table omitted Upgrade too, which the capture disproves.
        A document suffix plus a Referer is the same shape and is inferred
        without an explicit ``request_context=``.
        """
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.get(self.base + "/hotlink.pdf",
                        headers={"Referer": self.base + "/"})
        self.assertEqual(self._names(), [
            "Host", "Connection", "sec-ch-ua", "sec-ch-ua-mobile",
            "sec-ch-ua-platform", "Upgrade-Insecure-Requests", "User-Agent",
            "Accept", "Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest",
            "Referer", "Accept-Encoding", "Accept-Language",
        ])
        self.assertEqual(self._values()["Sec-Fetch-Site"], "same-origin")

    def test_a_document_without_a_referer_stays_a_top_level_navigation(self):
        """The counterpart in the same capture: /sample.pdf has no Referer.

        It keeps Sec-Fetch-Site: none and Sec-Fetch-User: ?1, unlike the
        /hotlink.pdf click shape.
        """
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.get(self.base + "/sample.pdf")
        values = self._values()
        self.assertEqual(values["Sec-Fetch-Site"], "none")
        self.assertEqual(values["Sec-Fetch-User"], "?1")

    def test_form_navigation_keeps_its_own_content_type_slot(self):
        """The explicit form plan must not hand Content-Type to the tail.

        ``FORM_NAVIGATION_ORDER`` names a slot between Accept and
        Sec-Fetch-Site.  Before the plan supplied the body type itself,
        ``PreparedRequest.prepare_body`` appended it after Accept-Language.
        This is an explicit-context check; no form-navigation capture exists
        yet, so it does not claim a Chrome golden beyond the plan's own table.
        """
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.post(self.base + "/form", data={"a": "1"},
                         request_context="form_navigation")
        names = self._names()
        self.assertEqual(names[:3], ["Host", "Connection", "Content-Length"])
        self.assertLess(names.index("Accept"), names.index("Content-Type"))
        self.assertLess(names.index("Content-Type"), names.index("Sec-Fetch-Site"))
        self.assertEqual(self._values()["Upgrade-Insecure-Requests"], "1")
        self.assertEqual(self._values()["Content-Type"],
                         "application/x-www-form-urlencoded")

    def test_form_navigation_plan_has_no_nested_tuple_value(self):
        """The base capture copy used to wrap values a second time.

        A field the form branch did not overwrite reached Headers as
        ``("Upgrade-Insecure-Requests", "1")`` and was serialized as the repr
        of that tuple.  Every plan pair is a plain string pair.
        """
        from chrome_client._python_impl.header_plan import build_plan
        plan = build_plan("chrome_158", "form_navigation", "POST",
                          "https://example.test/form", (),
                          platform="windows", data_body=True)
        self.assertTrue(all(isinstance(name, str) and isinstance(value, str)
                            for name, value in plan))
        self.assertIn(("Upgrade-Insecure-Requests", "1"), plan)

    def test_raw_bytes_are_not_labelled_as_form_data(self):
        """``data=`` is not always a form.

        ``data=b"raw"`` becomes a fixed bytes body with no form encoding;
        passing that through as the plan's ``data_body`` used to make the plan
        assert ``application/x-www-form-urlencoded`` for a request the facade
        had not encoded as a form.  A future Chrome value (for example a
        text/plain default) is allowed; inventing a form type is not.
        """
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.post(self.base + "/api/raw", data=b"raw")
        self.assertNotEqual(self._values().get("Content-Type"),
                            "application/x-www-form-urlencoded")

    def test_a_post_to_an_image_suffix_is_still_a_fetch(self):
        """Only read methods use the resource suffix.

        ``session.post("/upload.png", data=...)`` is a form POST to a path
        whose name happens to end in an image suffix; treating it as an image
        subresource sent ``Sec-Fetch-Dest: image`` for a request Chrome would
        make as a CORS fetch.
        """
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            session.post(self.base + "/upload.png", data={"a": "1"})
        values = self._values()
        self.assertEqual(values["Sec-Fetch-Mode"], "cors")
        self.assertEqual(values["Sec-Fetch-Dest"], "empty")
        self.assertEqual(values["Content-Type"],
                         "application/x-www-form-urlencoded")

    def test_origin_omits_a_default_port(self):
        """Origin serialization drops 80/443 but keeps a non-default port."""
        from chrome_client._python_impl.header_plan import build_plan
        cases = {
            "https://example.com:443/a": "https://example.com",
            "http://example.com:80/a": "http://example.com",
            "https://example.com:8443/a": "https://example.com:8443",
            "http://[::1]:80/a": "http://[::1]",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                plan = build_plan("chrome_158", "fetch_cors_post", "POST", url,
                                  (), platform="windows", json_body=True)
                values = {name.lower(): value for name, value in plan}
                self.assertEqual(values["origin"], expected)
    def test_navigation_order_is_derived_from_the_capture_table(self):
        """The plan follows the capture table instead of restating it.

        ``NAVIGATION_DOCUMENT_ORDER`` was a second, hand-typed copy of the
        twelve names ``client_hints.CAPTURED_HEADERS[158]`` already carries.
        The two were equal and nothing kept them so, while only the table is
        pinned to the six h1 captures of that release
        (``tools/audit-client-hints.py``).  The order is derived now; the
        measured sequence is spelled here, once, so a re-capture that reorders
        the table reaches a reader instead of silently rewriting the plan.
        """
        from chrome_client._python_impl import header_plan
        from chrome_client._python_impl.client_hints import CAPTURED_HEADERS

        self.assertEqual(
            header_plan.NAVIGATION_DOCUMENT_ORDER,
            tuple(name.lower() for name, _value in CAPTURED_HEADERS[158]),
            "the plan must follow the table it is derived from")
        self.assertEqual(header_plan.NAVIGATION_DOCUMENT_ORDER, (
            "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
            "upgrade-insecure-requests", "user-agent", "accept",
            "sec-fetch-site", "sec-fetch-mode", "sec-fetch-user",
            "sec-fetch-dest", "accept-encoding", "accept-language",
        ), "the measured navigation order changed; check the capture first")

    def test_form_navigation_sends_the_document_accept(self):
        """One ``Accept`` string, shared by both branches, not two literals.

        The form branch carried its own copy of the 145-character navigation
        value.  Two copies of one string is how two branches that agree today
        stop agreeing tomorrow with no capture saying so.
        """
        from chrome_client._python_impl import header_plan
        from chrome_client._python_impl.header_plan import build_plan

        self.assertIs(header_plan.FORM_ACCEPT, header_plan.NAVIGATION_ACCEPT)
        self.assertEqual(len(header_plan.NAVIGATION_ACCEPT), 145)
        document = dict(build_plan("chrome_158", "navigation_document", "GET",
                                   "https://example.test/a", (),
                                   platform="windows"))
        form = dict(build_plan("chrome_158", "form_navigation", "POST",
                               "https://example.test/a", (),
                               platform="windows", data_body=True))
        self.assertEqual(document["Accept"], form["Accept"])

    def test_the_audio_suffixes_are_one_tuple_read_by_both_branches(self):
        """``infer_context`` reads one audio list, not two copies of it.

        The eight audio suffixes were written out at both media branches -- the
        ``stream=True`` one and the plain one.  Redirecting the module tuple has
        to move both: a copy left behind would keep answering ``media_video``
        for a suffix the other branch calls audio.
        """
        from chrome_client._python_impl import header_plan

        original = header_plan._AUDIO_SUFFIXES
        header_plan._AUDIO_SUFFIXES = (".mp4",)
        try:
            self.assertEqual(
                header_plan.infer_context("GET", "https://example.test/a.mp4",
                                          stream=True),
                "media_audio", "the stream branch reads the shared tuple")
            self.assertEqual(
                header_plan.infer_context("GET", "https://example.test/a.mp4"),
                "media_audio", "the plain branch reads the shared tuple")
        finally:
            header_plan._AUDIO_SUFFIXES = original
        self.assertEqual(header_plan._AUDIO_SUFFIXES, (
            ".wav", ".mp3", ".m4a", ".ogg", ".oga", ".opus", ".flac", ".aac"))
        self.assertEqual(
            header_plan.infer_context("GET", "https://example.test/a.mp4"),
            "media_video", "a video suffix is still video once the tuple is back")
        self.assertEqual(
            header_plan.infer_context("GET", "https://example.test/a.mp3"),
            "media_audio")

