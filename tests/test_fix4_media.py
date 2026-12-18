#!/usr/bin/env python3
"""Regression tests for the media module, fourth-round review
(2026-12-15): H-10, M-29..M-35, L-17..L-19, L-24.

All fixtures use fake data only (fake keys, fake CDN on 127.0.0.1,
mocked transports) — no real tokens, keys, or owner ids.

Run from the repo root:

    PYTHONPATH=/home/hatch/.local/lib/python3.12/site-packages \
        python3 -m unittest discover -s tests -v
    # or: python3 tests/test_fix4_media.py
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-fix4media-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-fix4media-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
# The H-10 test serves its mock CDN from loopback (http://127.0.0.1):
# the M-01 URL allowlist only lets that through with this test-only
# escape hatch. Mocked-transport tests below use an allowlisted
# weixin.qq.com host instead, so they never depend on this flag.
os.environ["ILINK_MEDIA_URL_ALLOW_LOOPBACK"] = "1"
import ilink  # noqa: E402

KEY = bytes(range(16))
AES_KEY_B64 = base64.b64encode(KEY.hex().encode("ascii")).decode("ascii")


def _pin_paths(test):
    """Point every ilink path this file touches at temp dirs."""
    test._saved = {}
    for name in ("BRIDGE", "MEDIA_DIR", "SESSION_FILE", "CONTACTS_FILE",
                 "SEEN_FILE", "QUOTE_CACHE_FILE", "QUOTE_CACHE_LOCK_FILE",
                 "SEND_LEDGER_FILE", "SEND_LEDGER_LOCK_FILE",
                 "SEND_AUDIT_FILE", "DELIVERY_PENDING_FILE",
                 "TOKEN_STALE_FILE"):
        test._saved[name] = getattr(ilink, name, None)
    ilink.BRIDGE = DATA_DIR
    ilink.MEDIA_DIR = os.path.join(DATA_DIR, "media")
    ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
    ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
    ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
    ilink.QUOTE_CACHE_FILE = os.path.join(DATA_DIR, "quote_cache.json")
    ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(DATA_DIR, "quote_cache.lock")
    ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
    ilink.SEND_LEDGER_LOCK_FILE = os.path.join(DATA_DIR, "send_ledger.lock")
    ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
    ilink.DELIVERY_PENDING_FILE = os.path.join(DATA_DIR, "delivery_pending.json")
    ilink.TOKEN_STALE_FILE = os.path.join(DATA_DIR, "token_stale.json")
    os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
    for d in (DATA_DIR, STATE_DIR, ilink.MEDIA_DIR):
        os.makedirs(d, exist_ok=True)
    test.addCleanup(_restore_paths, test)


def _restore_paths(self):
    for name, value in self._saved.items():
        setattr(ilink, name, value)


class _FakeResp:
    """Minimal urlopen response for _http_get_range tests."""

    def __init__(self, chunks, status=200, headers=None, delay=0.0):
        self._chunks = list(chunks)
        self.status = status
        self.headers = headers or {}
        self._delay = delay
        self.read_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, amt=-1):
        self.read_calls += 1
        if self._delay:
            time.sleep(self._delay)
        if self._chunks:
            chunk = self._chunks.pop(0)
            return chunk if amt < 0 else chunk[:amt]
        return b""


class TotalTimeoutTest(unittest.TestCase):
    """M-29: _http_get_range has a total deadline, not just a
    per-read socket timeout."""

    def setUp(self):
        _pin_paths(self)
        self._orig_urlopen = urllib.request.urlopen
        self.addCleanup(setattr, urllib.request, "urlopen",
                        self._orig_urlopen)

    def test_zero_deadline_stops_after_first_chunk(self):
        resp = _FakeResp([b"abc", b"def", b"ghi"],
                         headers={"Content-Length": "9"})
        urllib.request.urlopen = lambda req, timeout=None: resp
        status, data, total, complete = ilink._http_get_range(
            "https://cdn.example/slow", total_timeout=0)
        self.assertFalse(complete)
        self.assertEqual(data, b"abc")

    def test_slow_drip_stops_within_budget(self):
        # 10 chunks, 50ms each: a 150ms budget must stop the read
        # long before the 10th chunk, and report incomplete.
        resp = _FakeResp([b"x" * 100] * 10,
                         headers={"Content-Length": "1000"}, delay=0.05)
        urllib.request.urlopen = lambda req, timeout=None: resp
        _, data, _, complete = ilink._http_get_range(
            "https://cdn.example/drip", total_timeout=0.15)
        self.assertFalse(complete)
        self.assertLess(len(data), 1000)
        self.assertGreater(len(data), 0)

    def test_normal_read_still_completes(self):
        resp = _FakeResp([b"abc", b"def"],
                         headers={"Content-Length": "6"})
        urllib.request.urlopen = lambda req, timeout=None: resp
        status, data, total, complete = ilink._http_get_range(
            "https://cdn.example/small")
        self.assertEqual((status, data, total, complete),
                         (200, b"abcdef", 6, True))


class NoLengthVerificationTest(unittest.TestCase):
    """M-30: without a length header, one clean EOF is not enough to
    call a download complete — a resume probe must confirm it."""

    def setUp(self):
        _pin_paths(self)
        self.plaintext = b"A" * 48  # -> 64-byte ciphertext
        self.ciphertext = ilink._aes_ecb_encrypt(self.plaintext, KEY)
        self.item = {"image_item": {"media": {
            "aes_key": AES_KEY_B64,
            "full_url": "https://fake.weixin.qq.com/x.jpg"}}}
        patcher = mock.patch.object(ilink.time, "sleep", lambda *_a: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _download(self, script):
        calls = {"n": 0}

        def fake_range(url, start=0, timeout=60, limit=None,
                       on_progress=None, total_timeout=None):
            calls["n"] += 1
            return script[calls["n"] - 1]

        with mock.patch.object(ilink, "_http_get_range",
                               side_effect=fake_range):
            with contextlib.redirect_stderr(io.StringIO()):
                return ilink.download_media_item(self.item, 2), calls["n"]

    def test_probe_confirms_completion(self):
        # First read returns the whole body with no length header;
        # the probe (206, empty) confirms nothing more is coming.
        (path, code), n = self._download([
            (200, self.ciphertext, None, True),
            (206, b"", None, True),
        ])
        self.assertEqual(n, 2)
        self.assertIsNone(code)
        self.assertIsNotNone(path)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), self.plaintext)
        os.unlink(path)

    def test_probe_exposes_short_first_read(self):
        # First read was cut short but looked clean; the probe
        # returns the real full body with 200, which replaces it.
        (path, code), n = self._download([
            (200, self.ciphertext[:32], None, True),
            (200, self.ciphertext, None, True),
        ])
        self.assertEqual(n, 2)
        self.assertIsNone(code)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), self.plaintext)
        os.unlink(path)

    def test_probe_shorter_than_held_is_incomplete(self):
        # Every attempt returns a "full" body shorter than what we
        # already hold: inconsistent, never trusted as complete.
        (path, code), _n = self._download([
            (200, self.ciphertext[:32], None, True),
            (200, self.ciphertext[:16], None, True),
            (200, self.ciphertext[:16], None, True),
            (200, self.ciphertext[:16], None, True),
        ])
        self.assertIsNone(path)
        self.assertEqual(code, "incomplete")


class IntegrityFieldTest(unittest.TestCase):
    """M-31: descriptor md5/length fields are checked when present."""

    def setUp(self):
        _pin_paths(self)
        self.plaintext = b"hello world!!!!!"  # one AES block
        self.ciphertext = ilink._aes_ecb_encrypt(self.plaintext, KEY)
        patcher = mock.patch.object(ilink.time, "sleep", lambda *_a: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _item(self, **media_extra):
        media = {"aes_key": AES_KEY_B64,
                 "full_url": "https://fake.weixin.qq.com/x.jpg"}
        media.update(media_extra)
        return {"image_item": {"media": media}}

    def _download(self, item):
        with mock.patch.object(
                ilink, "_http_get_range",
                return_value=(200, self.ciphertext,
                              len(self.ciphertext), True)):
            with contextlib.redirect_stderr(io.StringIO()):
                return ilink.download_media_item(item, 2)

    def test_md5_mismatch_rejected(self):
        path, code = self._download(self._item(md5="0" * 32))
        self.assertIsNone(path)
        self.assertEqual(code, "md5_mismatch")

    def test_md5_of_plaintext_accepted(self):
        md5 = hashlib.md5(self.plaintext).hexdigest()
        path, code = self._download(self._item(md5=md5))
        self.assertIsNone(code)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), self.plaintext)
        os.unlink(path)

    def test_md5_of_ciphertext_accepted(self):
        # The descriptor's md5 semantics are unconfirmed live: it
        # may describe the ciphertext instead of the plaintext.
        md5 = hashlib.md5(self.ciphertext).hexdigest()
        path, code = self._download(self._item(md5=md5))
        self.assertIsNone(code)
        os.unlink(path)

    def test_length_mismatch_rejected(self):
        path, code = self._download(
            self._item(len=str(len(self.plaintext) + 1)))
        self.assertIsNone(path)
        self.assertEqual(code, "length_mismatch")

    def test_no_fields_still_downloads(self):
        path, code = self._download(self._item())
        self.assertIsNone(code)
        os.unlink(path)


class BadAesKeyTest(unittest.TestCase):
    """L-17: bad aes_key is a descriptor error, not a download
    attempt, and is reported distinctly."""

    def setUp(self):
        _pin_paths(self)

    def test_illegal_base64_rejected(self):
        with self.assertRaises(ValueError):
            ilink._parse_aes_key("AB*C")
        with self.assertRaises(ValueError):
            ilink._parse_aes_key("not base64!!!")

    def test_download_reports_bad_key_without_fetching(self):
        calls = []

        def boom(url, **kwargs):
            calls.append(url)
            raise AssertionError("no fetch for a bad key")

        item = {"image_item": {"media": {
            "aes_key": "!!!not-base64!!!",
            "full_url": "https://fake.weixin.qq.com/x.jpg"}}}
        with mock.patch.object(ilink, "_http_get_range", side_effect=boom):
            with contextlib.redirect_stderr(io.StringIO()):
                result = ilink.download_media_item(item, 2)
        self.assertEqual(result, (None, "bad_aes_key"))
        self.assertEqual(calls, [])

    def test_short_key_reports_bad_key(self):
        short_b64 = base64.b64encode(b"12345").decode("ascii")
        item = {"image_item": {"media": {
            "aes_key": short_b64,
            "full_url": "https://fake.weixin.qq.com/x.jpg"}}}
        with contextlib.redirect_stderr(io.StringIO()):
            result = ilink.download_media_item(item, 2)
        self.assertEqual(result, (None, "bad_aes_key"))


class FetchDiagnosticsTest(unittest.TestCase):
    """M-32: _fetch_media_file overwrites media_error with the
    specific code from each pass, and accepts the new tuple return
    (plus legacy bare paths)."""

    def setUp(self):
        _pin_paths(self)
        self.batch_path = os.path.join(STATE_DIR, "ilink-pending.json")

    def _write_batch(self, entries):
        with open(self.batch_path, "w") as f:
            json.dump({"msgs": entries}, f)

    def _read_entry(self):
        with open(self.batch_path) as f:
            return json.load(f)["msgs"][0]

    def _entry(self, **overrides):
        entry = {"from_user_id": "u1", "context_token": "ctx-1",
                 "kind": "image", "message_id": 4242,
                 "media_status": "pending",
                 "media_item": {"image_item": {"media": {
                     "aes_key": AES_KEY_B64,
                     "full_url": "https://fake.weixin.qq.com/x.jpg"}}},
                 "media_type": 2}
        entry.update(overrides)
        return entry

    def test_error_code_overwrites_each_pass(self):
        orig = ilink.download_media_item
        ilink.download_media_item = lambda *a, **k: (None, "no_aes_key")
        self.addCleanup(setattr, ilink, "download_media_item", orig)
        self._write_batch([self._entry()])
        with contextlib.redirect_stdout(io.StringIO()):
            ilink._fetch_media_file(self.batch_path)
        entry = self._read_entry()
        self.assertEqual(entry["media_status"], "retry_wait")
        self.assertEqual(entry["media_error"], "no_aes_key")
        # Next pass fails differently: the old code must not win.
        entry["media_next_retry_at"] = int(time.time()) - 1
        self._write_batch([entry])
        ilink.download_media_item = lambda *a, **k: (None, "too_large")
        with contextlib.redirect_stdout(io.StringIO()):
            ilink._fetch_media_file(self.batch_path)
        entry = self._read_entry()
        self.assertEqual(entry["media_error"], "too_large")
        self.assertEqual(entry["media_attempts"], 2)

    def test_exception_text_kept_as_diagnosis(self):
        def fail(*a, **k):
            raise RuntimeError("cdn timeout")

        orig = ilink.download_media_item
        ilink.download_media_item = fail
        self.addCleanup(setattr, ilink, "download_media_item", orig)
        self._write_batch([self._entry()])
        with contextlib.redirect_stdout(io.StringIO()):
            ilink._fetch_media_file(self.batch_path)
        self.assertIn("cdn timeout", self._read_entry()["media_error"])

    def test_tuple_success_marks_ready(self):
        orig = ilink.download_media_item
        ilink.download_media_item = lambda *a, **k: ("/tmp/media/x.jpg", None)
        self.addCleanup(setattr, ilink, "download_media_item", orig)
        self._write_batch([self._entry()])
        with contextlib.redirect_stdout(io.StringIO()):
            result = ilink._fetch_media_file(self.batch_path)
        self.assertEqual(result, (1, 0, 0))
        self.assertEqual(self._read_entry()["media_status"], "ready")

    def test_legacy_bare_path_still_works(self):
        # Older mocks/callers return a bare path string, not a
        # tuple: _fetch_media_file must not break on them.
        orig = ilink.download_media_item
        ilink.download_media_item = lambda *a, **k: "/tmp/media/x.jpg"
        self.addCleanup(setattr, ilink, "download_media_item", orig)
        self._write_batch([self._entry()])
        with contextlib.redirect_stdout(io.StringIO()):
            result = ilink._fetch_media_file(self.batch_path)
        self.assertEqual(result, (1, 0, 0))
        self.assertEqual(self._read_entry()["media_status"], "ready")


class FetchMediaLockTest(unittest.TestCase):
    """M-33: fetch-media holds an inter-process flock for the whole
    batch patch, so daemon and hook cannot interleave two writes."""

    def setUp(self):
        _pin_paths(self)
        self.batch_path = os.path.join(STATE_DIR, "ilink-pending.json")
        with open(self.batch_path, "w") as f:
            json.dump({"msgs": [{"from_user_id": "u1", "kind": "text",
                                 "message_id": 1, "text": "hi"}]}, f)

    def test_lock_file_created_next_to_batch(self):
        with contextlib.redirect_stdout(io.StringIO()):
            ilink._fetch_media_file(self.batch_path)
        self.assertTrue(os.path.exists(
            os.path.join(STATE_DIR, "ilink-fetch-media.lock")))

    def test_second_fetcher_blocks_until_first_releases(self):
        done = threading.Event()

        def run_fetch():
            with contextlib.redirect_stdout(io.StringIO()):
                ilink._fetch_media_file(self.batch_path)
            done.set()

        with ilink._fetch_media_lock(self.batch_path):
            worker = threading.Thread(target=run_fetch, daemon=True)
            worker.start()
            time.sleep(0.4)
            # The worker must still be waiting on the flock.
            self.assertFalse(done.is_set(),
                             "fetch ran while another holder owned the lock")
        worker.join(timeout=5)
        self.assertTrue(done.is_set())


class H10DropThenIgnoreTest(unittest.TestCase):
    """H-10, end to end over a real socket: first response cut, then
    the server ignores Range and re-sends the full body with 200,
    with the cap squeezed between full and held+full."""

    def setUp(self):
        _pin_paths(self)
        self.plaintext = os.urandom(100_000)
        self.ciphertext = ilink._aes_ecb_encrypt(self.plaintext, KEY)
        self.cut = int(len(self.ciphertext) * 0.4)
        patcher = mock.patch.object(ilink.time, "sleep", lambda *_a: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_legal_file_survives_squeezed_cap(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                if not hasattr(self.server, "n"):
                    self.server.n = 0
                self.server.n += 1
                if self.server.n == 1:
                    self.send_response(200)
                    self.send_header("Content-Length",
                                     str(len(outer.ciphertext)))
                    self.end_headers()
                    self.wfile.write(outer.ciphertext[:outer.cut])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(1)
                    self.connection.close()
                    return
                # Later requests ignore Range entirely: full body, 200.
                self.send_response(200)
                self.send_header("Content-Length",
                                 str(len(outer.ciphertext)))
                self.end_headers()
                self.wfile.write(outer.ciphertext)
                self.wfile.flush()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/c2c/download"
            item = {"image_item": {"media": {
                "aes_key": AES_KEY_B64, "full_url": url}}}
            old_cap = ilink.MEDIA_MAX_BYTES
            # Full body fits (1.2x), held + full does not (1.6x).
            ilink.MEDIA_MAX_BYTES = int(len(self.ciphertext) * 1.2)
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    path, code = ilink.download_media_item(item, 2)
            finally:
                ilink.MEDIA_MAX_BYTES = old_cap
        finally:
            server.shutdown()
            server.server_close()
        self.assertIsNone(code)
        self.assertIsNotNone(path)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), self.plaintext)
        os.unlink(path)
        # L-19: no half-written temp file left behind.
        leftovers = [n for n in os.listdir(ilink.MEDIA_DIR)
                     if ".tmp-" in n]
        self.assertEqual(leftovers, [])


class PruneBatchRefsTest(unittest.TestCase):
    """M-34 / L-19 / L-24: prune exemptions, fail-closed cache/batch
    reads, subdir reporting, partial exit code, negative limits."""

    def setUp(self):
        _pin_paths(self)
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        for name in os.listdir(STATE_DIR):
            path = os.path.join(STATE_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        for name in os.listdir(ilink.MEDIA_DIR):
            os.remove(os.path.join(ilink.MEDIA_DIR, name))

    def _write_media(self, name, size, age_days):
        path = os.path.join(ilink.MEDIA_DIR, name)
        with open(path, "wb") as f:
            f.write(b"x" * size)
        old = int(time.time()) - age_days * 86400
        os.utime(path, (old, old))
        return path

    def _run_prune(self, *args, **kwargs):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_prune_media(*args, **kwargs)
        return code, buf.getvalue()

    def test_batch_reference_exempts_from_size_cap(self):
        live = self._write_media("live.jpg", 100, 1)
        self._write_media("other.jpg", 100, 2)
        with open(os.path.join(STATE_DIR, "ilink-pending.json"), "w") as f:
            json.dump({"msgs": [{"message_id": 9, "media_status": "ready",
                                 "media_path": live}]}, f)
        code, out = self._run_prune(max_age_days=365, max_total_bytes=50)
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(live),
                        "a ready file in a landed batch must survive prune")
        self.assertFalse(os.path.exists(
            os.path.join(ilink.MEDIA_DIR, "other.jpg")))

    def test_processing_batch_reference_exempts_too(self):
        live = self._write_media("live2.jpg", 100, 40)
        with open(os.path.join(STATE_DIR, "ilink-processing.json"), "w") as f:
            json.dump({"msgs": [{"message_id": 10, "media_status": "ready",
                                 "media_path": live}]}, f)
        code, out = self._run_prune()
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(live))

    def test_corrupt_quote_cache_aborts_prune(self):
        victim = self._write_media("old.jpg", 10, 40)
        with open(ilink.QUOTE_CACHE_FILE, "w") as f:
            f.write("{broken")
        code, out = self._run_prune()
        self.assertEqual(code, 1)
        self.assertIn("PRUNE_ABORTED", out)
        self.assertTrue(os.path.exists(victim),
                        "fail-closed: nothing deleted on unreadable cache")

    def test_corrupt_batch_aborts_prune(self):
        victim = self._write_media("old.jpg", 10, 40)
        with open(os.path.join(STATE_DIR, "ilink-pending.json"), "w") as f:
            f.write("{broken")
        code, out = self._run_prune()
        self.assertEqual(code, 1)
        self.assertIn("PRUNE_ABORTED", out)
        self.assertTrue(os.path.exists(victim))

    def test_subdir_reported_not_deleted(self):
        sub = os.path.join(ilink.MEDIA_DIR, "sub")
        os.makedirs(sub, exist_ok=True)
        with open(os.path.join(sub, "inner.jpg"), "wb") as f:
            f.write(b"x" * 10)
        self._write_media("old.jpg", 10, 40)
        code, out = self._run_prune()
        self.assertEqual(code, 0)
        self.assertIn("subdirs=1", out)
        self.assertTrue(os.path.exists(os.path.join(sub, "inner.jpg")))
        self.assertFalse(os.path.exists(
            os.path.join(ilink.MEDIA_DIR, "old.jpg")))

    def test_partial_prune_returns_1(self):
        self._write_media("old.jpg", 10, 40)
        with mock.patch("os.remove", side_effect=OSError("perm")):
            code, out = self._run_prune()
        self.assertEqual(code, 1)
        self.assertIn("PRUNE_PARTIAL", out)
        self.assertIn("skipped=1", out)
        self.assertTrue(os.path.exists(
            os.path.join(ilink.MEDIA_DIR, "old.jpg")))

    def test_negative_limits_refused(self):
        code, out = self._run_prune(max_age_days=-1)
        self.assertEqual(code, 2)
        self.assertIn("PRUNE_BAD_ARG", out)
        code, out = self._run_prune(max_total_bytes=-5)
        self.assertEqual(code, 2)
        self.assertIn("PRUNE_BAD_ARG", out)

    def test_negative_cli_limits_exit_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = ilink.main(["ilink.py", "prune-media",
                               "--max-age-days", "-1"])
        self.assertEqual(code, 2)
        with contextlib.redirect_stderr(io.StringIO()):
            code = ilink.main(["ilink.py", "prune-media",
                               "--max-total-mb", "-1"])
        self.assertEqual(code, 2)


class UploadRetryTest(unittest.TestCase):
    """M-35: upload retries transient failures once (same bytes),
    never permanent ones; send-image checks magic; the post-read
    cap re-check catches growth mid-read."""

    def setUp(self):
        _pin_paths(self)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok"}, f)
        self._orig_urlopen = urllib.request.urlopen
        self.addCleanup(setattr, urllib.request, "urlopen",
                        self._orig_urlopen)
        patcher = mock.patch.object(ilink.time, "sleep", lambda *_a: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_upload_resp(self):
        class Resp:
            headers = {"x-encrypted-param": "DLPARAM"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return Resp()

    def test_transient_getuploadurl_retried_once(self):
        calls = {"api": 0}

        def fake_api(*args, **kwargs):
            calls["api"] += 1
            if calls["api"] == 1:
                raise urllib.error.URLError("boom")
            return {"upload_param": "P"}

        urllib.request.urlopen = lambda req, timeout=None: self._fake_upload_resp()
        orig_api = ilink.api
        ilink.api = fake_api
        self.addCleanup(setattr, ilink, "api", orig_api)
        up = ilink._upload_media("u1", b"hello", 4, "tok")
        self.assertEqual(calls["api"], 2)
        self.assertEqual(up["media"]["encrypt_query_param"], "DLPARAM")

    def test_transient_cdn_post_retried_once(self):
        posts = {"n": 0}

        def fake_urlopen(req, timeout=None):
            posts["n"] += 1
            if posts["n"] == 1:
                raise urllib.error.URLError("cdn down")
            return self._fake_upload_resp()

        urllib.request.urlopen = fake_urlopen
        orig_api = ilink.api
        ilink.api = lambda *a, **k: {"upload_param": "P"}
        self.addCleanup(setattr, ilink, "api", orig_api)
        up = ilink._upload_media("u1", b"hello", 4, "tok")
        self.assertEqual(posts["n"], 2)
        self.assertEqual(up["media"]["encrypt_query_param"], "DLPARAM")

    def test_permanent_failure_not_retried(self):
        calls = {"api": 0}

        def fake_api(*args, **kwargs):
            calls["api"] += 1
            return {}

        orig_api = ilink.api
        ilink.api = fake_api
        self.addCleanup(setattr, ilink, "api", orig_api)
        with self.assertRaises(RuntimeError):
            ilink._upload_media("u1", b"hello", 4, "tok")
        self.assertEqual(calls["api"], 1)

    def test_4xx_not_retried(self):
        calls = {"api": 0}

        def fake_api(*args, **kwargs):
            calls["api"] += 1
            raise urllib.error.HTTPError("https://x", 400, "bad", {}, None)

        orig_api = ilink.api
        ilink.api = fake_api
        self.addCleanup(setattr, ilink, "api", orig_api)
        with self.assertRaises(urllib.error.HTTPError):
            ilink._upload_media("u1", b"hello", 4, "tok")
        self.assertEqual(calls["api"], 1)

    def test_send_image_rejects_non_image_bytes(self):
        path = os.path.join(DATA_DIR, "fake.jpg")
        with open(path, "wb") as f:
            f.write(b"not an image at all, just text bytes")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ilink.cmd_send_media("u1", "ctx-1", path, 2)
        self.assertEqual(code, 1)
        self.assertIn("MEDIA_NOT_IMAGE", out.getvalue())

    def test_send_image_accepts_jpeg_magic(self):
        path = os.path.join(DATA_DIR, "pic.jpg")
        with open(path, "wb") as f:
            f.write(b"\xff\xd8\xff\xe0" + b"fake-jpeg-body")
        fake_upload = {"media": {"encrypt_query_param": "x", "aes_key": "eQ==",
                                 "encrypt_type": 1},
                       "cipher_size": 10, "md5": "m", "rawsize": 3}
        orig_api = ilink.api
        ilink.api = mock.Mock(return_value={"code": 0, "message_id": "mid-1"})
        self.addCleanup(setattr, ilink, "api", orig_api)
        with mock.patch.object(ilink, "_upload_media",
                               return_value=fake_upload):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = ilink.cmd_send_media("u1", "ctx-1", path, 2)
        self.assertEqual(code, 0)
        self.assertIn("SEND_OK", out.getvalue())

    def test_grown_file_refused_after_read(self):
        # getsize says 5 bytes (under the squeezed cap) but the file
        # actually holds 20: the post-read len() check must refuse.
        path = os.path.join(DATA_DIR, "grow.bin")
        with open(path, "wb") as f:
            f.write(b"y" * 20)
        old_cap = ilink.MEDIA_MAX_BYTES
        ilink.MEDIA_MAX_BYTES = 10
        try:
            with mock.patch("os.path.getsize", return_value=5):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = ilink.cmd_send_media("u1", "ctx-1", path, 4)
        finally:
            ilink.MEDIA_MAX_BYTES = old_cap
        self.assertEqual(code, 1)
        self.assertIn("MEDIA_TOO_LARGE", out.getvalue())


class RetryAccountingDocTest(unittest.TestCase):
    """L-18: AGENTS.md states the retry accounting (5 passes x 4
    tries) and the wall-clock caveat."""

    def test_agents_documents_passes_x_tries(self):
        agents = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "..", "AGENTS.md")
        with open(agents) as f:
            text = f.read()
        self.assertIn("5 fetch passes", text)
        self.assertIn("wall clock", text)


if __name__ == "__main__":
    unittest.main()
