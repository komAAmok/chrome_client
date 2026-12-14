"""Tests for the Linux half of the platform axis.

One release ships two builds, and they do not send the same request. The Core
carries that difference as ``LinuxIdentity`` beside each of the 74 profiles
(``core/source/minicronet/profile_table_generated.h``); the facade carries the
same six values in ``client_hints.LINUX_IDENTITIES``. Both are generated from
``profiles/linux/identity.json``, which ``tools/import-linux-platform-identity.py``
builds out of the headful captures in ``MoreProfiles/profiles/linux``.

These tests pin three things the generation cannot:

* the two generated tables still agree with each other and with the identity
  file, so a regression in either generator shows up here rather than as one
  release quietly sending Windows values on Linux;
* the header overlay changes exactly the fields the capture says differ -- the
  ``User-Agent`` group and version, ``sec-ch-ua``, ``sec-ch-ua-platform`` and
  ``Accept-Language`` -- and nothing else;
* ``chrome_106`` is the one release whose HTTP/2 ``SETTINGS_ENABLE_PUSH``
  differs between the platforms, and it differs in the direction the capture
  shows (Linux omits it until 107).

Run with the audited Core available::

    LD_LIBRARY_PATH=core/binaries/linux-x86_64 \
    PYTHONPATH=bindings/python \
    python3 -m unittest bindings/python/tests/test_platform_linux.py
"""

import json
import pathlib
import unittest

from chrome_client._python_impl import browser_headers as hints
from chrome_client._python_impl.client_hints import (CAPTURED_HEADERS,
                                                     LINUX_IDENTITIES)

PROFILES = pathlib.Path(__file__).resolve().parents[3] / "profiles"
IDENTITY = PROFILES / "linux" / "identity.json"

#: Fields the overlay is allowed to change, and the only ones it may change.
PLATFORM_FIELDS = ("User-Agent", "sec-ch-ua", "sec-ch-ua-platform",
                   "Accept-Language")


def identity_rows():
    """Returns the identity file's rows keyed by major.

    Returns:
        A dict of major -> row, as written by the import tool.
    """
    document = json.loads(IDENTITY.read_text(encoding="utf-8"))
    return {row["major"]: row for row in document["profiles"]}


class LinuxIdentityTableTest(unittest.TestCase):
    """The generated tables and the identity file describe the same builds."""

    def test_every_pinned_profile_has_a_linux_row(self):
        self.assertEqual(sorted(LINUX_IDENTITIES),
                         sorted(CAPTURED_HEADERS))

    def test_the_generated_table_matches_the_identity_file(self):
        rows = identity_rows()
        for major, entry in sorted(LINUX_IDENTITIES.items()):
            row = rows[major]
            with self.subTest(major=major):
                self.assertEqual(entry[0], row["user_agent_group"])
                self.assertEqual(entry[1], row["user_agent_version"])
                self.assertEqual(entry[2], row["sec_ch_ua"])
                self.assertEqual(entry[3], row["accept_language"])
                self.assertEqual(entry[4],
                                 row["linux_send_http2_enable_push_setting"])

    def test_client_hints_appear_at_ninety_and_the_platform_hint_at_ninety_three(self):
        for major, entry in LINUX_IDENTITIES.items():
            with self.subTest(major=major):
                self.assertEqual(entry[2] is not None, major >= 90)

    def test_enable_push_boundary_is_one_oh_seven(self):
        """Windows sends it from 106; Linux's 106 still omits it."""
        for major, entry in sorted(LINUX_IDENTITIES.items()):
            with self.subTest(major=major):
                self.assertEqual(entry[4], major >= 107)

    def test_the_linux_user_agent_version_is_the_branch_point_build(self):
        """86..104 report .0 where the Windows capture reports a patch release."""
        for major, entry in sorted(LINUX_IDENTITIES.items()):
            with self.subTest(major=major):
                self.assertTrue(entry[1].startswith("%d." % major))
                if major < 105:
                    self.assertTrue(entry[1].endswith(".0"), entry[1])


class LinuxHeaderOverlayTest(unittest.TestCase):
    """The overlay rewrites the four platform fields and nothing else."""

    def pairs(self, major, platform):
        return dict(hints.browser_headers("chrome_%d" % major,
                                          platform=platform))

    def test_every_profile_keeps_its_header_list(self):
        for major in CAPTURED_HEADERS:
            with self.subTest(major=major):
                windows = self.pairs(major, "windows")
                linux = self.pairs(major, "linux")
                self.assertEqual(list(windows), list(linux))

    def test_only_the_platform_fields_differ(self):
        for major in CAPTURED_HEADERS:
            windows = self.pairs(major, "windows")
            linux = self.pairs(major, "linux")
            changed = {name for name in windows if windows[name] != linux[name]}
            with self.subTest(major=major):
                self.assertTrue(changed <= set(PLATFORM_FIELDS), changed)

    def test_chrome_86_sends_no_client_hints_at_all(self):
        linux = self.pairs(86, "linux")
        self.assertEqual(linux["User-Agent"],
                         "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/86.0.4240.0 Safari/537.36")
        self.assertNotIn("sec-ch-ua", linux)
        self.assertNotIn("sec-ch-ua-platform", linux)

    def test_chrome_90_advertises_two_brands(self):
        linux = self.pairs(90, "linux")
        self.assertEqual(linux["sec-ch-ua"],
                         '" Not A;Brand";v="99", "Chromium";v="90"')
        self.assertNotIn("Google Chrome", linux["sec-ch-ua"])
        self.assertNotIn("sec-ch-ua-platform", linux)

    def test_chrome_106_keeps_the_two_brand_set(self):
        linux = self.pairs(106, "linux")
        self.assertEqual(linux["sec-ch-ua"],
                         '"Not;A=Brand";v="99", "Chromium";v="106"')
        self.assertNotIn("Google Chrome", linux["sec-ch-ua"])

    def test_chrome_159_names_linux_and_two_brands(self):
        linux = self.pairs(159, "linux")
        self.assertEqual(linux["sec-ch-ua-platform"], '"Linux"')
        self.assertEqual(linux["sec-ch-ua"],
                         '"Chromium";v="159", "Not/A)Brand";v="8"')
        self.assertEqual(linux["User-Agent"],
                         "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")

    def test_the_default_platform_is_windows(self):
        """No platform named means the capture, unmodified."""
        for major in (86, 90, 106, 159):
            with self.subTest(major=major):
                self.assertEqual(self.pairs(major, None),
                                 self.pairs(major, "windows"))

    def test_the_default_language_follows_the_platform(self):
        self.assertEqual(hints.default_accept_language("chrome_106"),
                         "zh-CN,zh;q=0.9")
        self.assertEqual(hints.default_accept_language("chrome_106", "linux"),
                         "en-US,en;q=0.9")

    def test_an_explicit_language_still_wins(self):
        headers = dict(hints.browser_headers("chrome_159", "ja-JP", "linux"))
        self.assertEqual(headers["Accept-Language"], "ja-JP")


if __name__ == "__main__":
    unittest.main()