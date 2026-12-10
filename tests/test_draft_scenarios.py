"""Tests for scripts/draft_scenarios.py with the fake model; no network.

Set STATEGUARD_BUILD_DIR to a build directory holding stateguard-check (CTest
does this).
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "draft_scenarios.py")
REPLIES = os.path.join(ROOT, "tests", "draft_scenarios")
BUILD_DIR = os.environ.get("STATEGUARD_BUILD_DIR", os.path.join(ROOT, "build"))


def run(*args):
    env = dict(os.environ)
    env.pop("META_API_KEY", None)
    return subprocess.run([sys.executable, SCRIPT, "--build-dir", BUILD_DIR, *args],
                          capture_output=True, text=True, env=env)


def fake(*names):
    return "fake:" + ",".join(os.path.join(REPLIES, name) for name in names)


class DraftScenariosTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def drafts(self):
        with open(os.path.join(self.tmp.name, "drafts.json"), encoding="utf-8") as handle:
            return json.load(handle)

    def test_draft_with_the_requested_result_is_kept(self):
        proc = run("--scenario", "cancel-reclaims", "--model", fake("cancel_reclaims.txt"),
                   "--output", self.tmp.name)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        result = self.drafts()["results"][0]
        self.assertTrue(result["kept"])
        self.assertEqual(result["attempts"][0]["status"], "violation")
        self.assertIn("premature_reclaim", result["attempts"][0]["categories"])
        with open(os.path.join(self.tmp.name, "cancel-reclaims.sgtrace"),
                  encoding="utf-8") as handle:
            self.assertEqual(handle.read(), result["trace"])

    def test_fenced_reply_is_read_and_checked(self):
        proc = run("--scenario", "cancel-waits", "--model", fake("cancel_waits.txt"),
                   "--output", self.tmp.name)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.drafts()["summary"]["kept_on_first_attempt"], 1)

    def test_wrong_result_is_rejected_and_the_report_is_sent_back(self):
        proc = run("--scenario", "cancel-waits", "--model",
                   fake("cancel_reclaims.txt", "cancel_waits.txt"), "--output", self.tmp.name)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        attempts = self.drafts()["results"][0]["attempts"]
        self.assertEqual([a["stage"] for a in attempts], ["checked", "kept"])
        self.assertIn("status is violation, not clean", attempts[0]["reason"])

    def test_wrong_result_twice_is_not_kept(self):
        proc = run("--scenario", "cancel-waits", "--model", fake("cancel_reclaims.txt"),
                   "--output", self.tmp.name)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "cancel-waits.sgtrace")))
        summary = self.drafts()["summary"]
        self.assertEqual((summary["kept"], summary["drafts"], summary["drafts_parsed"]),
                         (0, 2, 2))

    def test_missing_category_is_rejected(self):
        proc = run("--describe", "A buffer is reused.", "--expect",
                   "violation:stale_generation", "--model", fake("cancel_reclaims.txt"),
                   "--max-attempts", "1", "--output", self.tmp.name)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("no finding has the category stale_generation",
                      self.drafts()["results"][0]["attempts"][0]["reason"])

    def test_unparsable_and_empty_replies_are_rejected(self):
        proc = run("--scenario", "cancel-reclaims", "--model",
                   fake("no_trace.txt", "malformed.txt"), "--output", self.tmp.name)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        attempts = self.drafts()["results"][0]["attempts"]
        self.assertEqual([a["stage"] for a in attempts], ["reply", "parse"])
        self.assertEqual(self.drafts()["summary"]["drafts_parsed"], 0)

    def test_document_example_is_rejected_as_a_copy(self):
        with open(os.path.join(ROOT, "docs", "TRACE-FORMAT.md"), encoding="utf-8") as handle:
            example = re.search(r"```text\n(STATEGUARD_TRACE\|1\nallocate.*?)```",
                                handle.read(), re.S).group(1)
        path = os.path.join(self.tmp.name, "copy.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(example)
        proc = run("--scenario", "two-consumers-released", "--model", "fake:" + path,
                   "--max-attempts", "1")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("copy: the draft repeats a document example", proc.stdout)

    def test_dry_run_prints_the_request_without_a_key(self):
        proc = run("--scenario", "stale-generation", "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        request = json.loads(proc.stdout)
        self.assertEqual(request["headers"]["Authorization"], "Bearer <redacted>")
        self.assertIn("# Trace format, schema 1", request["body"]["messages"][0]["content"])
        self.assertIn("`stale_generation`", request["body"]["messages"][1]["content"])

    def test_missing_key_is_a_tooling_error(self):
        proc = run("--scenario", "stale-generation", "--max-attempts", "1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("META_API_KEY", proc.stderr)

    def test_list(self):
        proc = run("--list")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("reconnect-misattributed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
