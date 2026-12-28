#!/usr/bin/env python3
"""Fix4 driver-chain regression tests (review 2026-12-15).

Covers only the driver-chain module's items: H-01, H-02, H-04, H-05,
H-08, H-09, M-16, M-17, M-18, M-19, M-20, M-21, M-22, L-03, L-09,
L-10, L-11, L-12, L-13, L-15, L-25, M-28. All fixtures use fake
data (fake tokens, fake owner ids, fake message ids) — no real
credentials anywhere.

Run from the repo root:

    PYTHONPATH=/home/hatch/.local/lib/python3.12/site-packages \
        python3 -m unittest discover -s tests -v
    # or: python3 tests/test_fix4_driver_chain.py
"""
import contextlib
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-fix4-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-fix4-state-")
import ilink  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
WATCH_SRC = os.path.join(ROOT, "examples", "muse-hook", "ilink-watch.sh")
KEEPER_SRC = os.path.join(ROOT, "examples", "muse-hook", "ilink-keeper.sh")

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


class Fix4DaemonTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fix4-")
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
        # Pin the hook state dir env: cmd_health/cmd_watchdog read it
        # from the environment, not from a parameter.
        self.saved_state_env = os.environ.get("ILINK_HOOK_STATE_DIR")
        os.environ["ILINK_HOOK_STATE_DIR"] = self.state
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
        if self.saved_state_env is None:
            os.environ.pop("ILINK_HOOK_STATE_DIR", None)
        else:
            os.environ["ILINK_HOOK_STATE_DIR"] = self.saved_state_env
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

    def status_writes(self):
        seen = []
        orig = ilink._daemon_write_status

        def spy(state_dir, poll, msgs=0, error=""):
            seen.append((poll, error))
            return orig(state_dir, poll, msgs, error)

        ilink._daemon_write_status = spy
        self.addCleanup(setattr, ilink, "_daemon_write_status", orig)
        return seen

    # H-01: corrupt seen fails the poll round closed, nothing enqueued.
    def test_poll_corrupt_seen_fails_closed(self):
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [OWNER_MSG], "get_updates_buf": "BUF-1"}],
            self.calls)
        status, payload = ilink._poll_round()
        self.assertEqual(status, "seen_corrupt")
        self.assertIn("seen", (payload or {}).get("error", ""))
        # The same batch offered again must still fail closed, never
        # be treated as new messages.
        status, _ = ilink._poll_round()
        self.assertEqual(status, "seen_corrupt")
        # cmd_poll surfaces it as a clean one-line marker, exit 1.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_poll()
        self.assertEqual(code, 1)
        self.assertIn("SEEN_CORRUPT", buf.getvalue())
        # The daemon round reports it distinctly and commits nothing.
        seen = self.status_writes()
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [OWNER_MSG], "get_updates_buf": "BUF-1"}],
            self.calls)
        self.run_daemon_once()
        self.assertIn("seen_corrupt", [p for p, _ in seen])
        self.assertNotIn("ok", [p for p, _ in seen])
        self.assertIsNone(self.pending())
        with open(os.path.join(self.bridge, "session.json")) as f:
            self.assertEqual(json.load(f)["cursor"], "BUF-0")

    # H-02: corrupt session + new cursor must NOT report COMMIT_OK.
    def test_commit_corrupt_session_returns_error(self):
        with open(ilink.SEEN_FILE, "w") as f:
            json.dump([], f)
        with open(ilink.SESSION_FILE, "w") as f:
            f.write("{broken session")
        ok, message = ilink._commit_payload({"cursor": "BUF-9", "ids": ["4242"]})
        self.assertFalse(ok)
        self.assertEqual(message, "COMMIT_ERROR:cursor_not_persisted")
        # No cursor: nothing to persist, still OK (ids were recorded).
        ok, message = ilink._commit_payload({"cursor": "", "ids": []})
        self.assertTrue(ok)
        self.assertEqual(message, "COMMIT_OK")

    # H-05: save_session OSError is a failed commit, not a crash.
    def test_commit_save_session_oserror_returns_error(self):
        with open(ilink.SEEN_FILE, "w") as f:
            json.dump([], f)
        with mock.patch.object(ilink, "save_session",
                               side_effect=OSError("disk full")):
            ok, message = ilink._commit_payload(
                {"cursor": "BUF-9", "ids": ["4242"]})
        self.assertFalse(ok)
        self.assertEqual(message, "COMMIT_ERROR:cursor_not_persisted")

    # H-04: contacts merge failure must not kill the round.
    def test_poll_contacts_merge_failure_keeps_round(self):
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [OWNER_MSG], "get_updates_buf": "BUF-1"}],
            self.calls)
        with mock.patch.object(ilink, "_contacts_merge",
                               side_effect=RuntimeError("disk full")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                status, payload = ilink._poll_round()
        self.assertEqual(status, "ok")
        self.assertEqual(len(payload["msgs"]), 1)
        self.assertEqual(payload["msgs"][0]["text"], "hello")
        self.assertIn("CONTACTS_MERGE_FAILED", err.getvalue())

    # H-04 (round level): an unexpected _poll_round exception must not
    # kill the daemon — poll_error status, backoff, loop continues.
    def test_daemon_survives_unexpected_poll_exception(self):
        seen = self.status_writes()
        with mock.patch.object(ilink, "_poll_round",
                               side_effect=RuntimeError("boom")):
            self.run_daemon_once()
        self.assertIn("poll_error", [p for p, _ in seen])
        self.assertIn("POLL_ERROR", self.daemon_log())

    # H-08: landing over a non-empty pending is skipped, never overwrites.
    def test_land_batch_skipped_when_pending_nonempty(self):
        old = {"msgs": [{"message_id": 1, "text": "recycled"}]}
        with open(os.path.join(self.state, "ilink-pending.json"), "w") as f:
            json.dump(old, f)
        landed = ilink._daemon_land_batch(
            self.state, {"msgs": [{"message_id": 2, "text": "fresh"}],
                         "commit": {"cursor": "BUF-1", "ids": ["2"]}})
        self.assertFalse(landed)
        self.assertEqual(self.pending(), old)
        self.assertIn("LAND_SKIPPED", self.daemon_log())

    # H-08 (concurrency): two simultaneous landings leave one complete
    # batch on disk, never a torn mix.
    def test_concurrent_landings_leave_one_complete_batch(self):
        results = []

        def land(n):
            results.append(ilink._daemon_land_batch(
                self.state,
                {"msgs": [{"message_id": n, "text": f"batch-{n}"}],
                 "commit": {"cursor": "BUF-1", "ids": [str(n)]}}))

        threads = [threading.Thread(target=land, args=(n,)) for n in (11, 22)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        landed = self.pending()
        self.assertIsNotNone(landed)
        self.assertEqual(len(landed["msgs"]), 1)
        self.assertIn(landed["msgs"][0]["text"], ("batch-11", "batch-22"))

    # H-09 / M-17: heartbeat/status write failures are logged + counted.
    def test_heartbeat_write_failure_logged_and_counted(self):
        os.mkdir(os.path.join(self.state, "ilink-daemon-heartbeat"))
        before = ilink._DAEMON_HEARTBEAT_FAILURES
        ilink._daemon_touch_heartbeat(self.state)
        self.assertEqual(ilink._DAEMON_HEARTBEAT_FAILURES, before + 1)
        self.assertIn("HEARTBEAT_WRITE_FAILED", self.daemon_log())
        ilink._DAEMON_HEARTBEAT_FAILURES = before  # restore counter

    def test_status_write_failure_logged_and_counted(self):
        os.mkdir(os.path.join(self.state, "ilink-daemon-status.json"))
        before = ilink._DAEMON_STATUS_FAILURES
        ilink._daemon_write_status(self.state, "ok")
        self.assertEqual(ilink._DAEMON_STATUS_FAILURES, before + 1)
        self.assertIn("STATUS_WRITE_FAILED", self.daemon_log())
        ilink._DAEMON_STATUS_FAILURES = before  # restore counter

    # M-16: the lock file is opened without truncating (content kept),
    # and the locked fd matches the path (no deleted-inode lock).
    def test_driver_lock_open_does_not_truncate(self):
        path = os.path.join(self.state, "ilink-driver.lock")
        with open(path, "w") as f:
            f.write("sentinel")
        lock = ilink._daemon_acquire_driver_lock(self.state, timeout=0)
        try:
            self.assertIsNotNone(lock)
            with open(path) as f:
                self.assertEqual(f.read(), "sentinel")
            self.assertEqual(os.fstat(lock.fileno()).st_ino,
                             os.stat(path).st_ino)
        finally:
            if lock is not None:
                lock.close()

    # M-16: a held lock is retried with backoff before giving up.
    def test_daemon_lock_held_retries_then_refuses(self):
        holder = open(os.path.join(self.state, "ilink-driver.lock"), "w")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        saved_delays = ilink.DAEMON_LOCK_RETRY_DELAYS
        ilink.DAEMON_LOCK_RETRY_DELAYS = (0, 0)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink.cmd_daemon(state_dir=self.state, once=True,
                                        lock_timeout=1)
            self.assertEqual(code, 2)
            self.assertIn("DAEMON_LOCK_HELD", buf.getvalue())
            self.assertIn("retrying", buf.getvalue())
        finally:
            ilink.DAEMON_LOCK_RETRY_DELAYS = saved_delays
            holder.close()

    # M-17: health gains daemon heartbeat/status lines, verdict unchanged.
    def test_health_reports_daemon_heartbeat_and_status(self):
        with open(os.path.join(self.state, "ilink-daemon-heartbeat"), "w") as f:
            f.write("")
        with open(os.path.join(self.state, "ilink-daemon-status.json"), "w") as f:
            json.dump({"ts": int(time.time()), "poll": "ok",
                       "msgs": 0, "error": ""}, f)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_health(offline=True)
        out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("daemon heartbeat:", out)
        self.assertIn("daemon status: ok", out)
        self.assertIn("verdict: OK", out)

    # M-18: a retry_wait entry in a CLAIMED (processing) batch is
    # retried by the daemon even when no new message arrives.
    def test_daemon_fetch_media_retries_processing_retry_wait(self):
        entry = {"message_id": "4242", "from_user_id": "u1",
                 "media_status": "retry_wait", "media_attempts": 1,
                 "media_next_retry_at": int(time.time()) - 10,
                 "media_item": {"fake": True}, "media_type": 2}
        with open(os.path.join(self.state, "ilink-processing.json"), "w") as f:
            json.dump({"msgs": [entry]}, f)
        with mock.patch.object(ilink, "download_media_item",
                               return_value="/tmp/media/x.jpg") as dl:
            ilink._daemon_fetch_media(self.state)
        self.assertEqual(dl.call_count, 1)
        with open(os.path.join(self.state, "ilink-processing.json")) as f:
            got = json.load(f)["msgs"][0]
        self.assertEqual(got["media_status"], "ready")
        self.assertEqual(got["media_path"], "/tmp/media/x.jpg")

    # M-18 + L-09: stop flag stops fetch-media between items.
    def test_fetch_media_stop_flag_checked_per_item(self):
        entries = [{"message_id": str(n), "from_user_id": "u1",
                    "media_status": "pending",
                    "media_item": {"fake": True}, "media_type": 2}
                   for n in (1, 2)]
        path = os.path.join(self.state, "ilink-pending.json")
        with open(path, "w") as f:
            json.dump({"msgs": entries}, f)
        calls = []

        def fake_dl(item, t, on_progress=None):
            calls.append(item)
            return "/tmp/media/x.jpg"

        orig = ilink.download_media_item
        ilink.download_media_item = fake_dl
        try:
            # Stop after the first item: only one download happens.
            ilink._fetch_media_file(
                path, should_stop=lambda: len(calls) >= 1)
        finally:
            ilink.download_media_item = orig
        self.assertEqual(len(calls), 1)
        with open(path) as f:
            got = json.load(f)["msgs"]
        self.assertEqual(got[0]["media_status"], "ready")
        self.assertEqual(got[1]["media_status"], "pending")

    # L-03 / M-28: daemon log is created 0600 and trims atomically.
    def test_daemon_log_is_0600_and_trims_to_cap(self):
        for _ in range(ilink.DAEMON_LOG_MAX_LINES + 10):
            ilink._daemon_log(self.state, "x")
        path = os.path.join(self.state, "ilink-daemon.log")
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        with open(path) as f:
            self.assertEqual(len(f.readlines()), ilink.DAEMON_LOG_MAX_LINES)

    # L-10: landing touches the heartbeat BEFORE the typing call.
    def test_land_batch_touches_heartbeat_before_typing(self):
        order = []
        orig_hb = ilink._daemon_touch_heartbeat
        orig_typing = ilink._do_typing
        ilink._daemon_touch_heartbeat = (
            lambda d: order.append("heartbeat") or orig_hb(d))
        ilink._do_typing = (
            lambda to, w: order.append("typing") or orig_typing(to, w))
        self.addCleanup(setattr, ilink, "_daemon_touch_heartbeat", orig_hb)
        self.addCleanup(setattr, ilink, "_do_typing", orig_typing)
        ilink.api = make_fake_server([], self.calls)
        ilink._daemon_land_batch(
            self.state, {"msgs": [dict(OWNER_MSG)],
                         "commit": {"cursor": "BUF-1", "ids": ["4242"]}})
        self.assertIn("heartbeat", order)
        self.assertIn("typing", order)
        self.assertLess(order.index("heartbeat"), order.index("typing"))

    # L-11: SEEN_CAP raised; empty cursor + surviving seen warns only.
    def test_seen_cap_raised_and_cursor_reset_warns(self):
        self.assertEqual(ilink.SEEN_CAP, 2000)
        with open(os.path.join(self.bridge, "session.json"), "w") as f:
            json.dump({"bot_token": "tok"}, f)  # no cursor at all
        with open(ilink.SEEN_FILE, "w") as f:
            json.dump(["old-1", "old-2"], f)
        ilink.api = make_fake_server(
            [{"code": 0, "msgs": [], "get_updates_buf": ""}], self.calls)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, payload = ilink._poll_round()
        self.assertEqual(status, "ok")
        self.assertIn("CURSOR_RESET_WARNING", err.getvalue())

    # L-25: staging removal failure keeps the commit visibly failed.
    def test_daemon_commit_staging_remove_failure_returns_false(self):
        with open(ilink.SEEN_FILE, "w") as f:
            json.dump([], f)
        with mock.patch.object(os, "remove",
                               side_effect=OSError("cannot remove")):
            ok = ilink._daemon_commit(
                self.state, {"cursor": "BUF-9", "ids": ["4242"]})
        self.assertFalse(ok)
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "ilink-commit-pending.json")))
        self.assertIn("COMMIT_FAILED", self.daemon_log())

    # M-22: quarantine writes a pending_corrupt status (daemon side).
    def test_queue_count_quarantine_writes_pending_corrupt_status(self):
        with open(os.path.join(self.state, "ilink-pending.json"), "w") as f:
            f.write("{not json")
        seen = self.status_writes()
        self.assertEqual(ilink._daemon_queue_count(self.state), 0)
        self.assertIn("pending_corrupt", [p for p, _ in seen])


