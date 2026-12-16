"""Offline contract tests for tools/audit-live-fingerprint-matrix.py.

The matrix itself talks to two live endpoints, so a normal unit-test run cannot
execute it.  These tests pin the part that must not drift: how a captured
reference is compared with a live record, and how an endpoint's expanded HTTP/3
frame set is kept separate from a client fingerprint mismatch.
"""

import copy
import importlib.util
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]
TOOL = ROOT / "tools" / "audit-live-fingerprint-matrix.py"
PROFILES = ROOT / "profiles"

spec = importlib.util.spec_from_file_location("live_fingerprint_matrix", TOOL)
matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)


def first_record(major, protocol):
    path = PROFILES / ("chrome_%d" % major) / protocol / "captures.json"
    lines = [line for line in path.read_text().splitlines() if line.strip()]
    return json.loads(lines[0])


def all_records(major, protocol):
    path = PROFILES / ("chrome_%d" % major) / protocol / "captures.json"
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


class H3ComparisonTests(unittest.TestCase):
    def test_exact_capture_is_a_pass(self):
        reference = first_record(116, "h3")
        checks = matrix.compare_h3([reference], [copy.deepcopy(reference)])
        self.assertEqual(matrix.classify_checks(checks), "PASS")

    def test_client_settings_pass_when_endpoint_adds_extra_frames(self):
        reference = first_record(116, "h3")
        actual = copy.deepcopy(reference)
        actual["http3"].append({
            "id": 984832,
            "name": "PRIORITY_UPDATE",
            "stream_id": 2,
            "length": 2,
            "raw": "0069",
        })
        actual["h3_text"] = reference["h3_text"] + "|GREASE|984832|m,a,s,p"
        actual["h3_hash"] = "7b7821c8ffbb"

        checks = {check["field"]: check["status"]
                  for check in matrix.compare_h3([reference], [actual])}

        self.assertEqual(checks["h3_settings"], "PASS")
        self.assertEqual(checks["h3_text_prefix"], "PASS")
        self.assertEqual(checks["ja4"], "PASS")
        self.assertEqual(checks["http3_frames"], "UNCOMPARABLE")
        self.assertEqual(checks["h3_hash"], "UNCOMPARABLE")
        self.assertEqual(matrix.classify_checks(
            list(matrix.compare_h3([reference], [actual]))), "PARTIAL")

    def test_client_setting_change_is_a_failure_not_a_schema_drift(self):
        reference = first_record(116, "h3")
        actual = copy.deepcopy(reference)
        settings = matrix.h3_settings(actual)
        settings[2][1] = 101
        actual["http3"][0]["settings"][2]["value"] = 101
        actual["h3_text"] = actual["h3_text"].replace("7:100", "7:101", 1)

        checks = {check["field"]: check["status"]
                  for check in matrix.compare_h3([reference], [actual])}
        self.assertEqual(checks["h3_settings"], "FAIL")
        self.assertEqual(matrix.classify_checks(
            list(matrix.compare_h3([reference], [actual]))), "FAIL")

    def test_grease_setting_is_not_part_of_the_compared_settings(self):
        record = first_record(116, "h3")
        with_grease = copy.deepcopy(record)
        with_grease["http3"][0]["settings"].append({
            "id": 2350855800,
            "name": "GREASE",
            "value": 2536111664,
        })
        self.assertEqual(matrix.h3_settings(record), matrix.h3_settings(with_grease))


class GreaseTests(unittest.TestCase):
    def test_numeric_grease_supported_group_is_removed(self):
        # 19018 is 0x4A4A, one of the GREASE values Chrome rotates per
        # connection.  A hex-only check leaves it in and makes every capture
        # look like it disagrees with itself.
        self.assertTrue(matrix.is_grease(19018))
        self.assertEqual(matrix.degrease([19018, 29, 23, 24]), [29, 23, 24])
        self.assertEqual(
            matrix.tls_view(first_record(116, "h1"))["supported_groups"],
            [29, 23, 24])

    def test_zero_padded_grease_hex_is_removed(self):
        # 0x0A0A is the only GREASE value whose shortest hex form, "a0a",
        # differs from the four-digit form that captures use.  Both spellings
        # must be filtered.
        self.assertTrue(matrix.is_grease("0x0a0a"))
        self.assertTrue(matrix.is_grease("0xa0a"))
        self.assertEqual(
            matrix.degrease(["0x0a0a", "0x4a4a", "X25519 (29)"]),
            ["X25519 (29)"])


