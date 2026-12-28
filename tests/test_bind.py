#!/usr/bin/env python3
"""Tests for the first-owner binding window (`ilink.py bind`).

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_bind.py

Pinned behavior (2026-10-23): binding is a dedicated, bounded setup
window — NOT a permanent first-come mode in poll. Inside one window
(default 600s) the first sender becomes the owner, is written to
owner.json BEFORE the welcome goes out, and receives the welcome as
three separate bubbles. The binding batch is only committed after the
welcome completes; progress is persisted per bubble so a crash resumes
instead of re-binding. A lapsed window exits 3 (BIND_TIMEOUT) so the
deploying agent can remind the human and open a fresh window. Normal
polling stays deny-by-default throughout.
"""
import contextlib
import fcntl
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-bind-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402


def make_msg(mid, sender, ctx=None):
    return {
        "message_id": mid,
        "message_type": 1,
        "from_user_id": sender,
        "context_token": ctx or f"ctx-{sender}",
        "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
    }


class FakeAPI:
    """Routes getupdates / sendmessage; records every welcome bubble."""

    def __init__(self):
        self.payloads = []
        self.sent = []          # list of (to_user_id, context_token, text)
        self.send_fail_at = None  # 0-based bubble index that returns code 9
        self.calls = 0

    def __call__(self, method, path, body=None, token=None, timeout=None):
        self.calls += 1
        if "getupdates" in path:
            gate = getattr(self, "block_getupdates", None)
            if gate is not None:
                started, release = gate
                started.set()
                release.wait(timeout=10)
            if self.payloads:
                return self.payloads.pop(0)
            return {"msgs": [], "get_updates_buf": "BUF-1"}
        if "sendmessage" in path:
            idx = len(self.sent)
            msg = body["msg"]
            text = msg["item_list"][0]["text_item"]["text"]
            self.sent.append((msg["to_user_id"], msg.get("context_token"), text))
            if self.send_fail_at is not None and idx == self.send_fail_at:
                return {"code": 9, "errmsg": "boom"}
            return {"code": 0, "message_id": 1000 + idx}
        raise AssertionError(f"unexpected api path: {path}")


def run_bind(wait_secs=5):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ilink.cmd_bind(wait_secs)
    return code, buf.getvalue()


def read_json(name):
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


