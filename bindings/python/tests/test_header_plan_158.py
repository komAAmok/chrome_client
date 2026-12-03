"""Wire-order checks for the Chrome 158 per-context header plans.

The expected lists are the raw request headers recorded from Chrome
158.0.8127.108 on Windows (``header_evidence/chrome158_windows_requests.jsonl``),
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

    def test_one_custom_header_is_not_appended_at_the_tail(self):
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
