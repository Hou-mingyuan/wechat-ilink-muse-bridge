#!/usr/bin/env python3
"""Tests for the hybrid poll daemon (`ilink.py daemon`).

The daemon is the resident half of the hybrid driver (AGENTS.md
section 2): it long-polls in-process, lands batches to
ilink-pending.json, lights typing, and commits the cursor, while the
hook keeps wake/alert/self-check. These tests run the daemon
in-process with ilink.api monkeypatched to a fake server (same
pattern as test_poll_commit.py), plus one subprocess test for the
SIGTERM graceful-stop path.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_hybrid_daemon.py
"""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-hybrid-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-hybrid-state-")
import ilink  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")

# Path constants the daemon touches (reassigned per test, restored after).
PATH_ATTRS = ("BRIDGE", "SESSION_FILE", "CONTACTS_FILE", "SEEN_FILE",
              "SEND_AUDIT_FILE", "SEND_LEDGER_FILE", "SEND_LEDGER_LOCK_FILE",
              "DELIVERY_PENDING_FILE", "QUOTE_CACHE_FILE",
              "QUOTE_CACHE_LOCK_FILE", "TOKEN_STALE_FILE", "MEDIA_DIR")

OWNER_MSG = {
    "message_id": 4242,
    "message_type": 1,
    "from_user_id": "u1",
    "context_token": "ctx-1",
    "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
}


def make_fake_server(script=None, calls=None):
    """Fake ilink.api. script is a list of getupdates payloads served
    in order (an empty list means every round returns no messages).
    Every call is appended to calls as (path, body)."""
    script = list(script if script is not None else [])
    calls = calls if calls is not None else []

    def fake_api(method, path, body=None, token=None, timeout=40):
        calls.append((path, body))
        if path == "ilink/bot/getupdates":
            if script:
                return script.pop(0)
            return {"code": 0, "msgs": [],
                    "get_updates_buf": (body or {}).get("get_updates_buf", "")}
        if path == "ilink/bot/getconfig":
            return {"typing_ticket": "TICKET-1"}
        if path == "ilink/bot/sendtyping":
            return {"ret": 0}
        raise AssertionError(f"unexpected api call: {path}")

    return fake_api


class HybridDaemonTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-hybrid-")
        self.bridge = os.path.join(self.dir, "bridge")
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.bridge)
        os.makedirs(self.state)
        self.saved_paths = {a: getattr(ilink, a) for a in PATH_ATTRS}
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
        self.calls = []
        with open(os.path.join(self.bridge, "session.json"), "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-0"}, f)
        with open(os.path.join(self.bridge, "owner.json"), "w") as f:
            json.dump({"owner_id": "u1", "owner_ids": ["u1"]}, f)
        with open(os.path.join(self.bridge, "contacts.json"), "w") as f:
            json.dump({"u1": {"context_token": "ctx-1"}}, f)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def tearDown(self):
        ilink.api = self.saved_api
        for a, v in self.saved_paths.items():
            setattr(ilink, a, v)
        ilink._daemon_stop_requested = False

    def run_daemon_once(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_daemon(state_dir=self.state, once=True)
        self.assertEqual(code, 0, buf.getvalue())
        return buf.getvalue()

    def pending(self):
        path = os.path.join(self.state, "ilink-pending.json")
        if not os.path.exists(path):
            return None
        with open(path) as f:
            return json.load(f)

    def daemon_log(self):
        path = os.path.join(self.state, "ilink-daemon.log")
        if not os.path.exists(path):
            return ""
        with open(path) as f:
            return f.read()

    def test_once_lands_batch_commits_and_lights_typing(self):
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [OWNER_MSG], "get_updates_buf": "BUF-1"}],
            self.calls)
        self.run_daemon_once()
        landed = self.pending()
        self.assertIsNotNone(landed)
        self.assertEqual(len(landed["msgs"]), 1)
        self.assertEqual(landed["msgs"][0]["text"], "hello")
        with open(os.path.join(self.bridge, "session.json")) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-1")
        with open(os.path.join(self.bridge, "seen_ids.json")) as f:
            self.assertIn("4242", json.load(f))
        # Typing was lit for the owner (getconfig + sendtyping start).
        paths = [p for p, _ in self.calls]
        self.assertIn("ilink/bot/getconfig", paths)
        typing = [b for p, b in self.calls if p == "ilink/bot/sendtyping"]
        self.assertEqual(len(typing), 1)
        self.assertEqual(typing[0]["ilink_user_id"], "u1")
        self.assertEqual(typing[0]["status"], 1)
        self.assertIn("received 1 message(s)", self.daemon_log())
        # Heartbeat + status files exist for the hook to read.
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "ilink-daemon-heartbeat")))
        with open(os.path.join(self.state, "ilink-daemon-status.json")) as f:
            self.assertEqual(json.load(f)["poll"], "stopped")

    def test_once_media_deferred_then_fetched(self):
        # Poll must not download (the old flow blocked the round for
        # up to 4 x 60s per item); the daemon fetches after landing +
        # committing, so the landed batch ends up ready.
        media_msg = {
            "message_id": 4242, "message_type": 1,
            "from_user_id": "u1", "context_token": "ctx-1",
            "item_list": [{"type": 2, "image_item": {"media": {
                "aes_key": "AAECAwQFBgcICQoLDA0ODw==",
                "full_url": "https://cdn.example/x.jpg"}}}],
        }
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [media_msg], "get_updates_buf": "BUF-1"}],
            self.calls)
        dl_calls = []
        orig_dl = ilink.download_media_item

        def fake_dl(item, t, on_progress=None):
            dl_calls.append((item, t))
            return "/tmp/media/x.jpg"

        ilink.download_media_item = fake_dl
        self.addCleanup(setattr, ilink, "download_media_item", orig_dl)
        self.run_daemon_once()
        landed = self.pending()
        self.assertIsNotNone(landed)
        entry = landed["msgs"][0]
        self.assertEqual(entry["media_status"], "ready")
        self.assertEqual(entry["media_path"], "/tmp/media/x.jpg")
        self.assertNotIn("media_item", entry)
        self.assertEqual(len(dl_calls), 1)  # fetched once, after landing
        self.assertEqual(dl_calls[0][1], 2)

    def test_no_duplicate_after_restart(self):
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [OWNER_MSG], "get_updates_buf": "BUF-1"}],
            self.calls)
        self.run_daemon_once()
        # Simulate the worker claiming the batch and finishing it.
        os.replace(os.path.join(self.state, "ilink-pending.json"),
                   os.path.join(self.state, "ilink-processing.json"))
        os.remove(os.path.join(self.state, "ilink-processing.json"))
        # Restart: the server has nothing new (cursor advanced).
        ilink.api = make_fake_server([], self.calls)
        self.run_daemon_once()
        self.assertIsNone(self.pending())
        bufs = [b.get("get_updates_buf") for p, b in self.calls
                if p == "ilink/bot/getupdates"]
        self.assertIn("BUF-1", bufs)  # second round polled from the new cursor

    def test_stranger_message_not_queued_but_cursor_advances(self):
        stranger = dict(OWNER_MSG, message_id=99, from_user_id="stranger")
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [stranger], "get_updates_buf": "BUF-1"}],
            self.calls)
        self.run_daemon_once()
        self.assertIsNone(self.pending())
        with open(os.path.join(self.bridge, "session.json")) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-1")
        with open(os.path.join(self.bridge, "unknown_senders.json")) as f:
            self.assertIn("stranger", json.load(f))

    def test_second_daemon_refuses_driver_lock(self):
        lock = ilink._daemon_acquire_driver_lock(self.state)
        self.assertIsNotNone(lock)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                # Short lock_timeout: the wait path is exercised, but the
                # test must not sit through the 120s production default.
                code = ilink.cmd_daemon(state_dir=self.state, once=True,
                                        lock_timeout=2)
            self.assertEqual(code, 2)
            self.assertIn("DAEMON_LOCK_HELD", buf.getvalue())
        finally:
            lock.close()

    def test_lock_wait_acquires_after_release(self):
        # The hook holds the lock for its whole ~19s round with only
        # 1-2ms gaps between rounds (production hook log), so a single
        # non-blocking attempt essentially never wins. The daemon must
        # wait on a blocking flock and be granted it when the holder
        # releases. Hold the lock in a worker thread, release after
        # 1s, and check the main-thread acquire wins well inside the
        # timeout instead of polling for the gap.
        import threading

        holder = open(os.path.join(self.state, "ilink-driver.lock"), "w")
        import fcntl as _fcntl

        _fcntl.flock(holder, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        released = threading.Event()

        def _release():
            time.sleep(1.0)
            holder.close()
            released.set()

        threading.Thread(target=_release, daemon=True).start()
        start = time.monotonic()
        lock = ilink._daemon_acquire_driver_lock(self.state, timeout=10)
        elapsed = time.monotonic() - start
        try:
            self.assertIsNotNone(lock, "daemon never acquired the lock")
            self.assertTrue(released.is_set())
            self.assertGreaterEqual(elapsed, 0.9)
            self.assertLess(elapsed, 10)
        finally:
            if lock is not None:
                lock.close()

    def test_no_token_round_logs_and_exits_once(self):
        os.remove(os.path.join(self.bridge, "session.json"))
        ilink.api = make_fake_server([], self.calls)
        self.run_daemon_once()
        self.assertIn("NO_TOKEN", self.daemon_log())
        self.assertEqual(self.calls, [])  # no api call without a token

    def test_token_expired_round_logs(self):
        # -14 after the stale window reports expired (seed an old marker).
        with open(os.path.join(self.bridge, "token_stale.json"), "w") as f:
            json.dump({"first_seen": int(time.time()) - 7200}, f)
        ilink.api = make_fake_server([{"code": -14}], self.calls)
        self.run_daemon_once()
        self.assertIn("TOKEN_EXPIRED", self.daemon_log())

    def test_pending_nonempty_skips_poll(self):
        with open(os.path.join(self.state, "ilink-pending.json"), "w") as f:
            json.dump({"msgs": [{"text": "old"}]}, f)
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [OWNER_MSG], "get_updates_buf": "BUF-1"}],
            self.calls)
        self.run_daemon_once()
        self.assertEqual(
            [p for p, _ in self.calls].count("ilink/bot/getupdates"), 0)
        self.assertEqual(self.pending()["msgs"][0]["text"], "old")

    def test_commit_pending_flushed_before_poll(self):
        staging = os.path.join(self.state, "ilink-commit-pending.json")
        with open(staging, "w") as f:
            json.dump({"cursor": "BUF-9", "ids": [4242]}, f)
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [], "get_updates_buf": "BUF-9"}],
            self.calls)
        self.run_daemon_once()
        self.assertFalse(os.path.exists(staging))
        with open(os.path.join(self.bridge, "session.json")) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-9")
        self.assertIn("retried pending commit OK", self.daemon_log())

    def spy_status_writes(self):
        """Record _daemon_write_status calls (poll, error), passing
        through to the real writer. The once-mode finally block ends
        every run by writing "stopped", so a failed commit's
        commit_error can only be observed while the run is in flight —
        hence the spy, not the status file."""
        seen = []
        orig = ilink._daemon_write_status

        def spy(state_dir, poll, msgs=0, error=""):
            seen.append((poll, error))
            return orig(state_dir, poll, msgs, error)

        ilink._daemon_write_status = spy
        self.addCleanup(setattr, ilink, "_daemon_write_status", orig)
        return seen

    def corrupt_seen(self):
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")

    def test_commit_failure_writes_commit_error_status(self):
        # A failing _commit_payload (cursor cannot land) must surface
        # as commit_error — not "ok" (review 2026-12-10, round 2).
        # The batch itself still lands: a failed commit must never
        # lose messages. Fix4 note: a corrupt seen file no longer
        # reaches this path — the poll round now fails closed first
        # with seen_corrupt (see test_fix4_driver_chain) — so the
        # failure here is injected at the commit step itself.
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [OWNER_MSG], "get_updates_buf": "BUF-1"}],
            self.calls)
        seen = self.spy_status_writes()
        with mock.patch.object(
                ilink, "_commit_payload",
                return_value=(False, "COMMIT_ERROR:seen not persisted")):
            self.run_daemon_once()
        polls = [p for p, _ in seen]
        self.assertIn("commit_error", polls)
        self.assertNotIn("ok", polls)
        errors = dict(seen)
        self.assertIn("commit failed", errors["commit_error"])
        staging = os.path.join(self.state, "ilink-commit-pending.json")
        self.assertTrue(os.path.exists(staging))
        with open(os.path.join(self.bridge, "session.json")) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-0")
        self.assertIsNotNone(self.pending())
        self.assertIn("COMMIT_FAILED", self.daemon_log())

    def test_commit_error_stays_visible_while_batch_unclaimed(self):
        # After a failed commit the next round must not overwrite the
        # status with "waiting" while the batch still sits in pending:
        # the flush only runs once the worker claims the batch, so
        # "waiting" would hide the stuck commit from the hook for as
        # long as the batch sits unclaimed. (Fix4: the failure is
        # injected at the commit step; a corrupt seen file fails the
        # poll round first now — see test_fix4_driver_chain.)
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [OWNER_MSG], "get_updates_buf": "BUF-1"}],
            self.calls)
        seen = self.spy_status_writes()
        with mock.patch.object(
                ilink, "_commit_payload",
                return_value=(False, "COMMIT_ERROR:seen not persisted")):
            self.run_daemon_once()
            self.assertIn("commit_error", [p for p, _ in seen])
            # Second round: batch still pending, nothing new polled.
            seen.clear()
            del self.calls[:]  # first round legitimately polled once
            ilink.api = make_fake_server([], self.calls)
            self.run_daemon_once()
        polls = [p for p, _ in seen]
        self.assertIn("commit_error", polls)
        self.assertNotIn("waiting", polls)
        self.assertNotIn("ok", polls)
        self.assertEqual(
            [p for p, _ in self.calls].count("ilink/bot/getupdates"), 0)

    def test_flush_failure_writes_commit_error_and_recovers(self):
        # A pre-staged payload that cannot commit (corrupt seen) must
        # surface as commit_error and skip polling; fixing seen lets
        # the next round flush it and report ok.
        staging = os.path.join(self.state, "ilink-commit-pending.json")
        with open(staging, "w") as f:
            json.dump({"cursor": "BUF-9", "ids": [4242]}, f)
        self.corrupt_seen()
        ilink.api = make_fake_server([], self.calls)
        seen = self.spy_status_writes()
        self.run_daemon_once()
        polls = [p for p, _ in seen]
        self.assertIn("commit_error", polls)
        self.assertNotIn("ok", polls)
        self.assertTrue(os.path.exists(staging))
        self.assertNotIn("ilink/bot/getupdates",
                         [p for p, _ in self.calls])
        self.assertIn("COMMIT_RETRY_FAILED", self.daemon_log())
        # Fix seen: the next round flushes the payload and polls again.
        with open(ilink.SEEN_FILE, "w") as f:
            json.dump([], f)
        seen.clear()
        self.run_daemon_once()
        self.assertIn("ok", [p for p, _ in seen])
        self.assertFalse(os.path.exists(staging))
        with open(os.path.join(self.bridge, "session.json")) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-9")

    def test_corrupt_pending_quarantined_not_treated_as_empty(self):
        # Fix4 M-22: a quarantined pending batch is a LOST batch (its
        # cursor was already committed when it landed, so it will
        # never be re-fetched). The old test asserted "the cursor
        # still advances to BUF-1" as if that were the correct
        # outcome — it is not the point: the fix is that the
        # quarantine must be VISIBLE. The daemon must write a
        # pending_corrupt status (the hook wakes on it, hourly) and
        # log PENDING_CORRUPT; the quarantined file must be preserved
        # for manual recovery. Cursor movement of the new empty round
        # is incidental and is no longer asserted here.
        with open(os.path.join(self.state, "ilink-pending.json"), "w") as f:
            f.write("{not json")
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [], "get_updates_buf": "BUF-1"}],
            self.calls)
        seen = self.spy_status_writes()
        self.run_daemon_once()
        leftovers = [n for n in os.listdir(self.state)
                     if n.startswith("ilink-pending.json.corrupt-")]
        self.assertEqual(len(leftovers), 1)
        with open(os.path.join(self.state, leftovers[0])) as f:
            self.assertEqual(f.read(), "{not json")
        self.assertIsNone(self.pending())
        self.assertIn("PENDING_CORRUPT", self.daemon_log())
        self.assertIn("pending_corrupt", [p for p, _ in seen])
        errors = dict(seen)
        self.assertIn("quarantined", errors["pending_corrupt"])

    def test_signal_handler_sets_stop_flag(self):
        self.assertFalse(ilink._daemon_stop_requested)
        ilink._daemon_request_stop(signal.SIGTERM, None)
        self.assertTrue(ilink._daemon_stop_requested)


