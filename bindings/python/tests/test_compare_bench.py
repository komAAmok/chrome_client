"""Tests for ``tools/compare-bench.py``, the A/B gate's measuring stick.

The tool is what turns two payloads into a verdict, so the verdicts that matter
are the negative ones: a candidate that regressed, a candidate that stopped
producing a cell, and an input that cannot be compared at all.  Each of those
used to come out of this tool as "pass" or as a crash.
"""

import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout


def _load_tool():
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "..", "..", "..", "tools", "compare-bench.py")
    path = os.path.normpath(path)
    spec = importlib.util.spec_from_file_location("compare_bench", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


compare_bench = _load_tool()


def cell(library="chrome_client", scenario="sync", mode="keepalive",
         concurrency=1, rps=1000.0, p50_ms=1.0, p95_ms=1.1, p99_ms=1.2):
    """One measured row, shaped like ``bench-concurrency.py`` writes it."""
    return {"library": library, "scenario": scenario, "mode": mode,
            "concurrency": concurrency, "rps": rps, "p50_ms": p50_ms,
            "p95_ms": p95_ms, "p99_ms": p99_ms}


def error_row(library="chrome_client", scenario="sync", mode="keepalive",
              concurrency=1, reason="cell timed out after 240s"):
    return {"library": library, "scenario": scenario, "mode": mode,
            "concurrency": concurrency, "error": reason}


def payload(rows, machine="runner-1", profile=None):
    if profile is None:
        profile = {"requests": 4000, "concurrency": 1}
    return {"machine": machine, "profile": profile, "rows": list(rows)}


FIXTURE = cell(library="fixture", scenario="fixture", mode="http.client")


class CompareBenchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def _write(self, name, data):
        path = os.path.join(self.directory.name, name)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        return path

    def compare(self, base, head):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = compare_bench.main([
                "--base", self._write("base.json", base),
                "--head", self._write("head.json", head)])
        return code, buffer.getvalue()

    def test_identical_payloads_pass(self):
        code, output = self.compare(payload([cell(), FIXTURE]),
                                    payload([cell(), FIXTURE]))
        self.assertEqual(code, 0, output)

    def test_a_p50_regression_fails(self):
        code, output = self.compare(
            payload([cell(p50_ms=1.0), FIXTURE]),
            payload([cell(p50_ms=1.2), FIXTURE]))
        self.assertEqual(code, 1, output)
        self.assertIn("p50", output)

    def test_an_rps_regression_fails(self):
        code, output = self.compare(
            payload([cell(rps=1000.0), FIXTURE]),
            payload([cell(rps=900.0), FIXTURE]))
        self.assertEqual(code, 1, output)
        self.assertIn("req/s", output)

    def test_a_cell_missing_from_the_candidate_fails(self):
        # The candidate produced no number for sync at all: it failed.  The
        # fixture control still ran, so the payloads are otherwise comparable.
        code, output = self.compare(
            payload([cell(), FIXTURE]),
            payload([FIXTURE]))
        self.assertEqual(code, 1, output)
        self.assertIn("no measurement from the candidate", output)

    def test_an_errored_candidate_cell_fails_and_names_the_reason(self):
        code, output = self.compare(
            payload([cell(), FIXTURE]),
            payload([error_row(reason="exit 1 after 12.0s"), FIXTURE]))
        self.assertEqual(code, 1, output)
        self.assertIn("exit 1 after 12.0s", output)

    def test_an_errored_baseline_cell_cannot_be_compared(self):
        # The baseline is the reference; if it failed, there is no verdict to
        # give and the tool must not fall back to "the rest passed".
        code, output = self.compare(
            payload([error_row(), FIXTURE]),
            payload([cell(), FIXTURE]))
        self.assertEqual(code, 2, output)

    def test_a_missing_control_cell_cannot_be_compared(self):
        code, output = self.compare(
            payload([cell(), FIXTURE]),
            payload([cell()]))
        self.assertEqual(code, 2, output)

    def test_different_machines_cannot_be_compared(self):
        code, output = self.compare(payload([cell(), FIXTURE], machine="a"),
                                    payload([cell(), FIXTURE], machine="b"))
        self.assertEqual(code, 2, output)

    def test_a_bare_list_payload_returns_2_not_a_traceback(self):
        # ``load`` accepts a bare list of rows, so ``main`` used to raise
        # AttributeError on ``.get("machine")`` instead of reporting the exit 2
        # its docstring promises.  Without a machine label there is no evidence
        # the two payloads came from the same run.
        code, output = self.compare([cell(), FIXTURE], [cell(), FIXTURE])
        self.assertEqual(code, 2, output)

    def test_a_different_profile_cannot_be_compared(self):
        # 400 requests is not 4000: warmup shares and fixture queueing differ,
        # so the two payloads are not an A/B even on the same machine.
        code, output = self.compare(
            payload([cell(), FIXTURE],
                    profile={"requests": 4000, "concurrency": 1}),
            payload([cell(), FIXTURE],
                    profile={"requests": 400, "concurrency": 1}))
        self.assertEqual(code, 2, output)

    def test_a_head_only_error_cell_cannot_be_compared(self):
        code, output = self.compare(
            payload([cell(), FIXTURE]),
            payload([cell(), FIXTURE,
                     error_row(scenario="async", reason="segfault")]))
        self.assertEqual(code, 2, output)

    def test_a_legacy_bare_arch_machine_still_compares(self):
        # Payloads written before the host name was added carry "x86_64".
        # Refusing them would refuse every comparison against an older ref.
        code, output = self.compare(
            payload([cell(), FIXTURE], machine="x86_64"),
            payload([cell(), FIXTURE], machine="runner-7/x86_64"))
        self.assertEqual(code, 0, output)

    def test_a_payload_without_a_profile_still_compares(self):
        base = payload([cell(), FIXTURE])
        del base["profile"]
        code, output = self.compare(base, payload([cell(), FIXTURE]))
        self.assertEqual(code, 0, output)

    def test_a_missing_metric_is_not_read_as_zero(self):
        broken = cell()
        broken["p50_ms"] = None
        code, output = self.compare(payload([broken, FIXTURE]),
                                    payload([cell(), FIXTURE]))
        self.assertEqual(code, 0, output)
        self.assertIn("n/a", output)


if __name__ == "__main__":
    unittest.main()
