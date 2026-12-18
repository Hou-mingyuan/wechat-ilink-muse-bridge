#!/usr/bin/env python3
"""Fix-4 exactly-once send tests (fourth-round review, 2026-12-15).

Covers the exactly-once module's items only:
H-06 (unknown ledger state), H-07 (ret=-2 with message_id),
M-06 (non-dict responses), M-07 (short critical sections),
M-09 (expired/unknown intent reuse, malformed entries, prune scope),
M-10 (key binding to recipient/kind/text hash, --key without value),
M-11 (unified retry: media ret=-2, permanent errors, send-step retry),
M-12 (delivery_pending lock, CAP eviction audit, bad `at`),
M-13 (ledger-corrupt health status bit),
M-14 (version-notify deterministic key, welcome ledger entry),
L-03 (audit file created 0600), L-06 (token_expired audited verbatim),
L-07 (bind -14 via stale window, _clear_token_stale placement),
L-08 (stale write failure memory fallback),
L-31 (`at` guard + shared network-retry helper).

All values below are fake test fixtures (fake tokens, ids, paths).
"""
import contextlib
import io
import json
import multiprocessing
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-fix4-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402


def _pin_paths():
    ilink.BRIDGE = DATA_DIR
    ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
    ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
    ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
    ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
    ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
    ilink.SEND_LEDGER_LOCK_FILE = os.path.join(DATA_DIR, "send_ledger.lock")
    ilink.DELIVERY_PENDING_FILE = os.path.join(DATA_DIR, "delivery_pending.json")
    ilink.DELIVERY_PENDING_LOCK_FILE = os.path.join(
        DATA_DIR, "delivery_pending.lock")
    ilink.QUOTE_CACHE_FILE = os.path.join(DATA_DIR, "quote_cache.json")
    ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(DATA_DIR, "quote_cache.lock")
    ilink.TOKEN_STALE_FILE = os.path.join(DATA_DIR, "token_stale.json")
    ilink.LEDGER_CORRUPT_STATE_FILE = os.path.join(
        DATA_DIR, "ledger_corrupt.json")
    ilink.VERSION_NOTIFY_FILE = os.path.join(DATA_DIR, "version_notify.json")
    with open(ilink.SESSION_FILE, "w") as f:
        json.dump({"bot_token": "tok"}, f)
    with open(ilink.CONTACTS_FILE, "w") as f:
        json.dump({"u1": {"context_token": "ctx-1"},
                   "owner-1": {"context_token": "ctx-1"}}, f)
    for p in (ilink.SEND_AUDIT_FILE, ilink.SEND_LEDGER_FILE,
              ilink.SEND_LEDGER_LOCK_FILE, ilink.DELIVERY_PENDING_FILE,
              ilink.QUOTE_CACHE_FILE, ilink.TOKEN_STALE_FILE,
              ilink.LEDGER_CORRUPT_STATE_FILE, ilink.VERSION_NOTIFY_FILE):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def _run(func, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = func(*args, **kwargs)
    return code, buf.getvalue()


def _ledger():
    try:
        with open(ilink.SEND_LEDGER_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def _write_ledger(book):
    with open(ilink.SEND_LEDGER_FILE, "w") as f:
        json.dump(book, f)


def _audit_entries():
    try:
        with open(ilink.SEND_AUDIT_FILE) as f:
            return [json.loads(ln) for ln in f if ln.strip()]
    except FileNotFoundError:
        return []


def _pending():
    try:
        with open(ilink.DELIVERY_PENDING_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


class ClassifyNonDictTest(unittest.TestCase):
    """M-06: a legal JSON response that is not an object must not crash."""

    def setUp(self):
        _pin_paths()

    def test_classify_non_dict_is_app_error(self):
        for data in ([], "ok", 42, None, True):
            self.assertEqual(
                ilink._classify_send_response(data, True), "app_error")
            self.assertEqual(
                ilink._classify_send_response(data, False), "app_error")

    def test_proactive_predicate_non_dict(self):
        self.assertTrue(ilink._proactive_needs_tokenless_retry([]))
        self.assertTrue(ilink._proactive_needs_tokenless_retry("x"))

    def test_send_non_dict_response_is_send_failed_not_traceback(self):
        with mock.patch.object(ilink, "api", return_value=["not", "a", "dict"]):
            code, out = _run(ilink.cmd_send, "u1", "ctx-1", "hi")
        self.assertEqual(code, 1)
        self.assertIn("SEND_FAILED", out)
        self.assertNotIn("Traceback", out)

    def test_welcome_segment_non_dict_response(self):
        with mock.patch.object(ilink, "_send_raw", return_value=[1, 2]):
            ok, code = ilink._send_welcome_segment(
                "u1", "ctx-1", "hi", "tok", "cid-1")
        self.assertFalse(ok)


class UnknownStateTest(unittest.TestCase):
    """H-06 + M-09: the third ledger state `unknown`."""

    def setUp(self):
        _pin_paths()

    def test_expired_intent_reuses_client_id_as_unknown(self):
        now = int(time.time())
        _write_ledger({"k": {"client_id": "c-old", "at": now - 8 * 86400,
                             "status": "intent"}})
        client_id, already = ilink._resolve_send_intent("k")
        self.assertEqual(client_id, "c-old")
        self.assertFalse(already)
        ent = _ledger()["k"]
        self.assertEqual(ent["status"], "unknown")
        self.assertEqual(ent["first_sent_at"], now - 8 * 86400)
        self.assertIn("last_result", ent)

    def test_unknown_fresh_reuses_client_id(self):
        now = int(time.time())
        _write_ledger({"k": {"client_id": "c-u", "at": now - 100,
                             "status": "unknown",
                             "first_sent_at": now - 8 * 86400,
                             "last_result": "intent_expired"}})
        client_id, already = ilink._resolve_send_intent("k")
        self.assertEqual((client_id, already), ("c-u", False))

    def test_unknown_expired_gets_fresh_client_id(self):
        now = int(time.time())
        _write_ledger({"k": {"client_id": "c-u", "at": now - 31 * 86400,
                             "status": "unknown",
                             "first_sent_at": now - 40 * 86400,
                             "last_result": "intent_expired"}})
        client_id, already = ilink._resolve_send_intent("k")
        self.assertNotEqual(client_id, "c-u")
        self.assertFalse(already)
        self.assertEqual(_ledger()["k"]["status"], "intent")

    def test_legacy_entry_without_status_still_reads(self):
        now = int(time.time())
        _write_ledger({"k": {"client_id": "c-old", "at": now,
                             "result": "ok"}})
        client_id, already = ilink._resolve_send_intent("k")
        self.assertEqual((client_id, already), ("c-old", True))

    def test_non_dict_entry_is_dropped_not_fatal(self):
        _write_ledger({"k": "not-a-dict", "other": {"client_id": "c2",
                                                    "at": int(time.time()),
                                                    "status": "intent"}})
        client_id, already = ilink._resolve_send_intent("k")
        self.assertTrue(client_id.startswith("muse-wechat-"))
        self.assertFalse(already)
        # The other key's pending intent survives this key's send.
        self.assertIn("other", _ledger())
        self.assertEqual(_ledger()["other"]["client_id"], "c2")

    def test_check_send_ledger_non_dict_entry(self):
        _write_ledger({"k": [1, 2, 3]})
        self.assertIsNone(ilink._check_send_ledger("k"))

    def test_prune_keep_unconfirmed_keeps_old_intent(self):
        now = int(time.time())
        book = {"sent-old": {"client_id": "c1", "at": now - 31 * 86400,
                             "status": "sent"},
                "intent-old": {"client_id": "c2", "at": now - 8 * 86400,
                               "status": "intent"},
                "unknown-old": {"client_id": "c3", "at": now - 31 * 86400,
                                "status": "unknown"}}
        kept = ilink._prune_send_ledger(book, now, keep_unconfirmed=True)
        self.assertEqual(set(kept), {"intent-old"})
        # Default (explicit-cleanup) behaviour is unchanged.
        kept2 = ilink._prune_send_ledger(book, now)
        self.assertEqual(set(kept2), set())


class KeyBindingTest(unittest.TestCase):
    """M-10: an intent is bound to (to, kind, text hash); reuse with a
    different binding is refused fail-closed, never silently reused."""

    def setUp(self):
        _pin_paths()

    def _send(self, to, text, key):
        api = mock.Mock(return_value={"code": 0, "message_id": "mid-1"})
        with mock.patch.object(ilink, "api", api):
            return _run(ilink.cmd_send, to, "ctx-1", text, key=key)

    def test_same_binding_reuses(self):
        code, out = self._send("u1", "hi", "k-bind")
        self.assertIn("SEND_OK", out)
        code, out = self._send("u1", "hi", "k-bind")
        self.assertIn("SEND_ALREADY_SENT", out)

    def test_different_text_same_key_refused(self):
        code, out = self._send("u1", "hi", "k-bind")
        self.assertIn("SEND_OK", out)
        code, out = self._send("u1", "different text", "k-bind")
        self.assertEqual(code, 1)
        self.assertIn("KEY_BINDING_MISMATCH", out)
        self.assertTrue(any(
            e.get("result") == "key_binding_mismatch"
            for e in _audit_entries()))

    def test_different_recipient_same_key_refused(self):
        code, out = self._send("u1", "hi", "k-bind")
        self.assertIn("SEND_OK", out)
        code, out = self._send("owner-1", "hi", "k-bind")
        self.assertEqual(code, 1)
        self.assertIn("KEY_BINDING_MISMATCH", out)

    def test_legacy_entry_without_binding_is_not_refused(self):
        now = int(time.time())
        _write_ledger({"k-old": {"client_id": "c-old", "at": now,
                                 "status": "intent"}})
        code, out = self._send("u1", "hi", "k-old")
        self.assertEqual(code, 0)
        self.assertIn("SEND_OK", out)

    def test_pop_key_without_value_errors(self):
        err = io.StringIO()
        out = io.StringIO()
        with mock.patch.object(ilink, "api",
                               return_value={"code": 0, "message_id": "m"}), \
                contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(out):
            code = ilink.main(["ilink.py", "send", "u1", "ctx-1", "hi",
                               "--key"])
        self.assertEqual(code, 2)
        self.assertIn("--key", err.getvalue())

    def test_pop_key_with_value_still_works(self):
        with mock.patch.object(ilink, "api",
                               return_value={"code": 0, "message_id": "m"}):
            code, out = _run(ilink.main, ["ilink.py", "send", "u1", "ctx-1",
                                          "hi", "--key", "k-cli"])
        self.assertEqual(code, 0)
        self.assertIn("SEND_OK", out)
        self.assertIn("k-cli", _ledger())


class ProactiveRetMinus2Test(unittest.TestCase):
    """H-07: ret=-2 WITH a message_id means the first response already
    carried an id — treat as delivered, do not blindly retry tokenless.
    (Whether the server really delivered in that case is still
    unverified live — see the code comment; this only pins the
    client-side rule.)"""

    def setUp(self):
        _pin_paths()

    def test_ret_minus_2_with_message_id_no_retry(self):
        calls = {"n": 0}

        def fake_api(*args, **kwargs):
            calls["n"] += 1
            return {"code": 0, "ret": -2, "errmsg": "",
                    "message_id": "mid-0"}

        with mock.patch.object(ilink, "api", side_effect=fake_api):
            code, out = _run(ilink.cmd_proactive, "u1", "hello", key="p-mid")
        self.assertEqual(code, 0)
        self.assertIn("PROACTIVE_OK", out)
        self.assertNotIn("RETRY_WITHOUT_TOKEN", out)
        self.assertEqual(calls["n"], 1)
        self.assertIn("mid-0", _pending())
        self.assertEqual(_ledger()["p-mid"]["status"], "sent")

    def test_ret_minus_2_without_message_id_still_retries(self):
        calls = {"n": 0}

        def fake_api(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"code": 0, "ret": -2, "errmsg": ""}
            return {"code": 0, "message_id": "mid-1"}

        with mock.patch.object(ilink, "api", side_effect=fake_api):
            code, out = _run(ilink.cmd_proactive, "u1", "hello")
        self.assertEqual(code, 0)
        self.assertIn("RETRY_WITHOUT_TOKEN", out)
        self.assertIn("PROACTIVE_OK", out)
        self.assertEqual(calls["n"], 2)
        self.assertIn("mid-1", _pending())

    def test_predicate_message_id_wins_over_ret(self):
        self.assertFalse(ilink._proactive_needs_tokenless_retry(
            {"code": 0, "ret": -2, "message_id": "mid-0"},
            require_message_id=True))
        self.assertTrue(ilink._proactive_needs_tokenless_retry(
            {"code": 0, "ret": -2}, require_message_id=True))
        # A non-zero code is a permanent app error: no tokenless retry.
        self.assertFalse(ilink._proactive_needs_tokenless_retry(
            {"code": 1, "errmsg": "bad recipient"}))


class ShortCriticalSectionTest(unittest.TestCase):
    """M-07: the flock covers only the short ledger critical sections;
    network I/O runs outside it, while same-key sends still serialize
    in-process (per-key lock) and reuse one client_id across processes."""

    def setUp(self):
        _pin_paths()

    def test_concurrent_same_key_threads_call_api_once(self):
        calls = []

        def slow_api(*args, **kwargs):
            time.sleep(0.3)
            calls.append(args[2]["msg"]["client_id"])
            return {"code": 0, "message_id": "mid-1"}

        codes = []

        def worker():
            codes.append(ilink.cmd_send("u1", "ctx-1", "hi",
                                        key="k-race"))

        # One process-global capture for the whole threaded section:
        # per-thread redirect_stdout swaps the global stream, so two
        # racing threads would leak each other's prints to real stdout.
        with mock.patch.object(ilink, "api", side_effect=slow_api), \
                contextlib.redirect_stdout(io.StringIO()):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(sorted(codes), [0, 0])
        self.assertEqual(len(calls), 1)
        self.assertEqual(_ledger()["k-race"]["status"], "sent")

    def test_different_keys_run_concurrently(self):
        # Two different keys must NOT serialize on each other: with a
        # 0.3s API each, two threads should finish well under 0.6s
        # of serialized time (generous bound for slow CI).
        started = threading.Event()

        def slow_api(*args, **kwargs):
            started.set()
            time.sleep(0.3)
            return {"code": 0, "message_id": "mid-1"}

        def worker(key):
            ilink.cmd_send("u1", "ctx-1", "hi", key=key)

        t0 = time.time()
        with mock.patch.object(ilink, "api", side_effect=slow_api), \
                contextlib.redirect_stdout(io.StringIO()):
            threads = [threading.Thread(target=worker, args=(k,))
                       for k in ("k-a", "k-b")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        self.assertLess(time.time() - t0, 0.55)

    def test_lock_not_held_during_network_io(self):
        # While one keyed send is inside a slow API call, another
        # process must still be able to acquire the ledger lock for
        # its own short critical section (resolve/mark) — i.e. the
        # flock is not held across the network call.
        lock_free = threading.Event()

        def slow_api(*args, **kwargs):
            def probe():
                try:
                    with ilink._send_ledger_lock():
                        lock_free.set()
                except Exception:
                    pass
            threading.Thread(target=probe).start()
            time.sleep(0.3)
            return {"code": 0, "message_id": "mid-1"}

        with mock.patch.object(ilink, "api", side_effect=slow_api):
            code, out = _run(ilink.cmd_send, "u1", "ctx-1", "hi",
                             key="k-slow")
        self.assertEqual(code, 0)
        self.assertTrue(lock_free.wait(timeout=5))

    def test_multiprocess_resolve_reuses_one_client_id(self):
        # Two processes resolving the same key at once must get the
        # same client_id (short flock around resolve serializes them).
        # Fork start method: children inherit the patched paths.
        def child(out_path):
            try:
                cid, _ = ilink._resolve_send_intent("k-mp")
                with open(out_path, "w") as f:
                    f.write(cid)
            except Exception as e:  # noqa: BLE001 - report via file
                with open(out_path, "w") as f:
                    f.write(f"ERROR:{type(e).__name__}")

        ctx = multiprocessing.get_context("fork")
        paths = [os.path.join(DATA_DIR, f"mp-{i}.txt") for i in range(2)]
        procs = [ctx.Process(target=child, args=(p,)) for p in paths]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=30)
        self.assertFalse(any(p.is_alive() for p in procs))
        cids = []
        for p in paths:
            with open(p) as f:
                cids.append(f.read())
        self.assertEqual(len(cids), 2)
        self.assertFalse(any(c.startswith("ERROR") for c in cids))
        self.assertEqual(cids[0], cids[1])


class MediaRetryTest(unittest.TestCase):
    """M-11: media sends share the retry rules; the send step (not the
    upload) is what gets one same-client_id network retry."""

    def setUp(self):
        _pin_paths()
        self.path = os.path.join(DATA_DIR, "pic.jpg")
        with open(self.path, "wb") as f:
            # JPEG SOI magic: fix4-media's send-image magic check
            # (M-35) refuses image bytes without a known magic.
            f.write(b"\xff\xd8\xff\xe0fake-jpeg")

    def _fake_upload(self, *args, **kwargs):
        return {"media": {"encrypt_query_param": "x", "aes_key": "eQ==",
                          "encrypt_type": 1},
                "cipher_size": 10, "md5": "m", "rawsize": 3}

    def test_send_media_network_error_retries_send_not_upload(self):
        uploads = {"n": 0}

        def upload(*args, **kwargs):
            uploads["n"] += 1
            return self._fake_upload()

        api_calls = {"n": 0}

        def flaky_api(*args, **kwargs):
            api_calls["n"] += 1
            if api_calls["n"] == 1:
                raise RuntimeError("boom")
            return {"code": 0, "message_id": "mid-1"}

        with mock.patch.object(ilink, "_upload_media",
                               side_effect=upload), \
                mock.patch.object(ilink, "api", side_effect=flaky_api), \
                mock.patch.object(time, "sleep"):
            code, out = _run(ilink.cmd_send_media, "u1", "ctx-1",
                             self.path, 2, key="m-retry")
        self.assertEqual(code, 0)
        self.assertIn("SEND_OK", out)
        self.assertEqual(uploads["n"], 1)
        self.assertEqual(api_calls["n"], 2)

    def test_proactive_media_ret_minus_2_retries_tokenless(self):
        calls = {"n": 0}

        def fake_api(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"code": 0, "ret": -2, "errmsg": ""}
            return {"code": 0, "message_id": "mid-1"}

        with mock.patch.object(ilink, "_upload_media",
                               side_effect=self._fake_upload), \
                mock.patch.object(ilink, "api", side_effect=fake_api):
            code, out = _run(ilink.cmd_proactive_media, "u1", self.path, 2)
        self.assertEqual(code, 0)
        self.assertIn("PROACTIVE_OK", out)
        self.assertEqual(calls["n"], 2)

    def test_proactive_media_permanent_error_no_tokenless_retry(self):
        calls = {"n": 0}

        def fake_api(*args, **kwargs):
            calls["n"] += 1
            return {"code": 1, "errmsg": "bad recipient"}

        with mock.patch.object(ilink, "_upload_media",
                               side_effect=self._fake_upload), \
                mock.patch.object(ilink, "api", side_effect=fake_api):
            code, out = _run(ilink.cmd_proactive_media, "u1", self.path, 2)
        self.assertEqual(code, 1)
        self.assertIn("PROACTIVE_FAILED", out)
        self.assertEqual(calls["n"], 1)

    def test_proactive_text_network_error_retries_once(self):
        calls = {"n": 0}

        def flaky_api(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return {"code": 0, "message_id": "mid-1"}

        with mock.patch.object(ilink, "api", side_effect=flaky_api), \
                mock.patch.object(time, "sleep"):
            code, out = _run(ilink.cmd_proactive, "u1", "hello")
        self.assertEqual(code, 0)
        self.assertIn("PROACTIVE_OK", out)
        self.assertEqual(calls["n"], 2)


class DeliveryPendingLockTest(unittest.TestCase):
    """M-12 + L-31: pending file is locked, CAP eviction is audited,
    and a malformed `at` cannot crash the poll round."""

    def setUp(self):
        _pin_paths()

    def test_bad_at_treated_as_expired_not_crash(self):
        now = int(time.time())
        with open(ilink.DELIVERY_PENDING_FILE, "w") as f:
            json.dump({"m-bad": {"to": "u1", "client_id": "c-bad",
                                 "at": "not-a-number", "kind": "text"},
                       "m-nonint": {"to": "u1", "client_id": "c-ni",
                                    "at": [1, 2], "kind": "text"}}, f)
        confirmed, unconfirmed = ilink._check_delivery_pending(set(), now=now)
        self.assertEqual(confirmed, [])
        self.assertEqual(sorted(unconfirmed), ["m-bad", "m-nonint"])
        self.assertEqual(_pending(), {})
        self.assertEqual(
            len([e for e in _audit_entries()
                 if e.get("result") == "no_echo"]), 2)

    def test_cap_eviction_audited(self):
        ilink.DELIVERY_PENDING_CAP = 3
        try:
            for i in range(5):
                ilink._record_delivery_pending(f"m{i}", "u1", f"c{i}", "text")
        finally:
            ilink.DELIVERY_PENDING_CAP = 200
        self.assertEqual(len(_pending()), 3)
        evicted = [e for e in _audit_entries()
                   if e.get("result") == "pending_evicted"]
        self.assertEqual(len(evicted), 2)

    def test_concurrent_record_does_not_lose_entries(self):
        def worker(i):
            ilink._record_delivery_pending(f"m{i}", "u1", f"c{i}", "text")

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(len(_pending()), 20)


class LedgerCorruptBitTest(unittest.TestCase):
    """M-13: health sets (and clears) a dedicated ledger-corrupt
    status bit for the hook/keeper alert chain to read."""

    def setUp(self):
        _pin_paths()

    def test_health_sets_and_clears_corrupt_bit(self):
        with open(ilink.SEND_LEDGER_FILE, "w") as f:
            f.write("garbage{")
        with contextlib.redirect_stdout(io.StringIO()):
            code = ilink.cmd_health(offline=True)
        self.assertIn(code, (1, 2))
        self.assertTrue(os.path.exists(ilink.LEDGER_CORRUPT_STATE_FILE))
        with open(ilink.LEDGER_CORRUPT_STATE_FILE) as f:
            state = json.load(f)
        self.assertIn("since", state)
        os.remove(ilink.SEND_LEDGER_FILE)
        with contextlib.redirect_stdout(io.StringIO()):
            ilink.cmd_health(offline=True)
        self.assertFalse(os.path.exists(ilink.LEDGER_CORRUPT_STATE_FILE))

    def test_keyed_send_corrupt_sets_bit(self):
        with open(ilink.SEND_LEDGER_FILE, "w") as f:
            f.write("garbage{")
        with mock.patch.object(ilink, "api",
                               return_value={"code": 0, "message_id": "m"}):
            code, out = _run(ilink.cmd_send, "u1", "ctx-1", "hi", key="k-c")
        self.assertEqual(code, 1)
        self.assertIn("LEDGER_CORRUPT", out)
        self.assertTrue(os.path.exists(ilink.LEDGER_CORRUPT_STATE_FILE))


class VersionNotifyAndWelcomeTest(unittest.TestCase):
    """M-14: version notices use a deterministic key; welcome bubbles
    are recorded in the ledger."""

    def setUp(self):
        _pin_paths()

    def test_version_notify_uses_deterministic_key(self):
        seen = {}

        def fake_proactive(owner, text, key=None):
            seen["key"] = key
            return 0

        with open(ilink.VERSION_NOTIFY_FILE, "w") as f:
            json.dump({"subscribed": ["owner-1"], "notified": {}}, f)
        with mock.patch.object(ilink, "cmd_proactive",
                               side_effect=fake_proactive):
            code = ilink._do_version_notify(
                "v9.9.9", {"body": "notes",
                           "html_url": "https://example.invalid/r"})
        self.assertEqual(code, 0)
        self.assertEqual(seen["key"], "version-notify:v9.9.9:owner-1")

    def test_welcome_bubbles_recorded_in_ledger(self):
        state_path = os.path.join(DATA_DIR, "bind_state.json")
        state = {"owner_id": "owner-1", "context_token": "ctx-1",
                 "claim_id": "claim-1", "welcome_sent": 0,
                 "commit": {"ids": [], "cursor": ""}}
        with open(state_path, "w") as f:
            json.dump(state, f)
        sends = {"n": 0}

        def fake_raw(to, ctx, text, token, client_id=None):
            sends["n"] += 1
            return {"code": 0, "message_id": f"w{sends['n']}"}

        with mock.patch.object(ilink, "_send_raw", side_effect=fake_raw):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink._deliver_pending_welcome("tok")
            out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("BIND_OK:owner-1", out)
        self.assertEqual(sends["n"], len(ilink.WELCOME_MESSAGES))
        for i in range(len(ilink.WELCOME_MESSAGES)):
            ent = _ledger().get(f"welcome:claim-1:{i}")
            self.assertIsNotNone(ent)
            self.assertEqual(ent["status"], "sent")
        # A re-run must not resend: the ledger says already sent.
        with open(state_path, "w") as f:
            json.dump(state, f)
        with mock.patch.object(ilink, "_send_raw", side_effect=fake_raw):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink._deliver_pending_welcome("tok")
        self.assertEqual(code, 0)
        self.assertEqual(sends["n"], len(ilink.WELCOME_MESSAGES))


class AuditAndTokenStaleTest(unittest.TestCase):
    """L-03, L-06, L-07, L-08."""

    def setUp(self):
        _pin_paths()

    def test_audit_file_created_0600(self):
        ilink._audit_send("send", "u1", "c1", "ok")
        mode = stat.S_IMODE(os.stat(ilink.SEND_AUDIT_FILE).st_mode)
        self.assertEqual(mode, 0o600)

    def test_token_expired_audited_verbatim(self):
        with mock.patch.object(ilink, "api",
                               return_value={"code": -14}):
            code, out = _run(ilink.cmd_send, "u1", "ctx-1", "hi")
        self.assertIn(code, (2, 3))
        results = [e["result"] for e in _audit_entries()]
        self.assertIn("token_expired", results)
        self.assertNotIn("app_error", results)

    def test_note_token_stale_write_failure_memory_fallback(self):
        # First sighting at t=1000, second at t=1010: with the memory
        # fallback the second call reports 10s since first_seen even
        # though every disk write fails; without it, it would reset
        # to 0 and a -14 streak would never escalate to expired.
        with mock.patch.object(ilink, "_atomic_write",
                               side_effect=OSError("disk full")), \
                mock.patch.object(time, "time", side_effect=[1000, 1010]):
            first = ilink._note_token_stale()
            second = ilink._note_token_stale()
        self.assertEqual(first, 0)
        self.assertEqual(second, 10)

    def test_bind_welcome_minus_14_uses_stale_window(self):
        state_path = os.path.join(DATA_DIR, "bind_state.json")
        state = {"owner_id": "owner-1", "context_token": "ctx-1",
                 "claim_id": "claim-1", "welcome_sent": 0,
                 "commit": {"ids": [], "cursor": ""}}
        with open(state_path, "w") as f:
            json.dump(state, f)
        with mock.patch.object(ilink, "_send_welcome_segment",
                               return_value=(False, -14)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink._deliver_pending_welcome("tok")
            out = buf.getvalue()
        # Inside the 1h window this must be TOKEN_STALE (exit 3), not
        # the old hard TOKEN_EXPIRED (exit 2).
        self.assertEqual(code, 3)
        self.assertIn("TOKEN_STALE", out)

    def test_clear_token_stale_after_ok_even_when_mark_fails(self):
        # A -14 first plants the stale marker; a later ok send whose
        # ledger marking fails must still clear it (the server already
        # accepted the message — stale state must not linger).
        with open(ilink.TOKEN_STALE_FILE, "w") as f:
            json.dump({"first_seen": int(time.time())}, f)
        orig_mark = ilink._mark_send_ledger_sent
        calls = {"n": 0}

        def flaky_mark(key, cid, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("mark failed")
            return orig_mark(key, cid, *args, **kwargs)

        with mock.patch.object(ilink, "api",
                               return_value={"code": 0, "message_id": "m1"}), \
                mock.patch.object(ilink, "_mark_send_ledger_sent",
                                  side_effect=flaky_mark):
            code, out = _run(ilink.cmd_send, "u1", "ctx-1", "hi", key="k-st")
        self.assertEqual(code, 1)
        self.assertIn("LEDGER_WRITE_FAILED", out)
        self.assertFalse(os.path.exists(ilink.TOKEN_STALE_FILE))


if __name__ == "__main__":
    unittest.main()
