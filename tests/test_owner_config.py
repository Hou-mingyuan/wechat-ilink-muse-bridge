#!/usr/bin/env python3
"""Regression tests for the owner.json damage distinction (review 2026-12-10, round 3).

Pinned behavior: a missing owner.json is the deliberate unbound state
(deny everyone, cursor still advances past strangers by design), but a
present-but-unreadable owner.json (bad JSON, wrong structure,
permission error) is a config error — the poll round must fail closed
(OWNER_CONFIG_ERROR, no commit, cursor unmoved) so the owner's
messages are re-fetched once the file is fixed instead of being
silently skipped forever.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_owner_config.py
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-ownercfg-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

ilink.BRIDGE = DATA_DIR
ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")

RAW_MSG = {
    "message_id": 4242,
    "message_type": 1,
    "from_user_id": "u1",
    "context_token": "ctx-1",
    "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
}
API_PAYLOAD = {"msgs": [RAW_MSG], "get_updates_buf": "BUF-2"}


def fake_api(*args, **kwargs):
    return API_PAYLOAD


class OwnerConfigTest(unittest.TestCase):
    def setUp(self):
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
        self._orig_api = ilink.api
        ilink.api = fake_api
        self.addCleanup(self._restore)

    def _restore(self):
        ilink.api = self._orig_api

    def _write_owner(self, content):
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            f.write(content)

    def _run_poll(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_poll()
        return code, buf.getvalue()

    def session_cursor(self):
        with open(ilink.SESSION_FILE) as f:
            return json.load(f).get("cursor")

    def test_load_owner_ids_missing_is_empty(self):
        self.assertFalse(os.path.exists(os.path.join(DATA_DIR, "owner.json")))
        self.assertEqual(ilink.load_owner_ids(), set())

    def test_load_owner_ids_corrupt_raises(self):
        self._write_owner("{broken")
        with self.assertRaises(ilink.OwnerConfigError):
            ilink.load_owner_ids()

    def test_load_owner_ids_wrong_structure_raises(self):
        self._write_owner('["u1"]')
        with self.assertRaises(ilink.OwnerConfigError):
            ilink.load_owner_ids()
        self._write_owner('{"owner_ids": "u1"}')
        with self.assertRaises(ilink.OwnerConfigError):
            ilink.load_owner_ids()

    def test_load_owner_ids_valid_empty_is_empty(self):
        self._write_owner('{"owner_ids": []}')
        self.assertEqual(ilink.load_owner_ids(), set())

    def test_corrupt_owner_json_fails_poll_closed(self):
        # The reviewer's reproduction: the owner's message must NOT be
        # skipped-and-committed when the allowlist is damaged.
        self._write_owner("{broken")
        status, payload = ilink._poll_round()
        self.assertEqual(status, "owner_config_error")
        self.assertIn("owner.json", payload["error"])
        code, out = self._run_poll()
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("OWNER_CONFIG_ERROR:"))
        # Nothing was queued, seen, or committed: the batch comes back
        # once owner.json is fixed.
        self.assertEqual(self.session_cursor(), "BUF-1")
        self.assertEqual(ilink.load_seen(), [])

    def test_wrong_structure_fails_poll_closed(self):
        self._write_owner('{"owner_ids": "u1"}')
        status, _ = ilink._poll_round()
        self.assertEqual(status, "owner_config_error")
        self.assertEqual(self.session_cursor(), "BUF-1")

    def test_missing_owner_json_still_denies_but_commits(self):
        # Unbound is a different state from damaged: strangers are
        # filtered, but the cursor advances past them by design (the
        # server will not redeliver, and the queue must not jam).
        code, out = self._run_poll()
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["msgs"], [])
        self.assertEqual(payload["commit"], {"cursor": "BUF-2", "ids": ["4242"]})

    def test_valid_empty_owner_ids_still_denies_but_commits(self):
        self._write_owner('{"owner_ids": []}')
        code, out = self._run_poll()
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["msgs"], [])
        self.assertEqual(payload["commit"]["ids"], ["4242"])

    def test_health_reports_owner_config_error(self):
        self._write_owner("{broken")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_health(offline=True)
        self.assertEqual(code, 1)  # warnings, not broken
        self.assertIn("CONFIG ERROR", buf.getvalue())
        self.assertIn("owner config unreadable", buf.getvalue())


class DaemonOwnerConfigTest(unittest.TestCase):
    """The daemon must write owner_config_error status (not ok, not a
    silent skip) and land nothing when the allowlist is damaged."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-ownercfg-daemon-")
        self.bridge = os.path.join(self.dir, "bridge")
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.bridge)
        os.makedirs(self.state)
        self.saved = {a: getattr(ilink, a) for a in (
            "BRIDGE", "SESSION_FILE", "CONTACTS_FILE", "SEEN_FILE",
            "SEND_AUDIT_FILE", "SEND_LEDGER_FILE", "SEND_LEDGER_LOCK_FILE",
            "DELIVERY_PENDING_FILE", "QUOTE_CACHE_FILE",
            "QUOTE_CACHE_LOCK_FILE", "TOKEN_STALE_FILE", "MEDIA_DIR")}
        ilink.BRIDGE = self.bridge
        ilink.SESSION_FILE = os.path.join(self.bridge, "session.json")
        ilink.CONTACTS_FILE = os.path.join(self.bridge, "contacts.json")
        ilink.SEEN_FILE = os.path.join(self.bridge, "seen_ids.json")
        ilink.SEND_AUDIT_FILE = os.path.join(self.bridge, "send_audit.jsonl")
        ilink.SEND_LEDGER_FILE = os.path.join(self.bridge, "send_ledger.json")
        ilink.SEND_LEDGER_LOCK_FILE = os.path.join(self.bridge, "send_ledger.lock")
        ilink.DELIVERY_PENDING_FILE = os.path.join(self.bridge, "delivery_pending.json")
        ilink.QUOTE_CACHE_FILE = os.path.join(self.bridge, "quote_cache.json")
        ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(self.bridge, "quote_cache.lock")
        ilink.TOKEN_STALE_FILE = os.path.join(self.bridge, "token_stale.json")
        ilink.MEDIA_DIR = os.path.join(self.bridge, "media")
        os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
        self.saved_api = ilink.api
        ilink.api = fake_api
        with open(os.path.join(self.bridge, "session.json"), "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-0"}, f)
        with open(os.path.join(self.bridge, "owner.json"), "w") as f:
            f.write("{broken")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def tearDown(self):
        ilink.api = self.saved_api
        for a, v in self.saved.items():
            setattr(ilink, a, v)
        ilink._daemon_stop_requested = False

    def test_daemon_reports_owner_config_error_and_lands_nothing(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_daemon(state_dir=self.state, once=True)
        self.assertEqual(code, 0)
        # once=True exits after the round, so finally overwrites the
        # status file with "stopped" — the round's error is in the log,
        # and in a real (non-once) run the status file would keep
        # owner_config_error while the daemon backs off.
        with open(os.path.join(self.state, "ilink-daemon.log")) as f:
            self.assertIn("OWNER_CONFIG_ERROR", f.read())
        self.assertFalse(os.path.exists(os.path.join(self.state, "ilink-pending.json")))
        with open(os.path.join(self.bridge, "session.json")) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-0")
        self.assertEqual(ilink.load_seen(), [])


if __name__ == "__main__":
    unittest.main()