class Fix4WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fix4-wd-")
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.state)
        os.environ["ILINK_HOOK_STATE_DIR"] = self.state
        self.saved_bridge = ilink.BRIDGE
        ilink.BRIDGE = os.path.join(self.dir, "bridge")
        os.makedirs(ilink.BRIDGE, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def tearDown(self):
        ilink.BRIDGE = self.saved_bridge

    def _run(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ilink.cmd_watchdog(max_age_mins=30)
        return rc, buf.getvalue()

    def _touch(self, name, age_secs=0):
        path = os.path.join(self.state, name)
        with open(path, "w") as f:
            f.write("x")
        if age_secs:
            old = int(time.time()) - age_secs
            os.utime(path, (old, old))
        return path

    # L-13: a fresh off flag still silences; an expired one does not.
    def test_off_flag_expires_after_24h(self):
        self._touch("ilink-heartbeat")
        self._touch("ilink-watchdog-off", age_secs=90000)
        rc, out = self._run()
        self.assertIn("WATCHDOG_OFF_EXPIRED", out)
        self.assertEqual(rc, 0)
        self.assertIn("WATCHDOG_OK", out)

    def test_off_flag_fresh_still_disables(self):
        self._touch("ilink-heartbeat", age_secs=3600)
        self._touch("ilink-watchdog-off")
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("WATCHDOG_DISABLED", out)

    # L-13: daemon heartbeat branch — dead daemon, live hook.
    def test_daemon_stale_reported_when_hook_alive(self):
        self._touch("ilink-heartbeat")
        self._touch("ilink-daemon-heartbeat", age_secs=3600)
        with open(os.path.join(self.state, "ilink-daemon-status.json"), "w") as f:
            json.dump({"ts": int(time.time()) - 3600, "poll": "ok",
                       "msgs": 0, "error": ""}, f)
        rc, out = self._run()
        self.assertEqual(rc, 1)
        self.assertIn("WATCHDOG_DAEMON_STALE", out)

    def test_daemon_stopped_cleanly_is_not_stale(self):
        self._touch("ilink-heartbeat")
        self._touch("ilink-daemon-heartbeat", age_secs=3600)
        with open(os.path.join(self.state, "ilink-daemon-status.json"), "w") as f:
            json.dump({"ts": int(time.time()) - 3600, "poll": "stopped",
                       "msgs": 0, "error": ""}, f)
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("WATCHDOG_OK", out)

    def test_no_daemon_files_is_ok(self):
        self._touch("ilink-heartbeat")
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertIn("WATCHDOG_OK", out)


if __name__ == "__main__":
    unittest.main()


RUNTIME_STUB = """# Test stub for the Muse hook runtime library (the script sources it).
log() { echo "LOG $*" >> "$TRACE_CALLS"; }
silent() { echo "SILENT $*" >> "$TRACE_CALLS"; }
wake() { echo "WAKE $1 $2" >> "$TRACE_CALLS"; }
"""

FAKE_ILINK = """#!/usr/bin/env python3
import json, os, sys
trace = os.environ["TRACE_CALLS"]
if len(sys.argv) > 1 and sys.argv[1] == "poll":
    print(os.environ.get("FAKE_OUT", ""))
elif len(sys.argv) > 1 and sys.argv[1] == "commit":
    data = sys.stdin.read()
    with open(trace, "a") as f:
        f.write("COMMIT " + data.strip() + "\\n")
    sys.exit(0)
elif len(sys.argv) > 1 and sys.argv[1] == "typing":
    sys.exit(0)
elif len(sys.argv) > 1 and sys.argv[1] == "fetch-media":
    sys.exit(0)
"""

EMPTY = json.dumps({"msgs": [], "commit": {"cursor": "B9", "ids": []}})


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"),
                     "needs bash + jq")
class Fix4HookShellTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fix4-hook-")
        self.bridge = os.path.join(self.dir, "bridge")
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.bridge)
        os.makedirs(self.state)
        self.calls = os.path.join(self.dir, "calls.log")
        open(self.calls, "w").close()
        with open(os.path.join(self.bridge, "ilink.py"), "w") as f:
            f.write(FAKE_ILINK)
        with open(os.path.join(self.bridge, "owner.json"), "w") as f:
            json.dump({"owner_id": "owner1"}, f)
        self.runtime = os.path.join(self.dir, "runtime.sh")
        with open(self.runtime, "w") as f:
            f.write(RUNTIME_STUB)
        with open(WATCH_SRC) as f:
            script = f.read().replace('-cmin +"$STALE_PROC_MIN"', "-mmin +10")
        self.script = os.path.join(self.dir, "watch.sh")
        with open(self.script, "w") as f:
            f.write(script)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def run_hook(self, fake_out=None, extra_env=None):
        env = dict(os.environ)
        env.update({
            "ILINK_DATA_DIR": self.bridge,
            "ILINK_HOOK_STATE_DIR": self.state,
            "ILINK_HOOK_STATE": self.state,
            "HATCH_HOOK_RUNTIME": self.runtime,
            "HATCH_HOOK_DRY_RUN": "0",
            "TRACE_CALLS": self.calls,
        })
        if fake_out is not None:
            env["FAKE_OUT"] = fake_out
        if extra_env:
            env.update(extra_env)
        r = subprocess.run(["bash", self.script], env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        with open(self.calls) as f:
            return f.read()

    def _hold_driver_lock(self, lock_age_secs=0):
        """Hold ilink-driver.lock in a helper process; optionally
        backdate the lock file's mtime (hold start). Returns the Popen.
        The holder opens in append mode, like the fixed daemon."""
        holder = os.path.join(self.dir, "holder.py")
        with open(holder, "w") as f:
            f.write(
                "import fcntl, os, sys, time\n"
                "p = sys.argv[1]\n"
                "f = open(p, 'a')\n"
                "fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "age = int(sys.argv[2])\n"
                "old = time.time() - age\n"
                "os.utime(p, (old, old))\n"
                "time.sleep(30)\n")
        proc = subprocess.Popen(
            [sys.executable, holder,
             os.path.join(self.state, "ilink-driver.lock"),
             str(lock_age_secs)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda p=proc: (p.kill(), p.wait()))
        deadline = time.time() + 10
        lock_path = os.path.join(self.state, "ilink-driver.lock")
        while time.time() < deadline:
            # The holder has the lock once the file exists and a
            # non-blocking flock from here fails.
            if os.path.exists(lock_path):
                try:
                    with open(lock_path, "a") as probe:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(probe, fcntl.LOCK_UN)
                except BlockingIOError:
                    return proc
            time.sleep(0.1)
        self.fail("driver-lock holder never acquired the lock")

    def _touch_age(self, path, age_secs):
        old = int(time.time()) - age_secs
        os.utime(path, (old, old))

    # H-08 (hook side): with the driver lock held by the daemon, a
    # stale processing file must NOT be recycled.
    def test_stale_processing_not_recycled_while_driver_locked(self):
        self._hold_driver_lock()
        open(os.path.join(self.state, "ilink-daemon-heartbeat"), "w").close()
        proc = os.path.join(self.state, "ilink-processing.json")
        with open(proc, "w") as f:
            json.dump({"msgs": [{"message_id": 1}]}, f)
        subprocess.run(["touch", "-d", "15 minutes ago", proc], check=True)
        calls = self.run_hook(EMPTY)
        self.assertTrue(os.path.exists(proc))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-pending.json")))
        self.assertNotIn("recovered stale processing", calls)

    # H-08 control: with the lock free, the same stale claim recycles.
    def test_stale_processing_recycled_when_lock_free(self):
        proc = os.path.join(self.state, "ilink-processing.json")
        with open(proc, "w") as f:
            json.dump({"msgs": [{"message_id": 1}]}, f)
        subprocess.run(["touch", "-d", "15 minutes ago", proc], check=True)
        calls = self.run_hook(EMPTY)
        self.assertFalse(os.path.exists(proc))
        with open(os.path.join(self.state, "ilink-pending.json")) as f:
            self.assertEqual(json.load(f)["msgs"][0]["message_id"], 1)

    # M-21: a processing file touched recently is a live worker, not a
    # dead one — even when an external `find` reports it stale. The
    # fake find simulates the real -cmin +"$STALE_PROC_MIN" hit (ctime cannot be
    # backdated in a test); the guard must still refuse the recycle.
    def test_recently_touched_processing_not_recycled(self):
        bindir = os.path.join(self.dir, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "find"), "w") as f:
            f.write("#!/bin/sh\n# test double: always report the file stale\n"
                    "echo \"$1\"\n")
        os.chmod(os.path.join(bindir, "find"), 0o755)
        proc = os.path.join(self.state, "ilink-processing.json")
        with open(proc, "w") as f:
            json.dump({"msgs": [{"message_id": 1}]}, f)
        # Fresh mtime: touched just now (live worker renewing lease).
        env = {"PATH": bindir + ":/usr/bin:/bin"}
        calls = self.run_hook(EMPTY, extra_env=env)
        self.assertTrue(os.path.exists(proc))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-pending.json")))
        self.assertNotIn("recovered stale processing", calls)
        # Same stale report, but mtime 15 minutes old: recycle it.
        subprocess.run(["touch", "-d", "15 minutes ago", proc], check=True)
        open(self.calls, "w").close()
        calls = self.run_hook(EMPTY, extra_env=env)
        self.assertFalse(os.path.exists(proc))

    # H-09: lock held + no heartbeat + lock held >120s = wedged (alert);
    # lock held only briefly with no heartbeat yet = just started.
    def test_no_heartbeat_wedged_after_120s_of_lock(self):
        self._hold_driver_lock(lock_age_secs=200)
        calls = self.run_hook(EMPTY)
        self.assertIn("WAKE daemon_stale", calls)

    def test_no_heartbeat_fresh_lock_is_just_started(self):
        self._hold_driver_lock(lock_age_secs=10)
        calls = self.run_hook(EMPTY)
        self.assertNotIn("WAKE daemon_stale", calls)
        self.assertNotIn("WAKE", calls)

    # H-09 support: the hook must not truncate (re-mtime) the lock file.
    def test_hook_does_not_truncate_driver_lock(self):
        lock_path = os.path.join(self.state, "ilink-driver.lock")
        with open(lock_path, "w") as f:
            f.write("sentinel")
        self._touch_age(lock_path, 3600)
        before = os.stat(lock_path)
        self.run_hook(EMPTY)
        after = os.stat(lock_path)
        self.assertEqual(after.st_mtime, before.st_mtime)
        with open(lock_path) as f:
            self.assertEqual(f.read(), "sentinel")

    # M-17: a stale daemon status file must not trigger alerts.
    def test_stale_daemon_status_is_ignored(self):
        self._hold_driver_lock()
        open(os.path.join(self.state, "ilink-daemon-heartbeat"), "w").close()
        with open(os.path.join(self.state, "ilink-daemon-status.json"), "w") as f:
            json.dump({"ts": int(time.time()) - 3600, "poll": "token_expired",
                       "msgs": 0, "error": ""}, f)
        calls = self.run_hook(EMPTY)
        self.assertNotIn("WAKE token_expired", calls)

    def test_fresh_daemon_status_still_alerts(self):
        self._hold_driver_lock()
        open(os.path.join(self.state, "ilink-daemon-heartbeat"), "w").close()
        with open(os.path.join(self.state, "ilink-daemon-status.json"), "w") as f:
            json.dump({"ts": int(time.time()), "poll": "token_expired",
                       "msgs": 0, "error": ""}, f)
        calls = self.run_hook(EMPTY)
        self.assertIn("WAKE token_expired", calls)

    # M-22 (daemon side): a fresh pending_corrupt daemon status wakes.
    def test_daemon_pending_corrupt_status_wakes(self):
        self._hold_driver_lock()
        open(os.path.join(self.state, "ilink-daemon-heartbeat"), "w").close()
        with open(os.path.join(self.state, "ilink-daemon-status.json"), "w") as f:
            json.dump({"ts": int(time.time()), "poll": "pending_corrupt",
                       "msgs": 0, "error": "quarantined"}, f)
        calls = self.run_hook(EMPTY)
        self.assertIn("WAKE pending_corrupt", calls)

    # M-22 (hook side): a quarantined pending wakes on a later round,
    # not in the round that quarantined it (that round must finish
    # its poll+commit first).
    def test_hook_pending_corrupt_wakes_on_later_round(self):
        pend = os.path.join(self.state, "ilink-pending.json")
        with open(pend, "w") as f:
            f.write("{corrupt queue")
        calls = self.run_hook(EMPTY)
        self.assertNotIn("WAKE pending_corrupt", calls)
        self.assertIn('COMMIT', calls)  # round still finished its work
        # Age the alert state past the 60s same-round grace, then the
        # next round (corrupt file still on disk) must wake.
        alert = os.path.join(self.bridge, "alert-state.json")
        with open(alert) as f:
            state = json.load(f)
        state["pending_corrupt_since"] = int(time.time()) - 120
        state["pending_corrupt_last"] = 0
        with open(alert, "w") as f:
            json.dump(state, f)
        open(self.calls, "w").close()
        calls = self.run_hook(EMPTY)
        self.assertIn("WAKE pending_corrupt", calls)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"),
                     "needs bash + jq")
