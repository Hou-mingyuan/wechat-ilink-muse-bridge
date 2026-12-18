#!/usr/bin/env python3
"""Regression tests for the fix4 error-handling / observability batch
(review 2026-12-15, round 4): health + smoke must not misreport a
dead token as healthy (H-03, M-27), version-notify must fail closed
and report partial failure (M-23, M-24, M-26), qrcode must fail
cleanly (M-25), the version-notify / contacts / quote-cache locks
must wait boundedly (M-44), chatlog gets a cap + 0600 + fsync
rotation (L-03, L-14, L-22), negative CLI ints are usage errors
(L-27), unknown commands print one usage line (L-28), and the
port script + dispatch/watchdog repo copies behave (M-42, M-43).

All values below are fake (tokens, owner ids, contexts are test
fixtures, never real credentials).

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_fix4_observability.py
"""
import contextlib
import fcntl
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-fix4-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-fix4-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
import ilink  # noqa: E402
import port_from_repo  # noqa: E402


def _pin_paths():
    ilink.BRIDGE = DATA_DIR
    ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
    ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
    ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
    ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
    ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
    ilink.VERSION_NOTIFY_FILE = os.path.join(DATA_DIR, "version_notify.json")
    ilink.VERSION_NOTIFY_LOCK_FILE = os.path.join(DATA_DIR, "version_notify.lock")
    ilink.UPDATE_OFFER_FILE = os.path.join(DATA_DIR, "update_offer.json")
    ilink.QUOTE_CACHE_FILE = os.path.join(DATA_DIR, "quote_cache.json")
    ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(DATA_DIR, "quote_cache.lock")
    ilink.CONTACTS_LOCK_FILE = os.path.join(DATA_DIR, "contacts.lock")
    ilink.MEDIA_DIR = os.path.join(DATA_DIR, "media")
    os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
    os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR


_pin_paths()


def _clean(*dirs):
    for d in dirs:
        for name in os.listdir(d):
            path = os.path.join(d, name)
            if os.path.isfile(path):
                os.unlink(path)


def _write_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f)


class Fix4TestBase(unittest.TestCase):
    def setUp(self):
        _pin_paths()
        _clean(DATA_DIR, STATE_DIR)
        self._orig_timeout = ilink.LOCK_ACQUIRE_TIMEOUT

    def tearDown(self):
        ilink.LOCK_ACQUIRE_TIMEOUT = self._orig_timeout


def _run_health(offline=False):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ilink.cmd_health(offline=offline)
    return code, buf.getvalue()


def _run_smoke(no_send=False, to_user_id=None):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ilink.cmd_smoke_test(no_send=no_send, to_user_id=to_user_id)
    return code, buf.getvalue()


def _write_session(**kw):
    _write_json(os.path.join(DATA_DIR, "session.json"), kw)