class HybridDaemonSubprocessTest(unittest.TestCase):
    """SIGTERM graceful stop, via the real CLI (no session -> the
    daemon sits in its NO_TOKEN sleep, so no network is involved)."""

    def test_sigterm_stops_gracefully(self):
        tmp = tempfile.mkdtemp(prefix="ilink-hybrid-sigterm-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        bridge = os.path.join(tmp, "bridge")
        state = os.path.join(tmp, "state")
        os.makedirs(bridge)
        os.makedirs(state)
        env = dict(os.environ)
        env["ILINK_DATA_DIR"] = bridge
        env["ILINK_HOOK_STATE_DIR"] = state
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "ilink.py"),
             "daemon", "--state-dir", state],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True)
        try:
            # Wait for the daemon to prove it is up (heartbeat file).
            deadline = time.time() + 15
            hb = os.path.join(state, "ilink-daemon-heartbeat")
            while not os.path.exists(hb) and time.time() < deadline:
                time.sleep(0.2)
            self.assertTrue(os.path.exists(hb), "daemon never started")
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("DAEMON_START", out)
        self.assertIn("DAEMON_STOP", out)
        with open(os.path.join(state, "ilink-daemon.log")) as f:
            log = f.read()
        self.assertIn("DAEMON_START", log)
        self.assertIn("DAEMON_STOP", log)
        with open(os.path.join(state, "ilink-daemon-status.json")) as f:
            self.assertEqual(json.load(f)["poll"], "stopped")


if __name__ == "__main__":
    unittest.main()
