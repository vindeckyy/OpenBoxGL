#!/usr/bin/env python3
"""Tests for scripts/check_changed_coverage.py."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from scripts import check_changed_coverage as ccc  # noqa: E402


class FakeCoverageData:
    def __init__(self, executed: dict[str, set[int]]):
        self.executed = executed

    def measured_files(self):
        return [str((ROOT / key).resolve()) for key in self.executed]


class FakeCoverage:
    def __init__(self, executed: dict[str, set[int]], module_pct: dict[str, float] | None = None):
        self.executed = executed
        self.module_pct = module_pct or {}
        self.reports: list[list[str]] = []

    def load(self):
        return None

    def get_data(self):
        return FakeCoverageData(self.executed)

    def analysis2(self, abs_path: str):
        rel = None
        for key in self.executed:
            if str((ROOT / key).resolve()) == abs_path:
                rel = key
                break
        if rel is None:
            raise OSError("not measured")
        statements = sorted(self.executed[rel])
        missing = {line for line in statements if line % 10 == 0}
        return abs_path, statements, set(), sorted(missing), ""

    def report(self, include=None, fail_under=None):
        self.reports.append(list(include or []))
        return 0


class CheckChangedCoverageTests(unittest.TestCase):
    def test_measure_changed_lines_all_hit(self):
        with mock.patch.object(ccc, "_diff_base", return_value="base"), \
             mock.patch.object(ccc, "_changed_python_files", return_value=["sample.py"]), \
             mock.patch.object(ccc, "_changed_line_numbers", return_value={11, 12, 13, 14, 15, 16, 17, 18, 19, 20}), \
             mock.patch.object(ccc, "_load_coverage", return_value=FakeCoverage({"sample.py": set(range(1, 30))})):
            hit, total, files = ccc.measure_changed_lines()
        self.assertEqual(files, ["sample.py"])
        self.assertEqual(total, 10)
        self.assertEqual(hit, 9)

    def test_measure_changed_lines_skips_unmeasured_files(self):
        # Files omitted from coverage (tests/*, scripts/*) must not count as
        # misses; otherwise any test edit would fail the floor.
        with mock.patch.object(ccc, "_diff_base", return_value="base"), \
             mock.patch.object(ccc, "_changed_python_files", return_value=["sample.py", "tests/test_sample.py"]), \
             mock.patch.object(ccc, "_changed_line_numbers", side_effect=lambda base, rel: {5, 6, 7}), \
             mock.patch.object(ccc, "_load_coverage", return_value=FakeCoverage({"sample.py": set(range(1, 30))})):
            hit, total, files = ccc.measure_changed_lines()
        self.assertEqual(files, ["sample.py", "tests/test_sample.py"])
        self.assertEqual(total, 3)
        self.assertEqual(hit, 3)

    def test_main_fails_under_95_with_nine_of_ten(self):
        with mock.patch.object(ccc, "_diff_base", return_value="base"), \
             mock.patch.object(ccc, "_changed_python_files", return_value=["sample.py"]), \
             mock.patch.object(ccc, "_changed_line_numbers", return_value={11, 12, 13, 14, 15, 16, 17, 18, 19, 20}), \
             mock.patch.object(ccc, "_load_coverage", return_value=FakeCoverage({"sample.py": set(range(1, 30))})), \
             mock.patch.object(ccc, "_run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
            code = ccc.main(["--fail-under=95"])
        self.assertEqual(code, 1)

    def test_main_passes_with_all_ten_hit(self):
        with mock.patch.object(ccc, "_diff_base", return_value="base"), \
             mock.patch.object(ccc, "_changed_python_files", return_value=["sample.py"]), \
             mock.patch.object(ccc, "_changed_line_numbers", return_value={11, 12, 13, 14, 15, 16, 17, 18, 19}), \
             mock.patch.object(ccc, "_load_coverage", return_value=FakeCoverage({"sample.py": set(range(1, 30))})), \
             mock.patch.object(ccc, "_run", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
            code = ccc.main(["--fail-under=95"])
        self.assertEqual(code, 0)

    def test_touched_module_zero_percent_fails(self):
        with mock.patch.object(ccc, "_diff_base", return_value="base"), \
             mock.patch.object(ccc, "_changed_python_files", return_value=["empty.py"]), \
             mock.patch.object(ccc, "_changed_line_numbers", return_value={1, 2, 3}), \
             mock.patch.object(ccc, "_load_coverage", return_value=FakeCoverage({"empty.py": {1, 2, 3}}, {"empty.py": 0.0})), \
             mock.patch.object(ccc, "_module_percent", return_value=0.0), \
             mock.patch.object(ccc, "_run", return_value=mock.Mock(returncode=1, stdout="", stderr="")):
            code = ccc.main(["--fail-under=95"])
        self.assertEqual(code, 1)


    def test_main_skips_unmeasured_files_like_adr_0025(self):
        # A release commit that edits a test file must not count its lines as
        # misses; main() applies the same ADR 0025 skip as measure_changed_lines.
        cov = FakeCoverage({"sample.py": set(range(1, 30))})
        with mock.patch.object(ccc, "_diff_base", return_value="base"), \
             mock.patch.object(ccc, "_changed_python_files", return_value=["sample.py", "tests/test_sample.py"]), \
             mock.patch.object(
                 ccc, "_changed_line_numbers",
                 side_effect=lambda base, rel: {5, 6, 7} if rel == "tests/test_sample.py" else {11},
             ), \
             mock.patch.object(ccc, "_load_coverage", return_value=cov):
            code = ccc.main(["--fail-under=95"])
        self.assertEqual(code, 0)
        self.assertEqual(len(cov.reports), 1, "the per-module table must be reported once")
        self.assertIn("sample.py", cov.reports[0])
        self.assertNotIn("test_sample.py", cov.reports[0])


    def test_main_allows_touched_module_below_95_but_above_zero(self):
        # Touched modules are not required to hit the changed-line floor as a
        # whole (updates.py sits near 77%); only 0% is a failure.
        run_mock = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(ccc, "_diff_base", return_value="base"), \
             mock.patch.object(ccc, "_changed_python_files", return_value=["sample.py"]), \
             mock.patch.object(ccc, "_changed_line_numbers", return_value=set(range(11, 20))), \
             mock.patch.object(ccc, "_load_coverage", return_value=FakeCoverage({"sample.py": set(range(1, 101))})), \
             mock.patch.object(ccc, "_run", return_value=run_mock):
            # FakeCoverage marks every tenth line missing: 90% module coverage,
            # but all nine changed lines are hit.
            code = ccc.main(["--fail-under=95"])
        self.assertEqual(code, 0)


class CoverageToolResolutionTests(unittest.TestCase):
    """IN-34: the gate shelled out to a bare `coverage` that is not on PATH."""

    def test_load_coverage_combines_through_the_api(self):
        RecordingCoverage.instances.clear()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".coverage.host.1.1").write_text("", encoding="utf-8")
            run_mock = mock.Mock(side_effect=AssertionError("shelled out instead of using the API"))
            with mock.patch.object(ccc, "ROOT", root), \
                 mock.patch.object(ccc, "_load_coverage_class", return_value=RecordingCoverage), \
                 mock.patch.object(ccc, "_run", run_mock):
                cov = ccc._load_coverage()
        self.assertIs(cov, RecordingCoverage.instances[0])
        self.assertEqual(cov.data_file, str(root / ".coverage"))
        self.assertEqual(cov.combined, 1, "the parallel data files need combining")
        self.assertEqual(cov.loaded, 1)
        run_mock.assert_not_called()

    def test_load_coverage_does_not_combine_when_the_data_file_exists(self):
        RecordingCoverage.instances.clear()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".coverage").write_text("", encoding="utf-8")
            with mock.patch.object(ccc, "ROOT", root), \
                 mock.patch.object(ccc, "_load_coverage_class", return_value=RecordingCoverage):
                cov = ccc._load_coverage()
        self.assertEqual(cov.combined, 0)
        self.assertEqual(cov.loaded, 1)

    def test_load_coverage_fails_cleanly_when_nothing_can_be_combined(self):
        class EmptyCombine(RecordingCoverage):
            """combine() runs but no .coverage appears, as with no data at all."""

            def combine(self):
                self.combined += 1

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(ccc, "ROOT", root), \
                 mock.patch.object(ccc, "_load_coverage_class", return_value=EmptyCombine):
                with self.assertRaises(RuntimeError) as caught:
                    ccc._load_coverage()
        self.assertIn("combine", str(caught.exception))

    def test_main_reports_through_the_api_instead_of_a_subprocess(self):
        cov = FakeCoverage({"sample.py": set(range(1, 30))})
        with mock.patch.object(ccc, "_diff_base", return_value="base"), \
             mock.patch.object(ccc, "_changed_python_files", return_value=["sample.py"]), \
             mock.patch.object(ccc, "_changed_line_numbers", return_value={11}), \
             mock.patch.object(ccc, "_load_coverage", return_value=cov), \
             mock.patch.object(ccc, "_run", side_effect=AssertionError("shelled out")):
            code = ccc.main(["--fail-under=95"])
        self.assertEqual(code, 0)
        self.assertEqual(cov.reports, [["sample.py"]])


class RecordingCoverage:
    """Stands in for coverage.Coverage so the resolution path stays testable."""

    instances: list["RecordingCoverage"] = []

    def __init__(self, data_file=None):
        self.data_file = data_file
        self.combined = 0
        self.loaded = 0
        self.reports: list[list[str]] = []
        RecordingCoverage.instances.append(self)

    def combine(self):
        self.combined += 1
        Path(self.data_file).write_text("", encoding="utf-8")

    def load(self):
        self.loaded += 1

    def report(self, include=None, fail_under=None):
        self.reports.append(list(include or []))
        return 0

    def get_data(self):
        return FakeCoverageData({})

    def analysis2(self, abs_path):
        raise OSError("not measured")


class CheckTestsFloorConstants(unittest.TestCase):
    def test_local_gate_enforces_95_percent_boundary(self):
        from scripts import check_tests

        for hit, expected_failure in ((94, True), (95, False), (96, False)):
            with self.subTest(hit=hit), mock.patch.object(
                ccc, "measure_changed_lines", return_value=(hit, 100, ["sample.py"])
            ):
                failures = []
                check_tests._check_changed_line_floor(Path("coverage"), failures)
                self.assertEqual(bool(failures), expected_failure)

    def test_coverage_floors_ratcheted(self):
        import importlib
        check_tests = importlib.import_module("scripts.check_tests")
        self.assertEqual(check_tests.COVERAGE_FLOOR, 85.0)
        self.assertEqual(check_tests.WEB_APP_FLOOR, 62.0)
        self.assertEqual(check_tests.CHANGED_LINE_FLOOR, 95.0)
        self.assertEqual(check_tests.NEW_MODULE_FLOOR, 88.0)


if __name__ == "__main__":
    unittest.main()