class HealthFix4Test(Fix4TestBase):
    """H-03 (probe skipped must warn, not OK), M-08 (ledger lost
    next to a surviving audit must warn), M-22 (quarantined corrupt
    batch is BAD), L-16 (snapshot updated_at past 4096 bytes)."""

    def test_online_probe_skipped_without_ctx_warns(self):
        # H-03: token present, online run, but no cached owner
        # context_token — the probe cannot run, so health must NOT
        # say OK. The probe must not even be attempted.
        _write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        _write_json(os.path.join(DATA_DIR, "owner.json"),
                    {"owner_id": "o1", "owner_ids": ["o1"]})
        _write_json(os.path.join(DATA_DIR, "contacts.json"), {})
        with mock.patch.object(
                ilink, "api",
                side_effect=AssertionError("probe must not run without ctx")):
            code, out = _run_health(offline=False)
        self.assertEqual(code, 1)
        self.assertIn("probe: skipped (no cached owner context_token)", out)
        self.assertIn("live token probe skipped", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_online_probe_with_ctx_passes(self):
        _write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        _write_json(os.path.join(DATA_DIR, "owner.json"),
                    {"owner_id": "o1", "owner_ids": ["o1"]})
        _write_json(os.path.join(DATA_DIR, "contacts.json"),
                    {"o1": {"context_token": "ctx"}})
        with mock.patch.object(ilink, "api",
                               return_value={"typing_ticket": "T"}):
            code, out = _run_health(offline=False)
        self.assertEqual(code, 0)
        self.assertIn("probe: token valid (getconfig OK)", out)
        self.assertIn("verdict: OK", out)

    def test_offline_skip_stays_ok(self):
        # --offline is the operator's explicit request to skip the
        # probe: still OK, unlike the online no-ctx skip above.
        _write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        _write_json(os.path.join(DATA_DIR, "contacts.json"), {})
        code, out = _run_health(offline=True)
        self.assertEqual(code, 0)
        self.assertIn("probe: skipped (--offline)", out)
        self.assertIn("verdict: OK", out)

    def test_ledger_missing_but_audit_exists_warns(self):
        # M-08: the ledger is gone but the audit survived — the
        # dedupe history was lost (data dir recreated?).
        _write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        with open(os.path.join(DATA_DIR, "send_audit.jsonl"), "w") as f:
            f.write('{"ts": 1, "direction": "proactive", "result": "ok"}\n')
        self.assertFalse(os.path.exists(
            os.path.join(DATA_DIR, "send_ledger.json")))
        code, out = _run_health(offline=True)
        self.assertEqual(code, 1)
        self.assertIn("dedupe history was lost", out)
        self.assertIn("verdict: WARNINGS", out)

    def test_ledger_missing_and_audit_missing_is_quiet(self):
        # Fresh deploy: neither file exists, nothing was lost.
        _write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        code, out = _run_health(offline=True)
        self.assertEqual(code, 0)
        self.assertNotIn("dedupe history was lost", out)

    def test_quarantined_corrupt_batch_is_bad(self):
        # M-22: a .corrupt-* pending file means a batch whose cursor
        # was already committed and will never be re-fetched — BAD
        # until an operator inspects it.
        _write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        with open(os.path.join(
                STATE_DIR, "ilink-pending.json.corrupt-1700000000-123"),
                "w") as f:
            f.write("{not json")
        code, out = _run_health(offline=True)
        self.assertEqual(code, 2)
        self.assertIn("quarantined corrupt batch", out)
        self.assertIn("verdict: BAD", out)

    def test_quarantined_commit_staging_is_not_bad(self):
        # A quarantined commit-staging file is re-fetchable, not a
        # lost batch — it must not flip health to BAD.
        _write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        with open(os.path.join(
                STATE_DIR, "ilink-commit-pending.json.corrupt-1700000000"),
                "w") as f:
            f.write("{not json")
        code, out = _run_health(offline=True)
        self.assertEqual(code, 0)
        self.assertNotIn("quarantined corrupt batch", out)

    def test_snapshot_updated_at_past_4096_bytes(self):
        # L-16: updated_at after a >4096-byte preamble must still be
        # found (the old code only read the first 4096 bytes).
        from datetime import datetime, timezone
        _write_session(bot_token="tok", login_at=int(time.time()) - 3600)
        updated_at = datetime.fromtimestamp(
            time.time() - 1800, tz=timezone.utc).isoformat()
        preamble = "<!-- " + ("x" * 5000) + " -->\n"
        with open(os.path.join(STATE_DIR, "shared-context.md"), "w") as f:
            f.write(preamble + "version: 33\n"
                    f"updated_at: {updated_at}\nttl_hours: 6\n")
        code, out = _run_health(offline=True)
        self.assertEqual(code, 0)
        self.assertIn("snapshot: v33, 30m old", out)
        self.assertNotIn("snapshot: unreadable", out)


class VersionNotifyFix4Test(Fix4TestBase):
    """M-23 (lock failure fails closed, save failure warns + non-zero),
    M-24 (partial failure returns non-zero + names the failed owners),
    M-26 (corrupt version_notify.json fails closed)."""

    def setUp(self):
        super().setUp()
        _write_json(os.path.join(DATA_DIR, "contacts.json"),
                    {"o1": {"context_token": "ctx"},
                     "o2": {"context_token": "ctx"}})
        self.rel = {"tag_name": "v9.9.9", "body": "notes",
                    "html_url": "https://example.com/r/v9.9.9"}

    def _run_notify(self, owners, codes):
        _write_json(os.path.join(DATA_DIR, "version_notify.json"),
                    {"subscribed": owners, "notified": {}})
        sent = []
        keys = {}

        def _fake_proactive(owner, text, key=None):
            sent.append(owner)
            keys[owner] = key
            return codes[owner]

        with mock.patch.object(ilink, "cmd_proactive",
                               side_effect=_fake_proactive):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink._do_version_notify("v9.9.9", self.rel)
        return code, buf.getvalue(), sent, keys

    def test_partial_failure_returns_last_code_and_names_failed(self):
        code, out, sent, keys = self._run_notify(["o1", "o2"],
                                                 {"o1": 0, "o2": 1})
        self.assertEqual(code, 1)
        self.assertIn("VERSION_NOTIFY_PARTIAL:o2", out)
        self.assertEqual(sent, ["o1", "o2"])
        # The deterministic key (M-14, exactly-once module) is passed
        # through; a crash between send and state save re-notifies
        # with the same key instead of a fresh client_id.
        self.assertEqual(keys["o1"], "version-notify:v9.9.9:o1")
        with open(os.path.join(DATA_DIR, "version_notify.json")) as f:
            state = json.load(f)
        self.assertEqual(state["notified"], {"o1": "v9.9.9"})

    def test_all_success_returns_zero_without_partial(self):
        code, out, sent, keys = self._run_notify(["o1", "o2"],
                                                 {"o1": 0, "o2": 0})
        self.assertEqual(code, 0)
        self.assertNotIn("VERSION_NOTIFY_PARTIAL", out)
        self.assertEqual(keys["o2"], "version-notify:v9.9.9:o2")

    def test_save_failure_returns_one(self):
        # M-23: sends succeeded but the notified state could not be
        # saved — the next run will re-notify, so this run must not
        # report success. The stderr warning is the cron-visible bit.
        _write_json(os.path.join(DATA_DIR, "version_notify.json"),
                    {"subscribed": ["o1"], "notified": {}})
        err = io.StringIO()
        with mock.patch.object(ilink, "cmd_proactive", return_value=0), \
                mock.patch.object(ilink, "_atomic_write",
                                  side_effect=OSError("disk full")), \
                contextlib.redirect_stderr(err):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink._do_version_notify("v9.9.9", self.rel)
        self.assertEqual(code, 1)
        self.assertIn("version_notify save failed", err.getvalue())

    def test_save_version_notify_returns_bool(self):
        self.assertTrue(ilink._save_version_notify({"subscribed": []}))
        with mock.patch.object(ilink, "_atomic_write",
                               side_effect=OSError("disk full")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertFalse(ilink._save_version_notify({}))
            self.assertIn("version_notify save failed", err.getvalue())

    def test_lock_timeout_returns_one_without_sending(self):
        # M-23 + M-44: the lock is held elsewhere; a bounded wait
        # times out and the run must NOT send unlocked.
        ilink.LOCK_ACQUIRE_TIMEOUT = 0.2
        holder = open(ilink.VERSION_NOTIFY_LOCK_FILE, "w")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            err = io.StringIO()
            with mock.patch.object(
                    ilink, "cmd_proactive",
                    side_effect=AssertionError("must not send unlocked")), \
                    contextlib.redirect_stderr(err):
                code = ilink._version_notify_locked("v9.9.9", self.rel)
            self.assertEqual(code, 1)
            self.assertIn("LOCK_TIMEOUT:version-notify", err.getvalue())
        finally:
            holder.close()

    def test_lock_open_failure_returns_one_without_sending(self):
        orig = ilink.VERSION_NOTIFY_LOCK_FILE
        ilink.VERSION_NOTIFY_LOCK_FILE = os.path.join(
            DATA_DIR, "no-such-dir", "version_notify.lock")
        try:
            err = io.StringIO()
            with mock.patch.object(
                    ilink, "cmd_proactive",
                    side_effect=AssertionError("must not send unlocked")), \
                    contextlib.redirect_stderr(err):
                code = ilink._version_notify_locked("v9.9.9", self.rel)
            self.assertEqual(code, 1)
            self.assertIn("VERSION_NOTIFY_FAILED:lock", err.getvalue())
        finally:
            ilink.VERSION_NOTIFY_LOCK_FILE = orig

    def test_corrupt_file_fails_closed(self):
        # M-26: a corrupt subscription file is an error, never "no
        # subscribers".
        with open(os.path.join(DATA_DIR, "version_notify.json"), "w") as f:
            f.write("{not json")
        with self.assertRaises(ilink.VersionNotifyCorrupt):
            ilink._load_version_notify()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink._do_version_notify("v9.9.9", self.rel)
        self.assertEqual(code, 1)
        self.assertIn("VERSION_NOTIFY_FAILED:corrupt", buf.getvalue())

    def test_subscribe_and_unsubscribe_fail_on_corrupt_file(self):
        with open(os.path.join(DATA_DIR, "version_notify.json"), "w") as f:
            f.write("{not json")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(ilink.cmd_subscribe("o1"), 1)
            self.assertEqual(ilink.cmd_unsubscribe("o1"), 1)
        out = buf.getvalue()
        self.assertIn("SUBSCRIBE_FAILED:corrupt", out)
        self.assertIn("UNSUBSCRIBE_FAILED:corrupt", out)
        self.assertNotIn("SUBSCRIBED:", out)
        self.assertNotIn("UNSUBSCRIBED:", out)

    def test_subscribe_save_failure_returns_one(self):
        with mock.patch.object(ilink, "_atomic_write",
                               side_effect=OSError("disk full")):
            buf = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(buf), \
                    contextlib.redirect_stderr(err):
                code = ilink.cmd_subscribe("o1")
            self.assertEqual(code, 1)
            self.assertIn("SUBSCRIBE_FAILED:save", buf.getvalue())
            self.assertNotIn("SUBSCRIBED:", buf.getvalue())


class QrcodeFix4Test(Fix4TestBase):
    """M-25: cmd_qrcode fails cleanly (QR_FAILED + exit 1) instead
    of a traceback; _print_qrcode rejects a response without a
    qrcode field."""

    def test_fetch_failure_returns_one(self):
        import urllib.error
        with mock.patch.object(
                ilink, "api",
                side_effect=urllib.error.URLError("network down")):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink.cmd_qrcode()
        self.assertEqual(code, 1)
        self.assertIn("QR_FAILED:URLError", buf.getvalue())

    def test_response_without_qrcode_field(self):
        with mock.patch.object(ilink, "api", return_value={"code": 0}):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink.cmd_qrcode()
        self.assertEqual(code, 1)
        self.assertIn("QR_FAILED:ValueError", buf.getvalue())

    def test_non_dict_response(self):
        with mock.patch.object(ilink, "api", return_value=["not-a-dict"]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink.cmd_qrcode()
        self.assertEqual(code, 1)
        self.assertIn("QR_FAILED:ValueError", buf.getvalue())

    def test_success_returns_zero(self):
        with mock.patch.object(
                ilink, "api",
                return_value={"qrcode": "CODE-123",
                              "qrcode_img_content": ""}):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink.cmd_qrcode()
        self.assertEqual(code, 0)
        self.assertIn("QR_CODE:", buf.getvalue())

    def test_print_qrcode_raises_on_missing_field(self):
        with self.assertRaises(ValueError):
            ilink._print_qrcode({})
        with self.assertRaises(ValueError):
            ilink._print_qrcode(["not-a-dict"])

    def test_main_qrcode_returns_failure_code(self):
        with mock.patch.object(ilink, "api",
                               side_effect=RuntimeError("boom")):
            buf = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(buf), \
                    contextlib.redirect_stderr(err):
                code = ilink.main(["ilink.py", "qrcode"])
        self.assertEqual(code, 1)
        self.assertIn("QR_FAILED:", buf.getvalue())


class SmokeFix4Test(Fix4TestBase):
    """M-27: no cached context_token means the login leg WARNs and
    the run exits 2 (SMOKE_WARN) instead of SMOKE_OK; the receive
    leg now checks owner + token presence."""

    def setUp(self):
        super().setUp()
        _write_session(bot_token="tok", login_at=1700000000)
        _write_json(os.path.join(DATA_DIR, "owner.json"),
                    {"owner_id": "o1", "owner_ids": ["o1"]})

    def test_no_ctx_login_warns_exit_2(self):
        _write_json(os.path.join(DATA_DIR, "contacts.json"), {})
        with mock.patch.object(
                ilink, "api",
                side_effect=AssertionError("probe must not run without ctx")):
            code, out = _run_smoke(no_send=True)
        self.assertEqual(code, 2)
        self.assertIn("SMOKE login: WARN", out)
        self.assertIn("SMOKE_WARN: login", out)
        self.assertNotIn("SMOKE_OK", out)
        self.assertIn("SMOKE receive: PASS", out)

    def test_no_owner_receive_fails(self):
        os.unlink(os.path.join(DATA_DIR, "owner.json"))
        _write_json(os.path.join(DATA_DIR, "contacts.json"), {})
        with mock.patch.object(ilink, "api",
                               return_value={"typing_ticket": "T"}):
            code, out = _run_smoke(no_send=True)
        self.assertEqual(code, 1)
        self.assertIn("SMOKE login: WARN", out)
        self.assertIn("SMOKE receive: FAIL", out)
        self.assertIn("no owner configured", out)
        self.assertIn("SMOKE_FAILED", out)

    def test_session_without_token_receive_fails(self):
        _write_session(login_at=1700000000)  # parses, but no bot_token
        _write_json(os.path.join(DATA_DIR, "contacts.json"),
                    {"o1": {"context_token": "ctx"}})
        with mock.patch.object(ilink, "api",
                               return_value={"typing_ticket": "T"}):
            code, out = _run_smoke(no_send=True)
        self.assertEqual(code, 1)
        self.assertIn("SMOKE login: FAIL", out)
        self.assertIn("SMOKE receive: FAIL", out)
        self.assertIn("no bot_token in session", out)

    def test_all_pass_still_ok_with_no_send(self):
        _write_json(os.path.join(DATA_DIR, "contacts.json"),
                    {"o1": {"context_token": "ctx"}})
        with mock.patch.object(ilink, "api",
                               return_value={"typing_ticket": "T"}):
            code, out = _run_smoke(no_send=True)
        self.assertEqual(code, 0)
        self.assertIn("SMOKE_OK", out)
        self.assertIn("SMOKE login: PASS", out)
        self.assertIn("SMOKE receive: PASS", out)


class LockTimeoutFix4Test(Fix4TestBase):
    """M-44: the version-notify / contacts / quote-cache locks wait
    boundedly (LOCK_EX|LOCK_NB + retries) and report LOCK_TIMEOUT."""

    def _hold(self, path):
        f = open(path, "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f

    def test_flock_with_timeout_acquires_free_lock(self):
        path = os.path.join(DATA_DIR, "free.lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            self.assertTrue(ilink._flock_with_timeout(fd, timeout=1))
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def test_flock_with_timeout_times_out(self):
        path = os.path.join(DATA_DIR, "held.lock")
        holder = self._hold(path)
        try:
            fd = os.open(path, os.O_RDWR)
            try:
                self.assertFalse(ilink._flock_with_timeout(fd, timeout=0.2))
            finally:
                os.close(fd)
        finally:
            holder.close()

    def test_contacts_lock_timeout_raises(self):
        ilink.LOCK_ACQUIRE_TIMEOUT = 0.2
        holder = self._hold(ilink.CONTACTS_LOCK_FILE)
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                with self.assertRaises(TimeoutError):
                    with ilink._contacts_lock():
                        pass
            self.assertIn("LOCK_TIMEOUT:contacts", err.getvalue())
        finally:
            holder.close()

    def test_quote_cache_upsert_proceeds_unlocked_on_timeout(self):
        # Best-effort policy: a timeout warns and proceeds unlocked
        # instead of blocking poll/send — the entry still lands.
        ilink.LOCK_ACQUIRE_TIMEOUT = 0.2
        holder = self._hold(ilink.QUOTE_CACHE_LOCK_FILE)
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                ilink._quote_cache_upsert(
                    {"m1": {"text": "hi", "kind": "text", "from": "bot",
                            "at": int(time.time())}})
            self.assertIn("LOCK_TIMEOUT:quote-cache", err.getvalue())
        finally:
            holder.close()
        cache = ilink._load_quote_cache()
        self.assertIn("m1", cache["by_id"])

    def test_quote_cache_set_media_path_proceeds_unlocked_on_timeout(self):
        ilink._quote_cache_upsert(
            {"m2": {"text": "pic", "kind": "image", "from": "bot",
                    "at": int(time.time())}})
        ilink.LOCK_ACQUIRE_TIMEOUT = 0.2
        holder = self._hold(ilink.QUOTE_CACHE_LOCK_FILE)
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                ilink._quote_cache_set_media_path("m2", "/tmp/fake.png")
            self.assertIn("LOCK_TIMEOUT:quote-cache", err.getvalue())
        finally:
            holder.close()
        cache = ilink._load_quote_cache()
        self.assertEqual(cache["by_id"]["m2"].get("media_path"),
                         "/tmp/fake.png")


class ChatlogFix4Test(Fix4TestBase):
    """L-03 (chatlog.md created 0600), L-14 (rotate via _atomic_write,
    archives 0600, no tmp leftovers), L-22 (append trims past the
    5000-line cap)."""

    def _chatlog_path(self):
        return os.path.join(DATA_DIR, "chatlog.md")

    def _run_append(self, text):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_append_chatlog(text)
        return code, buf.getvalue()

    def test_append_creates_0600(self):
        code, out = self._run_append("[2026-12-15 10:00] 用户：hi\n")
        self.assertEqual(code, 0)
        self.assertIn("APPEND_OK:1", out)
        self.assertEqual(stat.S_IMODE(os.stat(self._chatlog_path()).st_mode),
                         0o600)

    def test_append_trims_past_cap(self):
        seed = "".join("[2026-12-01 10:00] 用户：%04d\n" % i
                       for i in range(ilink.CHATLOG_MAX_LINES - 1))
        with open(self._chatlog_path(), "w") as f:
            f.write(seed)
        code, out = self._run_append(
            "".join("[2026-12-15 10:00] 用户：new-%d\n" % i
                    for i in range(5)))
        self.assertEqual(code, 0)
        with open(self._chatlog_path()) as f:
            lines = f.readlines()
        self.assertEqual(len(lines), ilink.CHATLOG_MAX_LINES)
        self.assertIn("0004", lines[0])  # oldest 4 lines trimmed
        self.assertNotIn("0000\n", "".join(lines[:10]))
        self.assertIn("new-4", lines[-1])

    def test_append_under_cap_does_not_trim(self):
        code, _ = self._run_append("[2026-12-15 10:00] 用户：one\n")
        self.assertEqual(code, 0)
        with open(self._chatlog_path()) as f:
            self.assertEqual(len(f.readlines()), 1)

    def test_rotate_archives_0600_without_tmp_leftovers(self):
        today = time.strftime("%Y-%m-%d", time.localtime())
        with open(self._chatlog_path(), "w") as f:
            f.write("[2000-01-05 10:00] 用户：old january\n")
            f.write(f"[{today} 10:00] 用户：new\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_rotate_chatlog()
        self.assertEqual(code, 0)
        self.assertIn("ROTATE_OK", buf.getvalue())
        archive = os.path.join(DATA_DIR, "chatlog-2000-01.md")
        self.assertEqual(stat.S_IMODE(os.stat(archive).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self._chatlog_path()).st_mode),
                         0o600)
        leftovers = [n for n in os.listdir(DATA_DIR)
                     if ".tmp-rotate" in n]
        self.assertEqual(leftovers, [])
        with open(archive) as f:
            self.assertIn("old january", f.read())
        with open(self._chatlog_path()) as f:
            self.assertIn("new", f.read())


class CliFix4Test(Fix4TestBase):
    """L-27 (negative ints are usage errors, exit 2) and L-28
    (unknown command prints one usage line, not the module
    docstring)."""

    def _run_main(self, argv):
        err = io.StringIO()
        out = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = ilink.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_negative_login_wait_is_usage(self):
        code, _, err = self._run_main(["ilink.py", "login", "q", "-5"])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_negative_bind_seconds_is_usage(self):
        code, _, err = self._run_main(["ilink.py", "bind", "-5"])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_negative_watchdog_age_is_usage(self):
        code, _, err = self._run_main(
            ["ilink.py", "watchdog", "--max-age-mins", "-1"])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_negative_prune_bounds_are_usage(self):
        for args in (["ilink.py", "prune-media", "--max-age-days", "-1"],
                     ["ilink.py", "prune-media", "--max-total-mb", "-1"]):
            with self.subTest(args=args):
                code, _, err = self._run_main(args)
                self.assertEqual(code, 2)
                self.assertIn("usage:", err)

    def test_zero_values_still_parse(self):
        self.assertEqual(ilink._int_arg("0", "usage: x", min_value=0), 0)
        self.assertEqual(ilink._int_arg("30", "usage: x", min_value=0), 30)
        self.assertIsNone(ilink._int_arg("-1", "usage: x", min_value=0))
        self.assertIsNone(ilink._int_arg("abc", "usage: x", min_value=0))

    def test_unknown_command_one_line_usage(self):
        code, out, err = self._run_main(["ilink.py", "bogus"])
        self.assertEqual(code, 2)
        self.assertEqual(err.strip().count("\n"), 0)  # exactly one line
        self.assertTrue(err.startswith("usage: ilink.py <command>"))
        self.assertIn("smoke-test", err)
        self.assertIn("send", err)
        self.assertNotIn("iLink WeChat bot client", out)
        self.assertNotIn("iLink WeChat bot client", err)


class PortScriptFix4Test(unittest.TestCase):
    """M-42: port_from_repo.py lives in the repo, takes the target
    dir as a parameter, covers ilink.py only, and prunes old backups
    (L-32: keep the newest 10)."""

    REPO_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "..")

    def _make_target(self):
        target = tempfile.mkdtemp(prefix="ilink-test-port-target-")
        shutil.copy2(os.path.join(self.REPO_ROOT, "ilink.py"),
                     os.path.join(target, "ilink.py"))
        return target

    def test_normalized_blanking_matches_both_sides(self):
        with open(os.path.join(self.REPO_ROOT, "ilink.py")) as f:
            repo_text = f.read()
        target = self._make_target()
        prod_line = port_from_repo._prod_bridge_line(target)
        prod_comment = port_from_repo._prod_bridge_comment()
        ported = repo_text.replace(port_from_repo.REPO_BRIDGE_BLOCK,
                                   prod_line)
        ported = ported.replace(port_from_repo.REPO_BRIDGE_COMMENT,
                                prod_comment)
        self.assertEqual(
            port_from_repo._normalized(repo_text, prod_line, prod_comment),
            port_from_repo._normalized(ported, prod_line, prod_comment))

    def test_prune_backups_keeps_newest_10(self):
        target = tempfile.mkdtemp(prefix="ilink-test-port-prune-")
        prod = os.path.join(target, "ilink.py")
        with open(prod, "w") as f:
            f.write("# fake\n")
        now = time.time()
        for i in range(12):
            bak = prod + f".bak-2026010{i % 10}-000{i}-port"
            with open(bak, "w") as f:
                f.write("# old\n")
            os.utime(bak, (now - (12 - i) * 60, now - (12 - i) * 60))
        pruned = port_from_repo._prune_backups(prod)
        self.assertEqual(pruned, 2)
        remaining = sorted(n for n in os.listdir(target)
                           if n.startswith("ilink.py.bak-"))
        self.assertEqual(len(remaining), 10)
        self.assertNotIn("ilink.py.bak-20260100-0000-port", remaining)
        self.assertNotIn("ilink.py.bak-20260101-0001-port", remaining)

    def test_prune_backups_fewer_than_keep_is_noop(self):
        target = tempfile.mkdtemp(prefix="ilink-test-port-prune2-")
        prod = os.path.join(target, "ilink.py")
        with open(prod, "w") as f:
            f.write("# fake\n")
        with open(prod + ".bak-20260101-0000-port", "w") as f:
            f.write("# old\n")
        self.assertEqual(port_from_repo._prune_backups(prod), 0)
        self.assertTrue(os.path.exists(prod + ".bak-20260101-0000-port"))

    def _run_port(self, target, health_rc=0, health_out="verdict: OK\n"):
        fake = subprocess.CompletedProcess(args=[], returncode=health_rc,
                                           stdout=health_out, stderr="")
        with mock.patch.object(port_from_repo.subprocess, "run",
                               return_value=fake):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = port_from_repo.port(target)
        return code, buf.getvalue()

    def test_port_success_patches_bridge(self):
        target = self._make_target()
        code, out = self._run_port(target)
        self.assertEqual(code, 0)
        self.assertIn("port OK", out)
        with open(os.path.join(target, "ilink.py")) as f:
            content = f.read()
        self.assertIn(
            f'BRIDGE = os.path.expanduser("{os.path.abspath(target)}")',
            content)
        self.assertIn("ILINK_DATA_DIR does NOT apply here", content)
        self.assertNotIn("os.path.join(os.path.dirname(os.path.abspath"
                         "(__file__)), \"data\")", content)
        backups = [n for n in os.listdir(target)
                   if n.startswith("ilink.py.bak-")]
        self.assertEqual(len(backups), 1)

    def test_port_health_gate_failure_restores_backup(self):
        target = self._make_target()
        with open(os.path.join(target, "ilink.py")) as f:
            original = f.read()
        code, out = self._run_port(target, health_rc=1,
                                   health_out="verdict: BAD\n")
        self.assertEqual(code, 1)
        self.assertIn("health gate FAILED", out)
        with open(os.path.join(target, "ilink.py")) as f:
            self.assertEqual(f.read(), original)

    def test_port_scope_is_ilink_py_only(self):
        # The docstring states the scope so a later reader does not
        # assume hook scripts ride along (they update via update-to).
        self.assertIn("ilink.py ONLY", port_from_repo.__doc__)
        self.assertIn("update-to", port_from_repo.__doc__)


class HookScriptsFix4Test(unittest.TestCase):
    """M-43: ilink-dispatch.sh + ilink-pending-watchdog.sh live in
    examples/muse-hook/; dispatch refuses to run unlocked when flock
    is unavailable (fix3 item 2 boundary gap)."""

    HOOK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "..", "examples", "muse-hook")

    def test_both_scripts_pass_bash_syntax_check(self):
        for name in ("ilink-dispatch.sh", "ilink-pending-watchdog.sh"):
            with self.subTest(script=name):
                rc = subprocess.run(
                    ["bash", "-n", os.path.join(self.HOOK_DIR, name)],
                    capture_output=True, text=True)
                self.assertEqual(rc.returncode, 0, rc.stderr)

    def test_dispatch_refuses_without_flock(self):
        # A PATH with date/mkdir/jq/bash but no flock: the script
        # must exit 1 saying so, not silently run unlocked.
        bindir = tempfile.mkdtemp(prefix="ilink-test-noflock-bin-")
        for tool in ("bash", "date", "mkdir", "jq"):
            src = shutil.which(tool)
            if src:
                os.symlink(src, os.path.join(bindir, tool))
        state = tempfile.mkdtemp(prefix="ilink-test-noflock-state-")
        env = dict(os.environ)
        env["PATH"] = bindir
        env["ILINK_HOOK_STATE_DIR"] = state
        env["ILINK_DISPATCH_STATE_FILE"] = os.path.join(
            state, "ilink-dispatch-state.json")
        env["ILINK_DISPATCH_KEEPER_CMD"] = "true"
        env["ILINK_DISPATCH_PENDING_WATCHDOG_CMD"] = "true"
        env["ILINK_DISPATCH_ILINK_PY"] = "true"
        proc = subprocess.run(
            ["/bin/bash", os.path.join(self.HOOK_DIR, "ilink-dispatch.sh")],
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("flock", proc.stdout + proc.stderr)
        self.assertIn("refusing to run unlocked", proc.stdout + proc.stderr)

    def test_dispatch_defaults_are_repo_relative(self):
        # Repo copies must not hardcode the production deploy paths
        # (~/hooks/scripts, ~/workspace/wechat-bridge/ilink.py):
        # sibling scripts resolve from the script's own directory and
        # ilink.py via $ILINK_CLIENT / $BRIDGE, like ilink-watch.sh.
        with open(os.path.join(self.HOOK_DIR, "ilink-dispatch.sh")) as f:
            text = f.read()
        self.assertNotIn("$HOME/hooks/scripts/ilink-keeper.sh", text)
        self.assertNotIn("$HOME/workspace/wechat-bridge/ilink.py", text)
        self.assertIn("ILINK_CLIENT", text)

    def test_watchdog_defaults_stay_parameterized(self):
        with open(os.path.join(
                self.HOOK_DIR, "ilink-pending-watchdog.sh")) as f:
            text = f.read()
        self.assertIn("ILINK_HOOK_STATE_DIR", text)
        self.assertIn("PENDING_WATCHDOG_THRESHOLD", text)


if __name__ == "__main__":
    unittest.main()