class BindTest(unittest.TestCase):
    def setUp(self):
        # Pin paths per-test: other modules in the suite pin them too.
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
        # Round 4, M-14: the welcome bubbles are recorded in the send
        # ledger, so the ledger must be pinned (and wiped by the
        # cleanup below) like the other state files — otherwise the
        # ledger of whichever module ran before this one leaks across
        # bind tests, and a later test reusing the same binding
        # message id (several tests bind with message 11) would see
        # the earlier test's welcome entries as already sent and skip
        # sending entirely.
        ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
        ilink.SEND_LEDGER_LOCK_FILE = os.path.join(DATA_DIR, "send_ledger.lock")
        ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
        ilink.SEND_APP_ERROR_STREAK_FILE = os.path.join(
            DATA_DIR, "send_app_error_streak.json")
        ilink.DOWNLINK_DEAD_STATE_FILE = os.path.join(
            DATA_DIR, "downlink_dead.json")
        ilink.TOKEN_STALE_FILE = os.path.join(DATA_DIR, "token_stale.json")
        ilink.DELIVERY_PENDING_FILE = os.path.join(
            DATA_DIR, "delivery_pending.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-1"}, f)
        self.api = FakeAPI()
        self._orig_api = ilink.api
        ilink.api = self.api
        self.addCleanup(self._restore)

    def _restore(self):
        ilink.api = self._orig_api

    def _read_audit(self):
        if not os.path.exists(ilink.SEND_AUDIT_FILE):
            return []
        with open(ilink.SEND_AUDIT_FILE) as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_welcome_bubbles_are_audited(self):
        # Issue #23: the welcome path used to leave no audit row, so a
        # failed bubble was invisible — only BIND_WELCOME_FAILED with
        # no detail. Every bubble is now audited like any other send.
        self.api.payloads = [{
            "msgs": [make_msg(11, "owner-1", "ctx-A")],
            "get_updates_buf": "BUF-2",
        }]
        code, out = run_bind()
        self.assertEqual(code, 0)
        rows = self._read_audit()
        self.assertEqual(len(rows), len(ilink.WELCOME_MESSAGES))
        client_ids = []
        for row in rows:
            self.assertEqual(row["direction"], "send")
            self.assertEqual(row["result"], "ok")
            self.assertEqual(row["to"], "owner-1")
            self.assertIn("elapsed_ms", row)
            client_ids.append(row["client_id"])
        self.assertEqual(len(set(client_ids)), len(client_ids))
        self.assertTrue(all(c.startswith("muse-wechat-bind-")
                            for c in client_ids))

    def test_welcome_failure_is_audited(self):
        # Issue #23 (Yena1497): BIND_WELCOME_FAILED left nothing in
        # the audit log to inspect. The failed bubble now has an
        # app_error row; the bubble before it stays ok.
        self.api.payloads = [{
            "msgs": [make_msg(7, "owner-1")],
            "get_updates_buf": "BUF-2",
        }]
        self.api.send_fail_at = 1  # second bubble fails at the app layer
        code, out = run_bind()
        self.assertEqual(code, 1)
        self.assertIn("BIND_WELCOME_FAILED:2", out)
        rows = self._read_audit()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["result"], "ok")
        self.assertEqual(rows[1]["result"], "app_error")
        self.assertEqual(rows[1]["direction"], "send")
        self.assertEqual(rows[1]["to"], "owner-1")

    def test_first_sender_binds_and_gets_three_welcomes(self):
        self.api.payloads = [{
            "msgs": [make_msg(11, "owner-1", "ctx-A"), make_msg(12, "owner-1", "ctx-B")],
            "get_updates_buf": "BUF-2",
        }]
        code, out = run_bind()
        self.assertEqual(code, 0)
        self.assertIn("BIND_WAITING:5", out)
        self.assertIn("BIND_OK:owner-1", out)
        owner = read_json("owner.json")
        self.assertEqual(owner["owner_id"], "owner-1")
        self.assertEqual(owner["owner_ids"], ["owner-1"])
        # Exactly three bubbles, in order, to the winner, latest ctx.
        self.assertEqual([t for _, _, t in self.api.sent],
                         list(ilink.WELCOME_MESSAGES))
        self.assertTrue(all(to == "owner-1" for to, _, _ in self.api.sent))
        self.assertTrue(all(ctx == "ctx-B" for _, ctx, _ in self.api.sent))
        # Contacts cached for later proactive pushes.
        self.assertEqual(read_json("contacts.json")["owner-1"]["context_token"],
                         "ctx-B")
        # Binding batch committed only after the welcome: cursor + seen.
        with open(ilink.SESSION_FILE) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-2")
        self.assertEqual(sorted(ilink.load_seen()), ["11", "12"])
        # No leftover claim state.
        self.assertEqual(read_json("bind_state.json"), {})

    def test_first_sender_wins_other_sender_queued_for_approval(self):
        self.api.payloads = [{
            "msgs": [make_msg(1, "first"), make_msg(2, "second")],
            "get_updates_buf": "BUF-2",
        }]
        code, _ = run_bind()
        self.assertEqual(code, 0)
        self.assertEqual(read_json("owner.json")["owner_id"], "first")
        self.assertTrue(all(to == "first" for to, _, _ in self.api.sent))
        book = read_json("unknown_senders.json")
        self.assertEqual(book["second"]["count"], 1)
        self.assertEqual(sorted(ilink.load_seen()), ["1", "2"])

    def test_timeout_returns_3_and_binds_nobody(self):
        code, out = run_bind(wait_secs=0)
        self.assertEqual(code, 3)
        self.assertIn("BIND_TIMEOUT", out)
        self.assertEqual(read_json("owner.json"), {})
        self.assertEqual(self.api.sent, [])

    def test_already_bound_is_a_noop(self):
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            json.dump({"owner_id": "owner-1", "owner_ids": ["owner-1"]}, f)
        code, out = run_bind()
        self.assertEqual(code, 0)
        self.assertIn("ALREADY_BOUND:owner-1", out)
        self.assertEqual(self.api.calls, 0)
        self.assertEqual(self.api.sent, [])

    def test_welcome_failure_keeps_claim_and_resumes(self):
        self.api.payloads = [{
            "msgs": [make_msg(7, "owner-1")],
            "get_updates_buf": "BUF-2",
        }]
        self.api.send_fail_at = 1  # second bubble fails at the app layer
        code, out = run_bind()
        self.assertEqual(code, 1)
        self.assertIn("BIND_WELCOME_FAILED:2", out)
        # The claim stands (window closed to everyone else) ...
        self.assertEqual(read_json("owner.json")["owner_id"], "owner-1")
        state = read_json("bind_state.json")
        self.assertEqual(state["welcome_sent"], 1)
        # ... but the batch is NOT committed yet.
        with open(ilink.SESSION_FILE) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-1")
        self.assertEqual(ilink.load_seen(), [])
        # Re-running bind resumes the welcome where it stopped: only
        # bubbles 2 and 3 go out, then the batch commits.
        self.api.send_fail_at = None
        sent_before = len(self.api.sent)
        code, out = run_bind()
        self.assertEqual(code, 0)
        self.assertIn("BIND_OK:owner-1", out)
        self.assertEqual([t for _, _, t in self.api.sent[sent_before:]],
                         list(ilink.WELCOME_MESSAGES[1:]))
        with open(ilink.SESSION_FILE) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-2")
        self.assertEqual(ilink.load_seen(), ["7"])
        self.assertEqual(read_json("bind_state.json"), {})

