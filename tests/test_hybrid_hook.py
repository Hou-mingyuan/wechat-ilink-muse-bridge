#!/usr/bin/env python3
"""Hook-side tests for the hybrid driver (daemon + hook share the role).

The daemon owns long-polling and landing batches; the hook keeps
wake/alert/self-check and only polls when the daemon is dead (driver
lock free). The daemon's liveness is its heartbeat file
(ilink-daemon-heartbeat, fresh < 60s) plus the shared driver lock:

  * lock held + heartbeat fresh  -> daemon alive: hook skips polling,
    touches its own heartbeat, syncs alerts from ilink-daemon-status.json
  * lock held + heartbeat stale  -> daemon wedged: hook never polls,
    alerts daemon_stale once per hour
  * lock free                    -> daemon dead: hook takes over polling

Sandbox pattern follows test_driver_lock.py: the real hook script
runs against a fake ilink.py (which logs every invocation) and a
runtime stub (log/silent/wake recorded to a trace file).

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_hybrid_hook.py
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SCRIPT_SRC = os.path.join(ROOT, "examples", "muse-hook", "ilink-watch.sh")

RUNTIME_STUB = """# Test stub for the Muse hook runtime library (the script sources it).
log() { echo "LOG $*" >> "$TRACE_CALLS"; }
silent() { echo "SILENT $*" >> "$TRACE_CALLS"; }
wake() { echo "WAKE $1 $2" >> "$TRACE_CALLS"; }
"""

FAKE_ILINK = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_CALLS"], "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if len(sys.argv) > 1 and sys.argv[1] == "poll":
    print(os.environ.get("FAKE_OUT", ""))
elif len(sys.argv) > 1 and sys.argv[1] in ("typing", "commit"):
    print("OK")
"""

EMPTY = json.dumps({"msgs": [], "commit": {"cursor": "B9", "ids": []}})
ONE_MSG = json.dumps({"msgs": [{
    "from_user_id": "owner1", "context_token": "ctx-1",
    "kind": "text", "message_id": 4242, "text": "hello"}],
    "commit": {"cursor": "B10", "ids": [4242]}})


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"),
                     "needs bash + jq")
class HybridHookTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-hybrid-hook-")
        self.bridge = os.path.join(self.dir, "bridge")
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.bridge)
        os.makedirs(self.state)
        self.calls = os.path.join(self.dir, "calls.log")
        open(self.calls, "w").close()
        self.fake_calls = os.path.join(self.dir, "fake_calls.log")
        open(self.fake_calls, "w").close()
        with open(os.path.join(self.bridge, "ilink.py"), "w") as f:
            f.write(FAKE_ILINK)
        with open(os.path.join(self.bridge, "owner.json"), "w") as f:
            json.dump({"owner_id": "owner1"}, f)
        # Fresh vc_last so the hourly version-check background job stays off.
        with open(os.path.join(self.bridge, "alert-state.json"), "w") as f:
            json.dump({"vc_last": int(time.time())}, f)
        self.runtime = os.path.join(self.dir, "runtime.sh")
        with open(self.runtime, "w") as f:
            f.write(RUNTIME_STUB)
        with open(SCRIPT_SRC) as f:
            script = f.read().replace('-cmin +"$STALE_PROC_MIN"', "-mmin +10")
        self.script = os.path.join(self.dir, "watch.sh")
        with open(self.script, "w") as f:
            f.write(script)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def run_hook(self, fake_out=EMPTY):
        env = dict(os.environ)
        env.update({
            "ILINK_DATA_DIR": self.bridge,
            "ILINK_HOOK_STATE_DIR": self.state,
            "ILINK_HOOK_STATE": self.state,
            "HATCH_HOOK_RUNTIME": self.runtime,
            "HATCH_HOOK_DRY_RUN": "0",
            "TRACE_CALLS": self.calls,
            "FAKE_CALLS": self.fake_calls,
            "FAKE_OUT": fake_out,
        })
        r = subprocess.run(["bash", self.script], env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        with open(self.calls) as f:
            calls = f.read()
        with open(self.fake_calls) as f:
            invoked = f.read()
        return calls, invoked

    def clear_calls(self):
        open(self.calls, "w").close()
        open(self.fake_calls, "w").close()

    def set_daemon_heartbeat(self, age_secs):
        hb = os.path.join(self.state, "ilink-daemon-heartbeat")
        open(hb, "w").close()
        now = time.time()
        os.utime(hb, (now - age_secs, now - age_secs))

    def set_daemon_status(self, poll):
        with open(os.path.join(self.state, "ilink-daemon-status.json"), "w") as f:
            json.dump({"ts": int(time.time()), "poll": poll,
                       "msgs": 0, "error": ""}, f)

    def hold_driver_lock(self):
        """Return an open file holding the driver lock (caller closes)."""
        lock_f = open(os.path.join(self.state, "ilink-driver.lock"), "w")
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock_f

    def test_hook_fetches_media_after_landing_batch(self):
        # Daemon dead: hook polls, lands, commits, fetches, then wakes.
        calls, invoked = self.run_hook(fake_out=ONE_MSG)
        self.assertIn("poll", invoked)
        self.assertIn("commit", invoked)
        self.assertIn("fetch-media", invoked)
        self.assertLess(invoked.index("commit"),
                        invoked.index("fetch-media"))
        self.assertIn("WAKE new_wechat_messages", calls)

    def test_hook_fetches_media_for_leftover_batch(self):
        # A batch is already pending (landed by an earlier round):
        # the hook fetches its media before waking, without polling.
        with open(os.path.join(self.state, "ilink-pending.json"), "w") as f:
            json.dump({"msgs": [{"from_user_id": "owner1", "kind": "text",
                                 "message_id": 4242, "text": "hi"}]}, f)
        calls, invoked = self.run_hook()
        self.assertNotIn("poll", invoked)
        self.assertIn("fetch-media", invoked)
        self.assertIn("WAKE pending_wechat_messages", calls)

    def test_daemon_alive_hook_skips_poll(self):
        self.set_daemon_heartbeat(0)
        self.set_daemon_status("ok")
        lock_f = self.hold_driver_lock()
        try:
            calls, invoked = self.run_hook()
        finally:
            lock_f.close()
        self.assertNotIn("poll", invoked)
        self.assertIn("SILENT daemon ok", calls)
        self.assertNotIn("WAKE", calls)
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "ilink-heartbeat")))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-pending.json")))

    def test_daemon_alive_hook_still_wakes_pending(self):
        self.set_daemon_heartbeat(0)
        self.set_daemon_status("ok")
        with open(os.path.join(self.state, "ilink-pending.json"), "w") as f:
            json.dump({"msgs": [{"from_user_id": "owner1", "text": "hi",
                                 "message_id": 1}]}, f)
        lock_f = self.hold_driver_lock()
        try:
            calls, invoked = self.run_hook()
        finally:
            lock_f.close()
        self.assertNotIn("poll", invoked)
        self.assertIn("WAKE pending_wechat_messages", calls)

    def test_daemon_dead_hook_takes_over_poll(self):
        self.set_daemon_heartbeat(3600)  # stale, but the lock is free
        calls, invoked = self.run_hook(fake_out=ONE_MSG)
        self.assertIn("poll", invoked)
        self.assertIn("WAKE new_wechat_messages", calls)
        with open(os.path.join(self.state, "ilink-pending.json")) as f:
            landed = json.load(f)
        self.assertEqual(landed["msgs"][0]["text"], "hello")

    def test_daemon_wedged_hook_alerts_but_never_polls(self):
        self.set_daemon_heartbeat(3600)
        lock_f = self.hold_driver_lock()
        try:
            calls, invoked = self.run_hook()
            self.assertNotIn("poll", invoked)
            self.assertIn("WAKE daemon_stale", calls)
            self.assertTrue(os.path.exists(
                os.path.join(self.state, "ilink-heartbeat")))
            # Second run within the hour: throttled, no repeat wake.
            self.clear_calls()
            calls, invoked = self.run_hook()
            self.assertNotIn("poll", invoked)
            self.assertNotIn("WAKE daemon_stale", calls)
            self.assertIn("SILENT daemon heartbeat stale", calls)
        finally:
            lock_f.close()

    def test_daemon_alive_expired_status_wakes_token_expired(self):
        self.set_daemon_heartbeat(0)
        # "token_expired" is the value the daemon actually writes (see
        # ilink.py _daemon_write_status); the hook used to match only
        # the legacy "expired" and silently dropped this one.
        self.set_daemon_status("token_expired")
        lock_f = self.hold_driver_lock()
        try:
            calls, invoked = self.run_hook()
        finally:
            lock_f.close()
        self.assertNotIn("poll", invoked)
        self.assertIn("WAKE token_expired", calls)

    def test_daemon_alive_ok_after_expired_wakes_recovered(self):
        self.set_daemon_heartbeat(0)
        self.set_daemon_status("expired")
        lock_f = self.hold_driver_lock()
        try:
            calls, _ = self.run_hook()
            self.assertIn("WAKE token_expired", calls)
            self.clear_calls()
            self.set_daemon_status("ok")
            calls, _ = self.run_hook()
            self.assertIn("WAKE recovered", calls)
            self.assertIn("token", calls)
        finally:
            lock_f.close()

    def test_daemon_alive_ok_after_commit_error_wakes_recovered(self):
        # commit_error is a first-class alert: the first round wakes
        # commit_failing, and the round after the daemon recovers
        # reports recovered with kind=commit_error (review 2026-12-10,
        # round 2).
        self.set_daemon_heartbeat(0)
        self.set_daemon_status("commit_error")
        lock_f = self.hold_driver_lock()
        try:
            calls, _ = self.run_hook()
            self.assertIn("WAKE commit_failing", calls)
            self.clear_calls()
            self.set_daemon_status("ok")
            calls, _ = self.run_hook()
            self.assertIn("WAKE recovered", calls)
            self.assertIn("commit_error", calls)
        finally:
            lock_f.close()

    def test_daemon_alive_ok_after_owner_config_error_wakes_recovered(self):
        # owner_config_error is a first-class alert like commit_error:
        # the first round wakes owner_config_failing, and the round
        # after the file is fixed reports recovered with
        # kind=owner_config_error (review 2026-12-10, round 3).
        self.set_daemon_heartbeat(0)
        self.set_daemon_status("owner_config_error")
        lock_f = self.hold_driver_lock()
        try:
            calls, _ = self.run_hook()
            self.assertIn("WAKE owner_config_failing", calls)
            self.clear_calls()
            self.set_daemon_status("ok")
            calls, _ = self.run_hook()
            self.assertIn("WAKE recovered", calls)
            self.assertIn("owner_config_error", calls)
        finally:
            lock_f.close()

    def reset_alert_state(self):
        with open(os.path.join(self.bridge, "alert-state.json"), "w") as f:
            json.dump({"vc_last": int(time.time())}, f)

    def test_daemon_status_map(self):
        # Every poll value the daemon can write (see ilink.py
        # _daemon_write_status) mapped through the hook's alert sync.
        # The alert state is reset per value: an expired-then-ok
        # sequence would wake "recovered" instead of staying silent.
        expects = {
            "expired": "WAKE token_expired",
            "token_expired": "WAKE token_expired",
            "no_token": "WAKE token_expired",
            "ok": "SILENT daemon ok",
            "waiting": "SILENT daemon status waiting",
            "starting": "SILENT daemon status starting",
            "stopped": "SILENT daemon status stopped",
            "token_stale": "SILENT daemon status token_stale",
            "poll_error": "SILENT poll error",
            "commit_error": "WAKE commit_failing",
            "owner_config_error": "WAKE owner_config_failing",
        }
        for poll, want in expects.items():
            with self.subTest(poll=poll):
                self.reset_alert_state()
                self.clear_calls()
                self.set_daemon_heartbeat(0)
                self.set_daemon_status(poll)
                lock_f = self.hold_driver_lock()
                try:
                    calls, invoked = self.run_hook()
                finally:
                    lock_f.close()
                self.assertNotIn("poll", invoked)
                self.assertIn(want, calls)
                if want.startswith("WAKE"):
                    self.assertIn("WAKE", calls)
                else:
                    self.assertNotIn("WAKE", calls)

    def test_daemon_alive_recovered_after_wedged(self):
        self.set_daemon_heartbeat(0)
        self.set_daemon_status("ok")
        with open(os.path.join(self.bridge, "alert-state.json"), "w") as f:
            json.dump({"vc_last": int(time.time()),
                       "daemon_stale_last": int(time.time()) - 100}, f)
        lock_f = self.hold_driver_lock()
        try:
            calls, _ = self.run_hook()
        finally:
            lock_f.close()
        self.assertIn("WAKE daemon_recovered", calls)


if __name__ == "__main__":
    unittest.main()
