"""Which tests a failed run still proves, from its JUnit XML reports."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from skyhook import reports

BILL = {"shop.BillTest": ["adds", "rounds"]}
CLOCK = {"shop.ClockTest": ["ticks"]}


class NotPassed(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def leave(self, name, *cases):
        shown = "".join(f'<testcase classname="{c}" name="{n}">{inside}</testcase>' for c, n, inside in cases)
        (self.root / name).write_text(f"<testsuites><testsuite>{shown}</testsuite></testsuites>", encoding="utf-8")

    def left(self, **tests):
        return reports.not_passed(tests, reports.find([str(self.root)]))

    def test_the_ones_that_passed_are_told_from_the_one_that_failed(self):
        self.leave("a.xml", ("shop.BillTest", "adds", ""), ("shop.BillTest", "rounds", "<skipped/>"))
        self.leave("b.xml", ("shop.ClockTest", "ticks", "<failure>no</failure>"))
        self.assertEqual(self.left(bill=BILL, clock=CLOCK), ["clock"])

    def test_an_error_is_a_failure(self):
        self.leave("a.xml", ("shop.ClockTest", "ticks", "<error/>"))
        self.assertEqual(self.left(clock=CLOCK), ["clock"])

    def test_one_that_no_report_names_has_not_passed(self):
        self.leave("a.xml", ("shop.BillTest", "adds", ""), ("shop.BillTest", "rounds", ""))
        self.assertEqual(self.left(bill=BILL, clock=CLOCK, other={}), ["clock", "other"])

    def test_nor_has_one_that_a_crash_cut_short(self):
        self.leave("a.xml", ("shop.BillTest", "adds", ""))
        self.leave("again.xml", ("shop.BillTest", "adds", ""))
        self.assertEqual(self.left(bill=BILL), ["bill"])

    def test_nor_one_that_passed_only_at_the_second_try(self):
        self.leave("a.xml", ("shop.ClockTest", "ticks", "<failure/>"))
        self.leave("b.xml", ("shop.ClockTest", "ticks", ""))
        self.assertEqual(self.left(clock=CLOCK), ["clock"])

    def test_what_a_runner_adds_to_a_name(self):
        self.leave("a.xml", ("shop.BillTest", "adds()", ""), ("shop.BillTest", "rounds()[jvm]", ""), ("shop.ClockTest", "ticks[jvm]", ""))
        self.assertEqual(self.left(bill=BILL, clock=CLOCK), [])
        self.assertEqual(self.left(other={"shop.ClockTest": ["tick"]}), ["other"])

    def test_two_files_with_a_class_of_one_name_cannot_be_told_apart(self):
        self.leave("a.xml", ("shop.ClockTest", "ticks", ""))
        self.assertEqual(self.left(here=CLOCK, there=CLOCK), ["here", "there"])

    def test_nor_can_a_class_whose_tests_are_not_known_be_whole(self):
        self.leave("a.xml", ("shop.ClockTest", "[1] noon", ""))
        self.assertEqual(self.left(clock={"shop.ClockTest": []}), ["clock"])

    def test_an_inner_class_is_its_outer_ones(self):
        self.leave("a.xml", ("shop.BillTest$Rounding", "adds", ""), ("shop.BillTest$Rounding", "rounds", ""))
        self.assertEqual(self.left(bill=BILL), [])
        self.leave("b.xml", ("shop.BillTest$Rounding", "never", "<failure/>"))
        self.assertEqual(self.left(bill=BILL), ["bill"])

    def test_every_class_of_a_file_has_to_have_run(self):
        self.leave("a.xml", ("shop.ClockTest", "ticks", ""))
        self.assertEqual(self.left(both={**CLOCK, "shop.WatchTest": ["winds"]}), ["both"])

    def test_a_failure_that_is_nobodys_leaves_doubt_about_all(self):
        self.leave("a.xml", ("shop.ClockTest", "ticks", ""), ("shop.Setup", "database", "<failure/>"))
        self.assertEqual(self.left(clock=CLOCK), ["clock"])

    def test_so_does_a_report_that_cannot_be_read(self):
        self.leave("a.xml", ("shop.ClockTest", "ticks", ""))
        (self.root / "b.xml").write_text("<testsuite>", encoding="utf-8")
        self.assertEqual(self.left(clock=CLOCK), ["clock"])

    def test_pytest_names_a_file_that_it_could_not_import(self):
        self.leave("a.xml", ("tests.test_a.Money", "test_x", ""), ("", "tests.test_b", "<error/>"))
        self.assertEqual(self.left(a={"tests.test_a": ["test_x"]}, b={"tests.test_b": ["test_y"]}), ["b"])

    def test_what_was_there_before_the_run_says_nothing(self):
        self.leave("a.xml", ("shop.ClockTest", "ticks", ""))
        os.utime(self.root / "a.xml", (1000, 1000))
        self.assertEqual(reports.not_passed({"clock": CLOCK}, reports.find([str(self.root)], 2000)), ["clock"])

    def test_it_runs_without_skyhook(self):
        self.leave("a.xml", ("shop.ClockTest", "ticks", ""))
        (self.root / "planned").write_text(json.dumps({"clock": CLOCK, "bill": BILL}), encoding="utf-8")
        done = subprocess.run([sys.executable, "-I", reports.__file__, str(self.root / "planned"), str(self.root / "a.xml"), str(self.root / "nowhere")],
                              capture_output=True, text=True, check=True)
        self.assertEqual(done.stdout, "bill\n")
