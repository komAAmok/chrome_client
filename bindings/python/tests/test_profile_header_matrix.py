"""Cross-version H1/H2 header matrix for chrome_86 .. chrome_158.

The profile captures are the evidence.  They show three H1 navigation shapes
(86-89, 90-92, 93-158) and four H2 shapes (the same plus ``priority`` from 124),
not a single modern header set.  This test checks that the facade selects the
shape from the profile instead of hard-coding chrome_158.

It deliberately covers navigation only.  The per-context captures (image,
JSON/API, media) exist for chrome_158; claiming the same values for every older
release without a capture of that release would be fabrication.
"""

import json
import pathlib
import unittest

from chrome_client._python_impl.browser_headers import browser_headers
from chrome_client._python_impl.impersonate import PRIORITY_HEADER_MIN_CHROME

PROFILES = pathlib.Path(__file__).resolve().parents[3] / "profiles"
MAJOR_CAPTURES = sorted(
    int(path.name.split("_")[1])
    for path in PROFILES.iterdir()
    if path.is_dir() and path.name.startswith("chrome_")
)


def _first(path):
    return json.loads([line for line in path.read_text().splitlines()
                       if line.strip()][0])


def _h1_pairs(major):
    block = _first(PROFILES / ("chrome_%d" % major) / "h1" / "captures.json")
    block = block.get("http1")
    lines = block.get("headers") if isinstance(block, dict) else block
    pairs = []
    for line in lines:
        name, _, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if name.lower() in ("host", "connection"):
            continue
        pairs.append((name, value))
    return pairs


def _h2_pairs(major):
    capture = _first(PROFILES / ("chrome_%d" % major) / "h2" / "captures.json")
    for frame in capture["http2"]["sent_frames"]:
        if frame["frame_type"] == "HEADERS":
            return [tuple(line.split(": ", 1)) for line in frame["headers"]]
    raise AssertionError("chrome_%d H2 capture has no HEADERS frame" % major)


class ProfileHeaderMatrixTests(unittest.TestCase):
    def test_every_h1_navigation_capture_is_selected_by_profile(self):
        for major in MAJOR_CAPTURES:
            with self.subTest(profile="chrome_%d" % major):
                expected = _h1_pairs(major)
                actual = browser_headers("chrome_%d" % major, platform="windows")
                self.assertEqual(actual, expected)

    def test_every_h2_navigation_capture_is_selected_by_profile(self):
        for major in MAJOR_CAPTURES:
            with self.subTest(profile="chrome_%d" % major):
                actual = [(":method", "GET"), (":authority", "tls.peet.ws"),
                          (":scheme", "https"), (":path", "/api/all")]
                actual.extend((name.lower(), value)
                              for name, value in browser_headers(
                                  "chrome_%d" % major, platform="windows"))
                if major >= PRIORITY_HEADER_MIN_CHROME:
                    actual.append(("priority", "u=0, i"))
                self.assertEqual(actual, _h2_pairs(major))

    def test_the_field_set_changes_at_the_measured_boundaries(self):
        """Pins the three H1 shapes, not just their values.

        This is the "high version vs low version" contract: 86/89 have no
        client hints, 90/92 add ``sec-ch-ua`` and ``sec-ch-ua-mobile``, and
        93/158 add ``sec-ch-ua-platform``.  The matrix test above checks every
        profile; this test makes the boundaries readable when it fails.
        """
        expected = {
            86: {"no_sec_ch": True, "platform": False},
            90: {"no_sec_ch": False, "platform": False},
            93: {"no_sec_ch": False, "platform": True},
            158: {"no_sec_ch": False, "platform": True},
        }
        for major, shape in expected.items():
            names = {name.lower() for name, _value in browser_headers(
                "chrome_%d" % major, platform="windows")}
            self.assertEqual("sec-ch-ua" not in names, shape["no_sec_ch"])
            self.assertEqual("sec-ch-ua-platform" in names, shape["platform"])


if __name__ == "__main__":
    unittest.main()
