"""The lazy Core catalog must be complete before another caller can use it."""

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from unittest import mock

from chrome_client._python_impl import impersonate
from chrome_client._python_impl._native import native


class FamilyCatalogInitializationTests(unittest.TestCase):
    def setUp(self):
        state = mock.patch.object(impersonate, "_FAMILY_STATE", None)
        state.start()
        self.addCleanup(state.stop)

    def test_failed_initialization_can_be_retried(self):
        engine = mock.Mock(wraps=native.PyEngine)
        engine.platform_identity.side_effect = [
            RuntimeError("identity query failed"),
            ("Windows NT 10.0; Win64; x64", '"Windows"'),
        ]
        with mock.patch.object(native, "PyEngine", engine):
            with self.assertRaisesRegex(RuntimeError, "identity query failed"):
                impersonate._family_profile("edge_159", "auto")
            row = impersonate._family_profile("edge_159", "auto")
        self.assertIsNotNone(row, "a failed load poisoned later catalog lookups")
        self.assertEqual(row["id"], "edge_159")
        self.assertEqual(row["platform"], "windows")

    def test_concurrent_first_lookups_never_see_a_partial_index(self):
        indexing = threading.Event()
        resume = threading.Event()
        second_started = threading.Event()
        rows = json.loads(native.PyEngine.family_profiles())

        class PausingCatalog(list):
            def __iter__(self):
                indexing.set()
                if not resume.wait(5):
                    raise AssertionError("catalog indexing was not resumed")
                return super(PausingCatalog, self).__iter__()

        def lookup():
            second_started.set()
            return impersonate._family_profile("edge_159")

        with mock.patch.object(json, "loads", return_value=PausingCatalog(rows)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(impersonate._family_profile, "edge_159")
                try:
                    self.assertTrue(indexing.wait(5), "catalog indexing did not start")
                    second = pool.submit(lookup)
                    self.assertTrue(second_started.wait(5))
                    try:
                        second.result(timeout=0.1)
                    except TimeoutError:
                        pass
                finally:
                    resume.set()
                first_row = first.result(timeout=5)
                second_row = second.result(timeout=5)
        self.assertIsNotNone(second_row, "a concurrent lookup saw an incomplete index")
        self.assertEqual(first_row, second_row)


if __name__ == "__main__":
    unittest.main()
