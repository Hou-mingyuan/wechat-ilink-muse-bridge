#!/usr/bin/env python3
"""Regression tests for deferred media downloads (review 2026-12-10, P1).

The old flow downloaded every voice/image/file/video synchronously
inside _poll_round (up to 4 x 60s per item); the hook's `timeout 120`
killed the round, so the batch never landed and the cursor never
committed — and the next round re-downloaded the same media. The new
flow: poll returns the raw descriptor with media_status "pending",
the batch is landed and committed, then fetch-media downloads and
patches the batch to ready/retry_wait/failed. A failed download keeps
its descriptor and retries on a backoff (round 3); only after
MEDIA_FETCH_MAX_ATTEMPTS passes is the descriptor dropped and the
entry terminally failed. The worker only ever sees an
explicit status, never an ambiguous "no media".

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_media_deferred.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-mediadef-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-mediadef-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
import ilink  # noqa: E402

ilink.BRIDGE = DATA_DIR
ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
ilink.QUOTE_CACHE_FILE = os.path.join(DATA_DIR, "quote_cache.json")
ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(DATA_DIR, "quote_cache.lock")

IMAGE_ITEM = {"type": 2, "image_item": {"media": {
    "aes_key": "AAECAwQFBgcICQoLDA0ODw==",
    "full_url": "https://cdn.example/x.jpg"}}}
VOICE_ITEM = {"type": 3, "voice_item": {
    "text": "hello?", "playtime": 1200,
    "media": {"aes_key": "AAECAwQFBgcICQoLDA0ODw==",
              "full_url": "https://cdn.example/x.silk"}}}
FILE_ITEM = {"type": 4, "file_item": {
    "file_name": "report.pdf",
    "media": {"aes_key": "AAECAwQFBgcICQoLDA0ODw==",
              "full_url": "https://cdn.example/x.pdf"}}}

MEDIA_MSG = {
    "message_id": 4242,
    "message_type": 1,
    "from_user_id": "u1",
    "context_token": "ctx-1",
    "item_list": [IMAGE_ITEM, VOICE_ITEM, FILE_ITEM],
}


def fake_api(*args, **kwargs):
    return {"msgs": [MEDIA_MSG], "get_updates_buf": "BUF-2"}


def pending_entry(**overrides):
    entry = {"from_user_id": "u1", "context_token": "ctx-1",
             "kind": "image", "message_id": 4242,
             "media_status": "pending", "media_item": IMAGE_ITEM,
             "media_type": 2}
    entry.update(overrides)
    return entry


class MediaDeferredTest(unittest.TestCase):
    def setUp(self):
        # Pin the state-dir env per-test: cmd_fetch_media resolves it
        # from the env, and later-imported modules overwrite it.
        os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
        ilink.QUOTE_CACHE_FILE = os.path.join(DATA_DIR, "quote_cache.json")
        ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(DATA_DIR, "quote_cache.lock")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        for name in os.listdir(STATE_DIR):
            path = os.path.join(STATE_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-1"}, f)
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            json.dump({"owner_id": "u1"}, f)
        self._orig_api = ilink.api
        self._orig_dl = ilink.download_media_item
        ilink.api = fake_api
        self.addCleanup(self._restore)

    def _restore(self):
        ilink.api = self._orig_api
        ilink.download_media_item = self._orig_dl

    def write_pending(self, msgs):
        path = os.path.join(STATE_DIR, "ilink-pending.json")
        with open(path, "w") as f:
            json.dump({"msgs": msgs}, f)
        return path

    def read_batch(self, name="ilink-pending.json"):
        with open(os.path.join(STATE_DIR, name)) as f:
            return json.load(f)

    def test_poll_defers_media_download(self):
        calls = []

        def boom(item, t):
            calls.append((item, t))
            raise AssertionError("poll must not download media")

        ilink.download_media_item = boom
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(ilink.cmd_poll(), 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(calls, [])  # nothing downloaded during poll
        self.assertEqual(len(payload["msgs"]), 3)
        by_kind = {e["kind"]: e for e in payload["msgs"]}
        for kind in ("image", "voice", "file"):
            entry = by_kind[kind]
            self.assertEqual(entry["media_status"], "pending")
            self.assertIn("media_item", entry)  # raw descriptor rides along
            self.assertNotIn("media_path", entry)
            self.assertNotIn("media_error", entry)
        self.assertEqual(by_kind["image"]["media_type"], 2)
        self.assertEqual(by_kind["voice"]["media_type"], 3)
        self.assertEqual(by_kind["voice"]["text"], "hello?")
        self.assertEqual(by_kind["file"]["file_name"], "report.pdf")
        # The quote cache keeps an entry for the message (text only);
        # fetch-media patches media_path into it later.
        cache = ilink._load_quote_cache()
        self.assertIn("4242", cache["by_id"])
        self.assertNotIn("media_path", cache["by_id"]["4242"])

    def test_fetch_media_readies_batch_and_patches_quote_cache(self):
        ilink._quote_cache_upsert({"4242": {
            "text": "[图片]", "kind": "image", "from": "user",
            "at": int(time.time())}})
        ilink.download_media_item = lambda item, t, *args, **kwargs: "/tmp/media/x.jpg"
        self.write_pending([pending_entry()])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(ilink.cmd_fetch_media([]), 0)
        self.assertIn("FETCH_MEDIA:ok ready=1 failed=0", buf.getvalue())
        entry = self.read_batch()["msgs"][0]
        self.assertEqual(entry["media_status"], "ready")
        self.assertEqual(entry["media_path"], "/tmp/media/x.jpg")
        self.assertNotIn("media_item", entry)  # descriptor dropped
        cache = ilink._load_quote_cache()
        self.assertEqual(cache["by_id"]["4242"]["media_path"],
                         "/tmp/media/x.jpg")

    def test_fetch_media_first_failure_is_retry_wait(self):
        # A failed download keeps its descriptor for a later retry
        # (review 2026-12-10, round 3): the old code popped media_item
        # before downloading, so a transient CDN outage permanently
        # lost the download.
        def fail(item, t, *args, **kwargs):
            raise RuntimeError("cdn timeout")

        ilink.download_media_item = fail
        self.write_pending([pending_entry()])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(ilink.cmd_fetch_media([]), 0)
        self.assertIn("FETCH_MEDIA:ok ready=0 failed=0 retrying=1",
                      buf.getvalue())
        entry = self.read_batch()["msgs"][0]
        self.assertEqual(entry["media_status"], "retry_wait")
        self.assertIn("cdn timeout", entry["media_error"])
        self.assertEqual(entry["media_attempts"], 1)
        self.assertGreater(entry["media_next_retry_at"], int(time.time()))
        self.assertNotIn("media_path", entry)
        self.assertIn("media_item", entry)  # descriptor retained

    def test_fetch_media_skips_retry_wait_not_due(self):
        calls = []

        def fail(item, t, *args, **kwargs):
            calls.append(1)
            raise RuntimeError("cdn timeout")

        ilink.download_media_item = fail
        self.write_pending([pending_entry()])
        with contextlib.redirect_stdout(io.StringIO()):
            ilink.cmd_fetch_media([])
        self.assertEqual(len(calls), 1)
        # Backoff has not elapsed: a second pass must not re-download.
        with contextlib.redirect_stdout(io.StringIO()):
            ilink.cmd_fetch_media([])
        self.assertEqual(len(calls), 1)
        entry = self.read_batch()["msgs"][0]
        self.assertEqual(entry["media_status"], "retry_wait")
        self.assertEqual(entry["media_attempts"], 1)

    def test_fetch_media_retries_when_due(self):
        def fail(item, t, *args, **kwargs):
            raise RuntimeError("cdn timeout")

        ilink.download_media_item = fail
        self.write_pending([pending_entry()])
        with contextlib.redirect_stdout(io.StringIO()):
            ilink.cmd_fetch_media([])
        entry = self.read_batch()["msgs"][0]
        self.assertEqual(entry["media_status"], "retry_wait")
        # The network recovered and the backoff elapsed: the retry
        # succeeds on the retained descriptor.
        entry["media_next_retry_at"] = int(time.time()) - 1
        path = os.path.join(STATE_DIR, "ilink-pending.json")
        with open(path, "w") as f:
            json.dump({"msgs": [entry]}, f)
        ilink.download_media_item = lambda item, t, *args, **kwargs: "/tmp/media/x.jpg"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ilink.cmd_fetch_media([]), 0)
        entry = self.read_batch()["msgs"][0]
        self.assertEqual(entry["media_status"], "ready")
        self.assertEqual(entry["media_path"], "/tmp/media/x.jpg")
        self.assertNotIn("media_item", entry)
        self.assertNotIn("media_attempts", entry)

    def test_fetch_media_drops_descriptor_after_max_attempts(self):
        def fail(item, t, *args, **kwargs):
            raise RuntimeError("cdn timeout")

        ilink.download_media_item = fail
        entry = pending_entry(media_status="retry_wait",
                              media_attempts=ilink.MEDIA_FETCH_MAX_ATTEMPTS - 1,
                              media_next_retry_at=int(time.time()) - 1,
                              media_error="cdn timeout")
        self.write_pending([entry])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(ilink.cmd_fetch_media([]), 0)
        self.assertIn("FETCH_MEDIA:ok ready=0 failed=1 retrying=0",
                      buf.getvalue())
        entry = self.read_batch()["msgs"][0]
        self.assertEqual(entry["media_status"], "failed")
        self.assertEqual(entry["media_attempts"],
                         ilink.MEDIA_FETCH_MAX_ATTEMPTS)
        self.assertNotIn("media_item", entry)  # terminal: dropped now

    def test_fetch_media_threads_heartbeat_into_download(self):
        beats = []

        def dl(item, t, on_progress=None):
            if on_progress is not None:
                on_progress()
            return "/tmp/media/x.jpg"

        ilink.download_media_item = dl
        path = self.write_pending([pending_entry()])
        result = ilink._fetch_media_file(
            path, heartbeat=lambda: beats.append(1))
        self.assertEqual(result, (1, 0, 0))
        self.assertGreaterEqual(len(beats), 1)  # via on_progress + per-item

    def test_fetch_media_resolves_processing_when_claimed(self):
        # The worker claimed the batch (mv pending -> processing)
        # before fetch ran: the processing file gets patched, not a
        # resurrected pending file.
        ilink.download_media_item = lambda item, t, *args, **kwargs: "/tmp/media/x.jpg"
        path = os.path.join(STATE_DIR, "ilink-processing.json")
        with open(path, "w") as f:
            json.dump({"msgs": [pending_entry()]}, f)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ilink.cmd_fetch_media([]), 0)
        entry = self.read_batch("ilink-processing.json")["msgs"][0]
        self.assertEqual(entry["media_status"], "ready")
        self.assertFalse(os.path.exists(
            os.path.join(STATE_DIR, "ilink-pending.json")))

    def test_fetch_media_noop_when_nothing_pending(self):
        done = {"from_user_id": "u1", "kind": "text", "message_id": 1,
                "text": "hi"}
        path = self.write_pending([done])
        before = os.stat(path).st_mtime_ns
        self.assertEqual(ilink.cmd_fetch_media([]), 0)
        self.assertEqual(os.stat(path).st_mtime_ns, before)
        self.assertEqual(self.read_batch()["msgs"], [done])

    def test_fetch_media_full_argv_resolves_state_dir(self):
        # Regression: main() passes the FULL argv, so cmd_fetch_media
        # must skip argv[0:2] — an earlier version treated argv[0]
        # (the script path) as the batch file and failed to read it.
        ilink.download_media_item = lambda item, t, *args, **kwargs: "/tmp/media/x.jpg"
        self.write_pending([pending_entry()])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_fetch_media(["ilink.py", "fetch-media"])
        self.assertEqual(code, 0)
        self.assertIn("FETCH_MEDIA:ok ready=1 failed=0", buf.getvalue())
        self.assertEqual(self.read_batch()["msgs"][0]["media_status"],
                         "ready")

    def test_fetch_media_no_batch_is_zero(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(ilink.cmd_fetch_media([]), 0)
        self.assertEqual(buf.getvalue(), "")

    def test_fetch_media_corrupt_batch_untouched(self):
        path = os.path.join(STATE_DIR, "ilink-pending.json")
        with open(path, "w") as f:
            f.write("{broken")
        err = io.StringIO()
        old_stderr = sys.stderr
        sys.stderr = err
        try:
            code = ilink.cmd_fetch_media([])
        finally:
            sys.stderr = old_stderr
        self.assertEqual(code, 1)
        self.assertIn("FETCH_MEDIA_ERROR", err.getvalue())
        with open(path) as f:
            self.assertEqual(f.read(), "{broken")


if __name__ == "__main__":
    unittest.main()