class BindDriverLockTest(unittest.TestCase):
    """Bind must be the only poller (review 2026-12-10, P1): it holds
    the shared driver lock for the whole window, and the claim state
    machine survives a crash between bind_state and owner.json."""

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
        self.api = FakeAPI()
        self._orig_api = ilink.api
        ilink.api = self.api
        self.addCleanup(self._restore)
        self.state_dir = os.environ["ILINK_HOOK_STATE_DIR"]
        # The state dir is shared across tests in this module: drop any
        # driver-lock/heartbeat leftovers so each test starts clean.
        for name in ("ilink-driver.lock", "ilink-daemon-heartbeat"):
            try:
                os.remove(os.path.join(self.state_dir, name))
            except FileNotFoundError:
                pass

    def _restore(self):
        ilink.api = self._orig_api

    def test_bind_holds_driver_lock_during_window(self):
        polling_started = threading.Event()
        release_poll = threading.Event()
        self.api.block_getupdates = (polling_started, release_poll)
        self.api.payloads = [{
            "msgs": [make_msg(11, "owner-1", "ctx-A")],
            "get_updates_buf": "BUF-2",
        }]
        result = {}

        def run():
            result["code"], result["out"] = run_bind(wait_secs=5)

        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(polling_started.wait(timeout=5))
        # While bind is inside its window, no other driver can take
        # the lock — the binding message cannot be consumed elsewhere.
        self.assertIsNone(ilink._daemon_acquire_driver_lock(
            self.state_dir, timeout=0))
        release_poll.set()
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertEqual(result["code"], 0)
        self.assertIn("BIND_OK:owner-1", result["out"])
        # And the lock is free again once bind exits.
        lock_f = ilink._daemon_acquire_driver_lock(self.state_dir, timeout=0)
        self.assertIsNotNone(lock_f)
        lock_f.close()

    def test_bind_refuses_when_daemon_holds_lock(self):
        lock_f = open(os.path.join(self.state_dir, "ilink-driver.lock"), "w")
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        hb = os.path.join(self.state_dir, "ilink-daemon-heartbeat")
        open(hb, "w").close()  # fresh heartbeat: the holder is the daemon
        try:
            code, out = run_bind(wait_secs=5)
        finally:
            lock_f.close()
        self.assertEqual(code, 5)
        self.assertIn("BIND_DRIVER_RUNNING", out)
        self.assertEqual(self.api.calls, 0)
        self.assertEqual(read_json("owner.json"), {})

    def test_bind_waits_for_hook_round_lock(self):
        locked = threading.Event()

        def holder():
            f = open(os.path.join(self.state_dir, "ilink-driver.lock"), "w")
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked.set()
            time.sleep(0.5)
            f.close()

        t = threading.Thread(target=holder)
        t.start()
        self.assertTrue(locked.wait(timeout=5))
        # No daemon heartbeat: the holder is a hook round, so bind
        # waits for the gap instead of refusing.
        self.api.payloads = [{
            "msgs": [make_msg(11, "owner-1", "ctx-A")],
            "get_updates_buf": "BUF-2",
        }]
        code, out = run_bind(wait_secs=5)
        t.join(timeout=5)
        self.assertEqual(code, 0)
        self.assertIn("BIND_OK:owner-1", out)

    def test_crash_between_bind_state_and_owner_resumes(self):
        # Simulate a crash after save_bind_state, before save_owner:
        # the claim exists, owner.json does not. A re-run must finish
        # the claim instead of dropping it.
        with open(os.path.join(DATA_DIR, "bind_state.json"), "w") as f:
            json.dump({
                "owner_id": "owner-1", "context_token": "ctx-A",
                "claim_id": "7", "claimed_at": int(time.time()),
                "welcome_sent": 0,
                "commit": {"cursor": "BUF-2", "ids": ["7"]},
            }, f)
        code, out = run_bind(wait_secs=5)
        self.assertEqual(code, 0)
        self.assertIn("BIND_OK:owner-1", out)
        self.assertEqual(read_json("owner.json")["owner_id"], "owner-1")
        self.assertEqual([t for _, _, t in self.api.sent],
                         list(ilink.WELCOME_MESSAGES))
        with open(ilink.SESSION_FILE) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-2")
        self.assertEqual(ilink.load_seen(), ["7"])
        self.assertEqual(read_json("bind_state.json"), {})

    def test_stale_claim_cleared_fresh_window_opens(self):
        with open(os.path.join(DATA_DIR, "bind_state.json"), "w") as f:
            json.dump({
                "owner_id": "old-owner", "context_token": "ctx-old",
                "claim_id": "1",
                "claimed_at": int(time.time()) - 25 * 3600,
                "welcome_sent": 0,
                "commit": {"cursor": "BUF-9", "ids": ["1"]},
            }, f)
        self.api.payloads = [{
            "msgs": [make_msg(11, "owner-1", "ctx-A")],
            "get_updates_buf": "BUF-2",
        }]
        code, out = run_bind(wait_secs=5)
        self.assertEqual(code, 0)
        self.assertEqual(read_json("owner.json")["owner_id"], "owner-1")

    def test_no_winner_commit_does_not_advance_cursor_when_seen_corrupt(self):
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")
        echo = {"message_id": 99, "message_type": 2, "from_user_id": "bot",
                "item_list": []}
        self.api.payloads = [{
            "msgs": [echo], "get_updates_buf": "BUF-2",
        }]
        code, out = run_bind(wait_secs=1)
        self.assertEqual(code, 3)  # window times out; nobody binds
        with open(ilink.SESSION_FILE) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-1")
        with open(ilink.SEEN_FILE) as f:
            self.assertEqual(f.read(), "{broken")



if __name__ == "__main__":
    unittest.main()
