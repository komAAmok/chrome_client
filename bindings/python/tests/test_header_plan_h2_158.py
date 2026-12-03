"""H2 wire-order golden for the Chrome 158 header plan.

``SpdySession::CreateHeaders`` does not reorder the block.  It wraps the
``quiche::HttpHeaderBlock`` built by ``CreateSpdyHeadersFromHttpRequest`` in a
``SpdyHeadersIR`` and serializes it, so the H2 order is:

    four pseudo-headers
    + the same extra-header block the H1 plan produces
    + ``priority`` appended by net

This test takes the real H2 capture from
``profiles/chrome_158/h2/captures.json`` and checks that formula against the
first HEADERS frame.  It deliberately does not invent a second per-context
table: no source change should be needed to make this pass, and a future change
that breaks it is a real regression in the shared block order.
"""

import json
import pathlib
import unittest

from chrome_client._python_impl.header_plan import build_plan

PROFILES = pathlib.Path(__file__).resolve().parents[3] / "profiles"
CAPTURE = PROFILES / "chrome_158" / "h2" / "captures.json"


def _first_h2_headers():
    """Returns the first captured HEADERS list, as (name, value) pairs.

    ``captures.json`` is concatenated JSON, one object per line.  The first
    line is enough: all six 158 captures carry the same navigation block.
    """
    first = json.loads([line for line in CAPTURE.read_text().splitlines()
                        if line.strip()][0])
    for frame in first["http2"]["sent_frames"]:
        if frame["frame_type"] == "HEADERS":
            return [tuple(line.split(": ", 1)) for line in frame["headers"]]
    raise AssertionError("the 158 H2 capture has no HEADERS frame")


class HeaderPlanH2Golden158Tests(unittest.TestCase):
    def test_navigation_block_is_pseudo_headers_plus_plan_plus_priority(self):
        plan = build_plan(
            "chrome_158", "navigation_document", "GET",
            "https://tls.peet.ws/api/all", platform="windows")
        self.assertIsNotNone(plan)
        expected = [
            (":method", "GET"),
            (":authority", "tls.peet.ws"),
            (":scheme", "https"),
            (":path", "/api/all"),
        ]
        expected.extend((name.lower(), value) for name, value in plan)
        expected.append(("priority", "u=0, i"))
        self.assertEqual(_first_h2_headers(), expected)

    def test_h2_block_does_not_carry_h1_transport_fields(self):
        plan = build_plan(
            "chrome_158", "fetch_cors_post", "POST",
            "https://tls.peet.ws/api/all", platform="windows",
            json_body=True)
        names = {name.lower() for name, _value in plan}
        self.assertNotIn("host", names)
        self.assertNotIn("connection", names)
        self.assertNotIn("transfer-encoding", names)
        # Content-Length is inserted by net before the block on both protocols;
        # the Python plan must not duplicate it.
        self.assertNotIn("content-length", names)


if __name__ == "__main__":
    unittest.main()
