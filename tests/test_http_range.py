#!/usr/bin/env python3
"""Regression tests for chunked media reads (review 2026-12-10, P2).

_http_get_range used to r.read() the whole response, then check the
length — a server lying about Content-Length could grow the buffer
past MEDIA_MAX_BYTES before any check ran. Now the body is read in
64KiB chunks and the read aborts with _MediaTooLarge the moment the
accumulated bytes pass the limit; download_media_item treats that as
fatal (no retry) instead of a transient error.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_http_range.py
"""
import json
import os
import sys
import tempfile
import unittest
import urllib.request
from http.client import IncompleteRead

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-httprange-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

ilink.BRIDGE = DATA_DIR


class FakeHeaders(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class FakeResp:
    """Fake urlopen response: yields `chunks` one read() at a time,
    optionally raising IncompleteRead with `partial` afterwards."""

    def __init__(self, chunks, status=200, headers=None, partial=None):
        self._chunks = list(chunks)
        self.status = status
        self.headers = FakeHeaders(headers or {})
        self._partial = partial
        self.read_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, amt=-1):
        self.read_calls += 1
        if self._chunks:
            chunk = self._chunks.pop(0)
            return chunk if amt < 0 else chunk[:amt]
        if self._partial is not None:
            partial, self._partial = self._partial, None
            raise IncompleteRead(partial)
        return b""


class HttpRangeTest(unittest.TestCase):
    def setUp(self):
        self._orig_urlopen = urllib.request.urlopen
        self.addCleanup(setattr, urllib.request, "urlopen",
                        self._orig_urlopen)

    def install(self, resp):
        urllib.request.urlopen = lambda req, timeout=None: resp

    def test_chunked_read_stops_at_limit(self):
        # 10 x 64KiB available, limit 100KiB: the read must abort
        # after the second chunk, not buffer all 640KiB.
        resp = FakeResp([b"x" * 65536] * 10)
        self.install(resp)
        with self.assertRaises(ilink._MediaTooLarge):
            ilink._http_get_range("https://cdn.example/big", limit=100000)
        self.assertEqual(resp.read_calls, 2)

    def test_chunked_read_returns_full_body_under_limit(self):
        resp = FakeResp([b"abc", b"def"], headers={"Content-Length": "6"})
        self.install(resp)
        status, data, total, complete = ilink._http_get_range(
            "https://cdn.example/small")
        self.assertEqual((status, data, total, complete),
                         (200, b"abcdef", 6, True))

    def test_incomplete_read_partial_preserved(self):
        resp = FakeResp([b"abc"], partial=b"def")
        self.install(resp)
        status, data, total, complete = ilink._http_get_range(
            "https://cdn.example/cut")
        self.assertEqual(data, b"abcdef")
        self.assertFalse(complete)

    def test_incomplete_read_partial_over_limit_aborts(self):
        resp = FakeResp([b"x" * 60000], partial=b"y" * 60000)
        self.install(resp)
        with self.assertRaises(ilink._MediaTooLarge):
            ilink._http_get_range("https://cdn.example/cut", limit=100000)

    def test_range_resume_keeps_working(self):
        # 206 with Content-Range: total is the full length.
        resp = FakeResp([b" tail!"], status=206, headers={
            "Content-Range": "bytes 100-105/106"})
        self.install(resp)
        status, data, total, complete = ilink._http_get_range(
            "https://cdn.example/r", start=100)
        self.assertEqual((status, data, total, complete),
                         (206, b" tail!", 106, True))


class DownloadTooLargeTest(unittest.TestCase):
    def test_download_aborts_without_retry_on_too_large(self):
        calls = []

        def boom(url, start=0, timeout=60, limit=None, on_progress=None):
            calls.append((url, start, limit))
            raise ilink._MediaTooLarge("1>0")

        orig = ilink._http_get_range
        ilink._http_get_range = boom
        try:
            item = {"image_item": {"media": {
                "aes_key": "AAECAwQFBgcICQoLDA0ODw==",
                "full_url": "https://cdn.qpic.cn/x.jpg"}}}
            import io
            err = io.StringIO()
            old_stderr = sys.stderr
            sys.stderr = err
            try:
                result, code = ilink.download_media_item(item, 2)
            finally:
                sys.stderr = old_stderr
        finally:
            ilink._http_get_range = orig
        self.assertIsNone(result)
        self.assertEqual(code, "too_large")  # M-32: specific error code
        self.assertEqual(len(calls), 1)  # fatal: no 4-attempt retry
        self.assertEqual(calls[0][2], ilink.MEDIA_MAX_BYTES)
        self.assertIn("MEDIA_ERROR:too large", err.getvalue())


if __name__ == "__main__":
    unittest.main()