class Fix4KeeperShellTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fix4-keeper-")
        self.state = os.path.join(self.dir, "state")
        self.bridge = os.path.join(self.dir, "bridge")
        os.makedirs(self.state)
        os.makedirs(self.bridge)
        self.bindir = os.path.join(self.dir, "bin")
        os.makedirs(self.bindir)
        # Run a COPY of the keeper: its unit-src fallback is
        # <script-dir>/ilink-daemon.service, and the real script dir
        # holds the template — the copy's dir has no template, so a
        # missing ILINK_DAEMON_UNIT_SRC really means "no backup".
        self.keeper = os.path.join(self.dir, "ilink-keeper.sh")
        shutil.copy(KEEPER_SRC, self.keeper)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _systemctl_stub(self, behavior):
        """behavior: dict of subcommand -> exit code; default 1."""
        with open(os.path.join(self.bindir, "systemctl"), "w") as f:
            f.write("#!/bin/sh\n")
            for sub, code in behavior.items():
                f.write(f'if [ "$1" = "{sub}" ]; then exit {code}; fi\n')
            f.write("exit 1\n")
        os.chmod(os.path.join(self.bindir, "systemctl"), 0o755)

    def run_keeper(self, extra_env=None):
        env = dict(os.environ)
        env.update({
            "ILINK_HOOK_STATE_DIR": self.state,
            "ILINK_BRIDGE_DIR": self.bridge,
            "ILINK_DAEMON_UNIT_PATH": os.path.join(self.dir, "unit.service"),
            "ILINK_DAEMON_UNIT_SRC": os.path.join(self.dir, "src.service"),
            "PATH": self.bindir + ":/usr/bin:/bin",
        })
        if extra_env:
            env.update(extra_env)
        r = subprocess.run(["bash", self.keeper], env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def _old_pending(self, age_secs=120, count=1):
        pend = os.path.join(self.state, "ilink-pending.json")
        with open(pend, "w") as f:
            json.dump({"msgs": [{"message_id": n} for n in range(count)]}, f)
        old = int(time.time()) - age_secs
        os.utime(pend, (old, old))

    # M-19: the two legs keep separate state files — a no-source note
    # and a wake in the same run must not clobber each other, and a
    # second run repeats neither (both throttles hold).
    def test_note_and_wake_states_do_not_clobber(self):
        self._systemctl_stub({})
        self._old_pending()
        out = self.run_keeper()
        self.assertIn("KEEPER_NO_UNIT_SRC", out)
        self.assertIn("KEEPER_WAKE", out)
        with open(os.path.join(self.state, "ilink-keeper-note-state.json")) as f:
            self.assertIn("last_note", json.load(f))
        with open(os.path.join(self.state, "ilink-keeper-wake-state.json")) as f:
            wake = json.load(f)
        self.assertGreater(wake["last_wake"], 0)
        self.assertNotEqual(wake["batch"], "")
        out2 = self.run_keeper()
        self.assertNotIn("KEEPER_NO_UNIT_SRC", out2)
        self.assertNotIn("KEEPER_WAKE", out2)

    # M-19: restore/restart failures are throttled to one per hour.
    def test_restart_failure_throttled(self):
        unit = os.path.join(self.dir, "unit.service")
        with open(unit, "w") as f:
            f.write("# unit\n")
        self._systemctl_stub({"is-active": 1, "start": 1})
        out = self.run_keeper()
        self.assertIn("KEEPER_RESTART_FAILED", out)
        out2 = self.run_keeper()
        self.assertNotIn("KEEPER_RESTART_FAILED", out2)
        with open(os.path.join(self.state, "ilink-keeper-note-state.json")) as f:
            self.assertIn("last_fail", json.load(f))

    # M-19: a second keeper instance exits quietly (flock).
    def test_second_keeper_exits_quietly(self):
        self._systemctl_stub({})
        self._old_pending()
        lock_path = os.path.join(self.state, "ilink-keeper.lock")
        with open(lock_path, "w") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            out = self.run_keeper()
        self.assertEqual(out.strip(), "")

    # M-20: a fresh hook heartbeat suppresses KEEPER_WAKE.
    def test_fresh_hook_heartbeat_suppresses_wake(self):
        self._systemctl_stub({})
        self._old_pending()
        open(os.path.join(self.state, "ilink-heartbeat"), "w").close()
        out = self.run_keeper()
        self.assertNotIn("KEEPER_WAKE", out)

    def test_stale_hook_heartbeat_allows_wake(self):
        self._systemctl_stub({})
        self._old_pending()
        hb = os.path.join(self.state, "ilink-heartbeat")
        open(hb, "w").close()
        old = int(time.time()) - 300
        os.utime(hb, (old, old))
        out = self.run_keeper()
        self.assertIn("KEEPER_WAKE", out)
