#!/usr/bin/env python3
"""Regression tests for issue #21: api() must not follow redirects.

urllib's default opener follows 301/302/303/307/308 and keeps the
Authorization header across hosts (and allows https -> http
downgrade). api() always carries the bot_token, so a 302 from a
compromised or misconfigured ilinkai server to a third-party host
would leak the token. api() now uses an opener that refuses every
redirect: the call fails with HTTPError and no second request is
ever issued.

These tests run a real local HTTP server pair so the behaviour is
checked end to end (a mocked urlopen would not prove the redirect
never leaves the process).

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_api_no_redirect.py
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-apiredirect-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

ilink.BRIDGE = DATA_DIR


class _Recorder:
    """Collects (method, path, headers) for every request a server sees."""

    def __init__(self):
        self.hits = []

    def record(self, handler):
        self.hits.append((handler.command, handler.path,
                          dict(handler.headers.items())))


def _make_handler(recorder, responder):
    """Build a request handler.

    responder(handler) returns (status, headers, body) or None for
    the default 200 JSON reply.
    """

    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            recorder.record(self)
            result = responder(self)
            if result is None:
                body = json.dumps({"code": 0, "ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            status, headers, body = result
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _handle
        do_POST = _handle

        def log_message(self, *args):
            pass

    return Handler


def _serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


class ApiNoRedirectTest(unittest.TestCase):
    def setUp(self):
        self._orig_base = ilink.BASE_URL
        self.evil_rec = _Recorder()
        self.api_rec = _Recorder()
        self.cfg = {}
        self.evil_srv = _serve(_make_handler(self.evil_rec, lambda h: None))
        self.evil_url = (
            f"http://127.0.0.1:{self.evil_srv.server_address[1]}/collect")
        self.api_srv = _serve(
            _make_handler(self.api_rec, self._api_responder))
        ilink.BASE_URL = (
            f"http://127.0.0.1:{self.api_srv.server_address[1]}")

    def _api_responder(self, handler):
        return self.cfg.get("response")

    def tearDown(self):
        ilink.BASE_URL = self._orig_base
        self.api_srv.shutdown()
        self.api_srv.server_close()
        self.evil_srv.shutdown()
        self.evil_srv.server_close()

    def _call_api(self):
        return ilink.api("POST", "ilink/bot/getupdates", {"x": 1},
                         token="tok-test", timeout=5)

    def test_redirect_to_foreign_host_is_refused(self):
        self.cfg["response"] = (302, {"Location": self.evil_url}, b"")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._call_api()
        self.assertEqual(cm.exception.code, 302)
        # The token went to the API host only; the foreign host was
        # never contacted at all.
        self.assertEqual(len(self.evil_rec.hits), 0)
        self.assertEqual(len(self.api_rec.hits), 1)
        self.assertEqual(self.api_rec.hits[0][2].get("Authorization"),
                         "Bearer tok-test")

    def test_redirect_to_same_host_is_refused(self):
        self.cfg["response"] = (
            302, {"Location": "/other-path"}, b"")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._call_api()
        self.assertEqual(cm.exception.code, 302)
        self.assertEqual(len(self.api_rec.hits), 1)
        self.assertEqual(self.api_rec.hits[0][1],
                         "/ilink/bot/getupdates")

    def test_307_redirect_is_refused(self):
        # 307/308 would otherwise resend the POST body (and the
        # token) to the new URL; they must fail the same way.
        self.cfg["response"] = (307, {"Location": self.evil_url}, b"")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._call_api()
        self.assertEqual(cm.exception.code, 307)
        self.assertEqual(len(self.evil_rec.hits), 0)

    def test_normal_200_still_works(self):
        self.assertEqual(self._call_api(), {"code": 0, "ok": True})
        self.assertEqual(len(self.api_rec.hits), 1)
        self.assertEqual(self.api_rec.hits[0][2].get("Authorization"),
                         "Bearer tok-test")

    def test_handler_refuses_any_redirect_directly(self):
        handler = ilink._NoRedirectHandler()
        req = urllib.request.Request("https://ilinkai.weixin.qq.com/x")
        # Cross-host redirect.
        self.assertIsNone(handler.redirect_request(
            req, None, 302, "Found", {}, "http://evil.example/collect"))
        # https -> http downgrade to the same host.
        self.assertIsNone(handler.redirect_request(
            req, None, 301, "Moved", {}, "http://ilinkai.weixin.qq.com/x"))


if __name__ == "__main__":
    unittest.main()
