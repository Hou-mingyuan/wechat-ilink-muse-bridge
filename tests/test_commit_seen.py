#!/usr/bin/env python3
"""Regression tests for the seen/commit fail-closed fix (review 2026-12-10).

Pinned behavior: mark_seen() reports whether the ids were actually
recorded, and _commit_payload() only advances the cursor when they
were. A corrupt seen_ids.json must make the commit FAIL (cursor
unmoved, corrupt file left untouched) instead of reporting COMMIT_OK
— the old code returned COMMIT_OK while persisting nothing, which
contradicted the "seen ids are persisted BEFORE the cursor" guarantee
in _commit_payload's own docstring.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_commit_seen.py
"""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-commitseen-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

ilink.BRIDGE = DATA_DIR
ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")


class MarkSeenTest(unittest.TestCase):
    def setUp(self):
        # Pin paths per-test: other modules in the suite pin them too,
        # and import-time pinning does not survive the full run.
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-1"}, f)

    def test_mark_seen_returns_true_on_success(self):
        self.assertTrue(ilink.mark_seen(["1", "2"]))
        self.assertEqual(ilink.load_seen(), ["1", "2"])

    def test_mark_seen_returns_true_when_nothing_new(self):
        self.assertTrue(ilink.mark_seen([]))
        ilink.mark_seen(["1"])
        self.assertTrue(ilink.mark_seen(["1"]))  # already recorded

    def test_mark_seen_returns_false_on_corrupt_file(self):
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")
        self.assertFalse(ilink.mark_seen(["1"]))
        # The corrupt file is left in place, never overwritten.
        with open(ilink.SEEN_FILE) as f:
            self.assertEqual(f.read(), "{broken")
        self.assertEqual(ilink.load_seen(), [])

    def test_mark_seen_first_run_missing_file(self):
        # Fresh deploy: no seen file yet — the first commit must work.
        self.assertFalse(os.path.exists(ilink.SEEN_FILE))
        self.assertTrue(ilink.mark_seen(["1"]))
        self.assertEqual(ilink.load_seen(), ["1"])


class CommitSeenTest(unittest.TestCase):
    def setUp(self):
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-1"}, f)

    def session_cursor(self):
        with open(ilink.SESSION_FILE) as f:
            return json.load(f).get("cursor")

    def test_corrupt_seen_commit_fails_cursor_unmoved(self):
        # The review's reproduction, verbatim: corrupt seen file,
        # commit a batch, expect failure — not COMMIT_OK.
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")
        ok, message = ilink._commit_payload(
            {"cursor": "BUF-2", "ids": ["4242"]})
        self.assertFalse(ok)
        self.assertEqual(message, "COMMIT_ERROR:seen not persisted")
        self.assertEqual(self.session_cursor(), "BUF-1")
        with open(ilink.SEEN_FILE) as f:
            self.assertEqual(f.read(), "{broken")
        self.assertEqual(ilink.load_seen(), [])

    def test_corrupt_seen_commit_retried_after_repair(self):
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")
        ok, _ = ilink._commit_payload({"cursor": "BUF-2", "ids": ["4242"]})
        self.assertFalse(ok)
        # Operator repairs the file (valid JSON, e.g. the ids known good).
        with open(ilink.SEEN_FILE, "w") as f:
            json.dump([], f)
        ok, message = ilink._commit_payload(
            {"cursor": "BUF-2", "ids": ["4242"]})
        self.assertTrue(ok)
        self.assertEqual(message, "COMMIT_OK")
        self.assertEqual(self.session_cursor(), "BUF-2")
        self.assertEqual(ilink.load_seen(), ["4242"])

    def test_empty_ids_commit_advances_cursor_despite_corrupt_seen(self):
        # Nothing to record, so there is nothing the corrupt file can
        # block: advancing the cursor is safe.
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")
        ok, message = ilink._commit_payload({"cursor": "BUF-2", "ids": []})
        self.assertTrue(ok)
        self.assertEqual(message, "COMMIT_OK")
        self.assertEqual(self.session_cursor(), "BUF-2")

    def test_cli_commit_exits_1_on_corrupt_seen(self):
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(json.dumps(
            {"cursor": "BUF-2", "ids": ["4242"]}))
        try:
            buf = io.StringIO()
            with __import__("contextlib").redirect_stdout(buf):
                code = ilink.cmd_commit()
        finally:
            sys.stdin = old_stdin
        self.assertEqual(code, 1)
        self.assertIn("COMMIT_ERROR:seen not persisted", buf.getvalue())
        self.assertEqual(self.session_cursor(), "BUF-1")


if __name__ == "__main__":
    unittest.main()