class ConditionalPaddingTests(unittest.TestCase):
    def test_reference_variants_are_both_allowed_in_119_to_123(self):
        # Chrome 119..123 pads only when the ECH GREASE payload leaves the
        # ClientHello in the 256..511 byte window.  A reference with both
        # variants is valid data, not a broken comparator input.
        for protocol, comparator in (("h1", matrix.compare_h1),
                                     ("h2", matrix.compare_h2)):
            records = all_records(119, protocol)
            statuses = {check["status"]
                        for check in comparator(119, records, records)}
            self.assertEqual(statuses, {"PASS"}, protocol)

    def test_padding_extension_may_be_absent_from_all_captures(self):
        # 122/123 h2 references happen to contain only the non-padded variant.
        # A live connection can still include extension 21; the era rule must
        # allow it rather than requiring the reference to have seen it.
        records = all_records(122, "h2")
        allowed = matrix.conditional_padding_allowed(
            122, "h2", "extension_ids", records)
        ids = matrix.tls_view(records[0])["extension_ids"]
        self.assertIn(matrix.stable_json(ids), allowed)
        self.assertIn(matrix.stable_json(sorted(set(ids) | {21})), allowed)
        self.assertIn(matrix.stable_json(
            [identifier for identifier in ids if identifier != 21]), allowed)
        lengths = matrix.conditional_padding_allowed(
            122, "h2", "padding_data_length", records)
        self.assertEqual(lengths, {matrix.stable_json(None),
                                   matrix.stable_json(28)})
        self.assertIsNone(matrix.conditional_padding_allowed(
            124, "h2", "extension_ids", records))


class H2ComparisonTests(unittest.TestCase):
    def test_http2_settings_change_is_a_failure(self):
        reference = first_record(116, "h2")
        actual = copy.deepcopy(reference)
        for frame in actual["http2"]["sent_frames"]:
            if frame.get("frame_type") == "SETTINGS":
                frame["settings"][0] = "HEADER_TABLE_SIZE = 1"
                break
        checks = {check["field"]: check["status"]
                  for check in matrix.compare_h2(116, [reference], [actual])}
        self.assertEqual(checks["http2_settings"], "FAIL")


class MatrixSelectionTests(unittest.TestCase):
    def test_range_is_exactly_86_through_156(self):
        profiles = json.loads(
            (PROFILES / "normalized_profiles.json").read_text())["profiles"]
        majors = matrix.select_majors(86, 156, profiles)
        self.assertEqual(majors, list(range(86, 157)))
        self.assertEqual(len(majors), 71)

    def test_out_of_table_profile_is_rejected(self):
        profiles = json.loads(
            (PROFILES / "normalized_profiles.json").read_text())["profiles"]
        with self.assertRaises(SystemExit):
            matrix.select_majors(85, 86, profiles)

    def test_network_gateway_is_recognised(self):
        self.assertTrue(matrix.tcp_is_intercepted(
            "C = CN, ST = Beijing, O = volcengine, "
            "CN = alb-outbound-gateway CA"))
        self.assertFalse(matrix.tcp_is_intercepted(
            "C = US, O = DigiCert Inc, CN = DigiCert TLS RSA SHA256 2020 CA1"))

    def test_summary_keeps_partial_and_blocked_out_of_pass(self):
        summary = matrix.summarize([
            {"status": "PASS"},
            {"status": "PARTIAL"},
            {"status": "BLOCKED"},
            {"status": "FAIL"},
        ])
        self.assertEqual(summary["PASS"], 1)
        self.assertEqual(summary["PARTIAL"], 1)
        self.assertEqual(summary["BLOCKED"], 1)
        self.assertEqual(summary["FAIL"], 1)
        self.assertEqual(summary["result"], "FAIL")


    def test_linux_106_reference_drops_enable_push(self):
        # Linux 106 does not send SETTINGS_ENABLE_PUSH.  The platform adapter
        # must strip it from the Windows reference, driven by identity.json.
        reference = all_records(106, "h2")
        matrix.ACTIVE_PLATFORM = "linux"
        try:
            adapted = matrix.adapt_reference_for_platform(106, "h2", reference)
        finally:
            matrix.ACTIVE_PLATFORM = "windows"
        before = matrix.http2_settings(reference[0])
        after = matrix.http2_settings(adapted[0])
        self.assertTrue(any("ENABLE_PUSH" in line for line in before))
        self.assertFalse(any("ENABLE_PUSH" in line for line in after))
        # the source reference must not be mutated
        self.assertTrue(any("ENABLE_PUSH" in line
                            for line in matrix.http2_settings(reference[0])))

    def test_windows_reference_passes_through_unchanged(self):
        reference = all_records(106, "h2")
        matrix.ACTIVE_PLATFORM = "windows"
        adapted = matrix.adapt_reference_for_platform(106, "h2", reference)
        self.assertEqual(matrix.http2_settings(adapted[0]),
                         matrix.http2_settings(reference[0]))

    def test_h1_reference_is_not_touched_for_linux(self):
        reference = all_records(159, "h1")
        matrix.ACTIVE_PLATFORM = "linux"
        try:
            adapted = matrix.adapt_reference_for_platform(159, "h1", reference)
        finally:
            matrix.ACTIVE_PLATFORM = "windows"
        self.assertEqual(adapted, reference)


if __name__ == "__main__":
    unittest.main()
