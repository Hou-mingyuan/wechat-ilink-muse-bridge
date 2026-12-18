#!/usr/bin/env python3
"""Tests for ilink.py's rotate-chatlog monthly archive.

Past-month chatlog.md lines move into per-month files
(chatlog-YYYY-MM.md); current-month and undated lines stay in place,
so the worker's "read the last 30 lines" still works after rotation.
A second run finds nothing old (ROTATE_NOTHING), and a missing
chatlog is ROTATE_NOTHING, not an error.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_chatlog_rotate.py
"""
import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-rotate-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
import ilink  # noqa: E402


def _pin_paths():
    ilink.BRIDGE = DATA_DIR
    os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR


_pin_paths()


class RotateChatlogTests(unittest.TestCase):
    def setUp(self):
        _pin_paths()
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.unlink(path)
        self.chatlog = os.path.join(DATA_DIR, "chatlog.md")

    def _run(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ilink.cmd_rotate_chatlog()
        return rc, buf.getvalue()

    def _read(self, path):
        with open(path) as f:
            return f.read()

    def test_archives_past_months_keeps_current_and_undated(self):
        today = time.strftime("%Y-%m-%d", time.localtime())
        with open(self.chatlog, "w") as f:
            f.write("[2000-01-05 10:00] 用户：old january\n")
            f.write("[2000-02-05 10:00] 我：old february\n")
            f.write(f"[{today} 10:00] 用户：new\n")
            f.write("no date prefix line\n")
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("ROTATE_OK", out)
        self.assertIn("old january",
                      self._read(os.path.join(DATA_DIR, "chatlog-2000-01.md")))
        self.assertIn("old february",
                      self._read(os.path.join(DATA_DIR, "chatlog-2000-02.md")))
        rest = self._read(self.chatlog)
        self.assertIn("new", rest)
        self.assertIn("no date prefix line", rest)
        self.assertNotIn("old january", rest)
        self.assertNotIn("old february", rest)

    def test_crash_between_append_and_replace_is_idempotent(self):
        # Simulate a crash after the archive append but before the
        # chatlog replace: the retry must not duplicate lines
        # (review 2026-12-10, P2 — the old append-then-replace
        # archived the same lines twice on retry).
        with open(self.chatlog, "w") as f:
            f.write("[2000-01-05 10:00] 用户：old january\n")
            f.write("[2000-01-06 10:00] 用户：second line\n")
        real_replace = os.replace

        def flaky_replace(src, dst):
            if dst == self.chatlog:
                raise OSError("crash")
            return real_replace(src, dst)

        with mock.patch.object(os, "replace", side_effect=flaky_replace):
            rc, out = self._run()
        self.assertEqual(rc, 1)
        self.assertIn("ROTATE_FAILED", out)
        # The archive got the lines; the chatlog is untouched.
        archive = os.path.join(DATA_DIR, "chatlog-2000-01.md")
        self.assertEqual(self._read(archive).count("old january"), 1)
        self.assertIn("old january", self._read(self.chatlog))
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("ROTATE_OK", out)
        self.assertEqual(self._read(archive).count("old january"), 1)
        self.assertEqual(self._read(archive).count("second line"), 1)
        self.assertNotIn("old january", self._read(self.chatlog))

    def test_genuine_duplicate_lines_archive_twice(self):
        line = "[2000-01-05 10:00] 用户：same line\n"
        with open(self.chatlog, "w") as f:
            f.write(line)
            f.write(line)
        rc, out = self._run()
        self.assertEqual(rc, 0)
        archive = os.path.join(DATA_DIR, "chatlog-2000-01.md")
        self.assertEqual(self._read(archive).count("same line"), 2)

    def test_second_run_is_nothing(self):
        today = time.strftime("%Y-%m-%d", time.localtime())
        with open(self.chatlog, "w") as f:
            f.write("[2000-01-05 10:00] 用户：old\n")
            f.write(f"[{today} 10:00] 用户：new\n")
        self._run()
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("ROTATE_NOTHING", out)

    def test_missing_chatlog_is_nothing(self):
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("ROTATE_NOTHING", out)


if __name__ == "__main__":
    unittest.main()
