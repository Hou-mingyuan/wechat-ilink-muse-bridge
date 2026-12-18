#!/usr/bin/env python3
"""Regression test: the login QR image is written 0600 (review
2026-12-10, boundary item). A QR code IS a login credential —
scanning it logs in as the bot — so it must never sit on disk
world-readable.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_qrcode_perm.py
"""
import base64
import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-qrcode-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

ilink.BRIDGE = DATA_DIR


class QrcodePermTest(unittest.TestCase):
    def setUp(self):
        ilink.BRIDGE = DATA_DIR
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)

    def test_qrcode_written_0600(self):
        png = base64.b64encode(b"fake-png-bytes").decode("ascii")
        # _print_qrcode prints QR_IMAGE/QR_CODE lines by design;
        # swallow them so the suite output stays clean (L-29).
        with contextlib.redirect_stdout(io.StringIO()):
            ilink._print_qrcode({"qrcode": "test-code",
                                 "qrcode_img_content":
                                     f"data:image/png;base64,{png}"})
        path = os.path.join(DATA_DIR, "qrcode.png")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"fake-png-bytes")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_qrcode_tightens_preexisting_file(self):
        path = os.path.join(DATA_DIR, "qrcode.png")
        with open(path, "wb") as f:
            f.write(b"old")
        os.chmod(path, 0o644)
        png = base64.b64encode(b"new-bytes").decode("ascii")
        with contextlib.redirect_stdout(io.StringIO()):
            ilink._print_qrcode({"qrcode": "test-code",
                                 "qrcode_img_content":
                                     f"data:image/png;base64,{png}"})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
