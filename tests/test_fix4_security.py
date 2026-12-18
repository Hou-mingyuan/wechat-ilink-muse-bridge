#!/usr/bin/env python3
"""Regression tests for the fix4 security module (review 2026-12-15).

Covers H-13, M-01, M-02, M-03, M-04, M-05, L-01, L-04, L-05, L-20,
L-21, L-23, L-26, L-30. All values below are fake (fake hosts, fake
tokens, fake QR ids) — no real credentials appear in this file.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_fix4_security.py
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-fix4sec-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-fix4sec-state-")
import ilink  # noqa: E402

FAKE_KEY_B64 = base64.b64encode(b"\x00" * 16).decode("ascii")


def _fake_item(full_url, file_name=None):
    media = {"aes_key": FAKE_KEY_B64, "full_url": full_url}
    sub = {"media": media}
    if file_name is not None:
        sub["file_name"] = file_name
    return {"image_item": sub, "file_item": sub}


class ValidateMediaUrlTest(unittest.TestCase):
    def test_allowed_hosts_and_subdomains(self):
        for url in (
            "https://cdn.weixin.qq.com/c2c/download?x=1",
            "https://novac2c.cdn.weixin.qq.com/c2c/download",
            "https://a.b.wx.qq.com/x",
            "https://qpic.cn/x",
            "https://mmbiz.qpic.cn/x",
            "https://weixin.qq.com/x",
        ):
            self.assertTrue(ilink._validate_media_url(url), url)

    def test_rejects_wrong_scheme_and_file_urls(self):
        for url in (
            "http://cdn.weixin.qq.com/x",
            "file:///etc/hostname",
            "file://cdn.weixin.qq.com/etc/hostname",
            "ftp://cdn.weixin.qq.com/x",
            "https://cdn.weixin.qq.com.evil.example/x",
            "https://evil-weixin.qq.com/x",
        ):
            self.assertFalse(ilink._validate_media_url(url), url)

    def test_rejects_userinfo_and_non_443_port(self):
        for url in (
            "https://user:pass@cdn.weixin.qq.com/x",
            "https://cdn.weixin.qq.com@evil.example/x",
            "https://cdn.weixin.qq.com:8443/x",
            "https://cdn.weixin.qq.com:80/x",
        ):
            self.assertFalse(ilink._validate_media_url(url), url)

    def test_rejects_ip_literals_decimal_hex_octal(self):
        for host in ("127.0.0.1", "169.254.169.254", "2130706433",
                     "0x7f000001", "0x7f.0.0.1", "0177.0.0.1",
                     "10.0.0.1", "[::1]"):
            url = f"https://{host}/x"
            self.assertFalse(ilink._validate_media_url(url), url)
        self.assertTrue(ilink._is_ip_literal("0x7f000001"))
        self.assertTrue(ilink._is_ip_literal("0177.0.0.1"))
        self.assertTrue(ilink._is_ip_literal("2130706433"))
        self.assertFalse(ilink._is_ip_literal("cdn.weixin.qq.com"))

    def test_login_redirect_host_is_exact(self):
        # _follow_login_redirect only follows the login host itself,
        # not a subdomain of it.
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req.full_url)

            class Resp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return b'{"status": "confirmed"}'

            return Resp()

        orig = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            out = ilink._follow_login_redirect(
                "https://ilinkai.weixin.qq.com/login/ok")
            self.assertEqual(out, {"status": "confirmed"})
            self.assertEqual(len(seen), 1)
            out = ilink._follow_login_redirect(
                "https://sub.ilinkai.weixin.qq.com/login/ok")
            self.assertEqual(out, {})
            self.assertEqual(len(seen), 1)
            out = ilink._follow_login_redirect("https://evil.example/x")
            self.assertEqual(out, {})
            self.assertEqual(len(seen), 1)
            out = ilink._follow_login_redirect("//evil.example/x")
            self.assertEqual(out, {})
        finally:
            urllib.request.urlopen = orig


class DownloadDisallowedUrlTest(unittest.TestCase):
    def test_file_url_and_internal_ip_refused_without_fetch(self):
        for url in ("file:///etc/hostname",
                    "http://169.254.169.254/latest/meta-data/",
                    "https://example.invalid/x.jpg"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                path, code = ilink.download_media_item(
                    _fake_item(url), 2)
            self.assertIsNone(path)
            self.assertEqual(code, "disallowed_url")
            self.assertIn("disallowed", err.getvalue())


class MediaExtSanitizeTest(unittest.TestCase):
    def setUp(self):
        self._orig_range = ilink._http_get_range
        self.plaintext = b"hello world!!!!!"  # exactly one AES block
        self.ciphertext = ilink._aes_ecb_encrypt(self.plaintext, b"\x00" * 16)
        ilink._http_get_range = lambda url, **kw: (
            200, self.ciphertext, len(self.ciphertext), True)
        self.addCleanup(setattr, ilink, "_http_get_range", self._orig_range)

    def _download_file(self, file_name):
        item = {"file_item": {"media": {
            "aes_key": FAKE_KEY_B64,
            "full_url": "https://cdn.qpic.cn/x"},
            "file_name": file_name}}
        path, code = ilink.download_media_item(item, 4)
        self.assertIsNone(code, code)
        self.assertIsNotNone(path)
        return path

    def test_traversal_extension_falls_back_to_bin(self):
        path = self._download_file("q.../../../evil")
        try:
            self.assertTrue(path.endswith(".bin"), path)
            self.assertEqual(os.path.dirname(path), ilink.MEDIA_DIR)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), self.plaintext)
        finally:
            os.unlink(path)

    def test_slash_extension_falls_back_to_bin(self):
        path = self._download_file("a.b/c")
        try:
            self.assertTrue(path.endswith(".bin"), path)
        finally:
            os.unlink(path)

    def test_plain_extension_kept(self):
        path = self._download_file("report.PDF")
        try:
            self.assertTrue(path.endswith(".PDF"), path)
        finally:
            os.unlink(path)

    def test_collision_re_rolls_instead_of_overwriting(self):
        # Pin the clock and the random suffix so the first candidate
        # name is known, then pre-create it: the download must pick
        # a different name and leave the pre-created file intact.
        with mock.patch.object(ilink.time, "time",
                               return_value=1700000000), \
                mock.patch.object(ilink.secrets, "token_hex",
                                  side_effect=["aaaaaa", "aaaaaa",
                                               "bbbbbb"]):
            # MEDIA_DIR is a module global other test modules
            # re-point; make sure it exists before pre-creating.
            os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
            first = os.path.join(
                ilink.MEDIA_DIR, "1700000000_aaaaaa.bin")
            with open(first, "wb") as f:
                f.write(b"pre-existing")
            try:
                path = self._download_file("x.bin")
                self.assertTrue(path.endswith("_bbbbbb.bin"), path)
                with open(first, "rb") as f:
                    self.assertEqual(f.read(), b"pre-existing")
                with open(path, "rb") as f:
                    self.assertEqual(f.read(), self.plaintext)
            finally:
                os.unlink(first)
                if os.path.exists(path):
                    os.unlink(path)


class AtomicWriteTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fix4sec-atomic-")

    def test_written_file_is_0600_and_no_tmp_left(self):
        target = os.path.join(self.dir, "state.json")
        ilink._atomic_write(target, lambda f: f.write('{"a": 1}'))
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        leftovers = [n for n in os.listdir(self.dir)
                     if ".tmp-" in n]
        self.assertEqual(leftovers, [])

    def test_failed_write_unlinks_tmp(self):
        target = os.path.join(self.dir, "state.json")
        with open(target, "w") as f:
            f.write('{"old": 1}')

        def boom(f):
            f.write("partial")
            raise OSError("disk full (fake)")

        with self.assertRaises(OSError):
            ilink._atomic_write(target, boom)
        leftovers = [n for n in os.listdir(self.dir)
                     if ".tmp-" in n]
        self.assertEqual(leftovers, [])
        with open(target) as f:
            self.assertEqual(f.read(), '{"old": 1}')

    def test_symlink_tmp_is_not_followed(self):
        target = os.path.join(self.dir, "state.json")
        tmp = (f"{target}.tmp-{os.getpid()}-"
               f"{threading.get_ident()}")
        victim = os.path.join(self.dir, "victim.txt")
        with open(victim, "w") as f:
            f.write("victim")
        os.symlink(victim, tmp)
        try:
            with self.assertRaises(FileExistsError):
                ilink._atomic_write(target, lambda f: f.write("x"))
            with open(victim) as f:
                self.assertEqual(f.read(), "victim")
            self.assertFalse(os.path.exists(target))
        finally:
            os.unlink(tmp)

    def test_tighten_dir(self):
        d = os.path.join(self.dir, "wide")
        os.makedirs(d, mode=0o755)
        os.chmod(d, 0o755)
        ilink._tighten_dir(d)
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)


class GithubCapsTest(unittest.TestCase):
    class ChunkResp:
        def __init__(self, payload):
            self._payload = payload
            self._off = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, amt=-1):
            if self._off >= len(self._payload):
                return b""
            chunk = self._payload[self._off:self._off + amt]
            self._off += len(chunk)
            return chunk

    def _run_with_body(self, fn, body):
        orig = urllib.request.urlopen
        urllib.request.urlopen = lambda req, timeout=None: self.ChunkResp(body)
        try:
            return fn("https://example.invalid/x")
        finally:
            urllib.request.urlopen = orig

    def test_text_under_limit_ok_over_limit_none(self):
        self.assertEqual(
            self._run_with_body(ilink._github_get_text, b"hello"),
            "hello")
        big = b"x" * (ilink._GITHUB_MAX_TEXT_BYTES + 1)
        self.assertIsNone(self._run_with_body(ilink._github_get_text, big))

    def test_json_under_limit_ok_over_limit_none(self):
        small = json.dumps({"tag_name": "v1.3.0"}).encode()
        self.assertEqual(
            self._run_with_body(ilink._github_get_json, small),
            {"tag_name": "v1.3.0"})
        big = b" " * (ilink._GITHUB_MAX_JSON_BYTES + 1)
        self.assertIsNone(self._run_with_body(ilink._github_get_json, big))


class ReleaseSha256Test(unittest.TestCase):
    def test_hook_and_agents_hashes_parsed(self):
        digest = "ab" * 32
        body = ("ilink.py sha256: " + "cd" * 32 + "\n"
                "ilink-watch.sh sha256: " + digest + "\n"
                "AGENTS.md sha256: " + "12" * 32 + "\n")
        with mock.patch.object(ilink, "_github_get_json",
                               return_value={"body": body}):
            self.assertEqual(
                ilink._release_sha256("v9.9.9", "ilink-watch.sh"), digest)
            self.assertEqual(
                ilink._release_sha256("v9.9.9", "AGENTS.md"), "12" * 32)
            self.assertEqual(
                ilink._release_sha256("v9.9.9", "ilink-warm-wait.sh"),
                None)
            self.assertEqual(
                ilink._release_ilink_sha256("v9.9.9"), "cd" * 32)


class UpdateHookHashTest(unittest.TestCase):
    OLD_ILINK = 'VERSION = "1.2.0"\nprint("old")\n'
    NEW_ILINK = 'VERSION = "1.3.0"\nprint("new")\n'
    OLD_SH = "#!/usr/bin/env bash\necho old\n"
    NEW_SH = "#!/usr/bin/env bash\necho new\n"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fix4sec-update-")
        ilink.BRIDGE = DATA_DIR
        ilink.VERSION = "1.2.0"
        ilink.UPDATE_OFFER_FILE = os.path.join(DATA_DIR, "update_offer.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        self.script = os.path.join(self.dir, "ilink.py")
        with open(self.script, "w") as f:
            f.write(self.OLD_ILINK)
        self.hook_dir = os.path.join(self.dir, "hooks")
        os.makedirs(self.hook_dir, exist_ok=True)
        for name in ("ilink-watch.sh", "ilink-warm-wait.sh"):
            with open(os.path.join(self.hook_dir, name), "w") as f:
                f.write(self.OLD_SH)
        self._real_json = ilink._github_get_json
        self._real_text = ilink._github_get_text
        self.body = {"body": None}

        def fake_get_json(url):
            if "compare" in url:
                return {"files": [{"filename": "ilink.py"},
                                  {"filename": "examples/muse-hook/ilink-watch.sh"}]}
            if "/releases/tags/" in url:
                return self.body
            raise AssertionError(f"unexpected json url: {url}")

        def fake_get_text(url):
            if url.endswith("/ilink.py"):
                return self.NEW_ILINK
            if url.endswith("examples/muse-hook/ilink-watch.sh"):
                return self.NEW_SH
            raise AssertionError(f"unexpected text url: {url}")

        ilink._github_get_json = fake_get_json
        ilink._github_get_text = fake_get_text
        self.addCleanup(self._restore)

    def _restore(self):
        ilink._github_get_json = self._real_json
        ilink._github_get_text = self._real_text

    def _run(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_update_to("v1.3.0", hook_dir=self.hook_dir,
                                       script_path=self.script)
        return code, buf.getvalue()

    def _ilink_digest(self):
        return hashlib.sha256(self.NEW_ILINK.encode()).hexdigest()

    def test_hook_hash_mismatch_refuses_update(self):
        wrong = "00" * 32
        self.body["body"] = (
            f"ilink.py sha256: {self._ilink_digest()}\n"
            f"ilink-watch.sh sha256: {wrong}\n")
        code, out = self._run()
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify:ilink-watch.sh:hash_mismatch",
                      out)
        with open(os.path.join(self.hook_dir, "ilink-watch.sh")) as f:
            self.assertEqual(f.read(), self.OLD_SH)
        with open(self.script) as f:
            self.assertIn("1.2.0", f.read())

    def test_hook_hash_match_installs(self):
        digest = hashlib.sha256(self.NEW_SH.encode()).hexdigest()
        self.body["body"] = (
            f"ilink.py sha256: {self._ilink_digest()}\n"
            f"ilink-watch.sh sha256: {digest}\n")
        code, out = self._run()
        self.assertEqual(code, 0, out)
        with open(os.path.join(self.hook_dir, "ilink-watch.sh")) as f:
            self.assertEqual(f.read(), self.NEW_SH)

    def test_missing_hook_hash_only_warns(self):
        # Releases cut before this check publish just the ilink.py
        # hash; the update still goes through.
        self.body["body"] = f"ilink.py sha256: {self._ilink_digest()}\n"
        code, out = self._run()
        self.assertEqual(code, 0, out)
        with open(os.path.join(self.hook_dir, "ilink-watch.sh")) as f:
            self.assertEqual(f.read(), self.NEW_SH)


class SecretsTest(unittest.TestCase):
    def test_filekey_is_32_hex_from_secrets(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url

            class Resp:
                headers = {"x-encrypted-param": "DLPARAM"}

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return Resp()

        def fake_api(*args, **kwargs):
            return {"upload_param": "P"}

        orig_open = urllib.request.urlopen
        orig_api = ilink.api
        urllib.request.urlopen = fake_urlopen
        ilink.api = fake_api
        try:
            ilink._upload_media("u1", b"hello", 4, "tok")
        finally:
            urllib.request.urlopen = orig_open
            ilink.api = orig_api
        self.assertIn("filekey=", captured["url"])
        filekey = captured["url"].split("filekey=")[1].split("&")[0]
        self.assertRegex(filekey, r"^[0-9a-f]{32}$")

    def test_upload_full_url_non_allowlisted_host_passes(self):
        # Issue #19: the server's upload host varies by deployment,
        # so a non-allowlisted https host must still upload —
        # structural validation only (see _validate_upload_url).
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url

            class Resp:
                headers = {"x-encrypted-param": "DLPARAM"}

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return Resp()

        def fake_api(*args, **kwargs):
            return {"upload_full_url": "https://cdn.example/full"}

        orig_open = urllib.request.urlopen
        orig_api = ilink.api
        urllib.request.urlopen = fake_urlopen
        ilink.api = fake_api
        try:
            up = ilink._upload_media("u1", b"hello", 4, "tok")
        finally:
            urllib.request.urlopen = orig_open
            ilink.api = orig_api
        self.assertEqual(captured["url"], "https://cdn.example/full")
        self.assertEqual(up["media"]["encrypt_query_param"], "DLPARAM")

    def test_upload_full_url_structural_rejects(self):
        # Issue #19: structural checks still apply to the upload URL,
        # and a rejection records only the host — never the signed
        # query string.
        bad_urls = [
            ("http://cdn.example/full?sig=SECRETQUERY", "cdn.example"),
            ("https://127.0.0.1/full", "127.0.0.1"),
            ("https://user@cdn.example/full", "cdn.example"),
            ("https://cdn.example:8443/full", "cdn.example"),
        ]
        for bad, host in bad_urls:
            def fake_api(*args, _bad=bad, **kwargs):
                return {"upload_full_url": _bad}

            orig_api = ilink.api
            ilink.api = fake_api
            try:
                with self.assertRaises(RuntimeError) as cm:
                    ilink._upload_media("u1", b"hello", 4, "tok")
            finally:
                ilink.api = orig_api
            self.assertNotIn("SECRETQUERY", str(cm.exception))
            self.assertIn(host, str(cm.exception))

    def test_validate_upload_url(self):
        self.assertTrue(ilink._validate_upload_url(
            "https://novac2c.cdn.weixin.qq.com/c2c/upload?x=1"))
        self.assertTrue(ilink._validate_upload_url(
            "https://cdn.example/full"))
        self.assertFalse(ilink._validate_upload_url(
            "http://cdn.example/full"))
        self.assertFalse(ilink._validate_upload_url(
            "https://127.0.0.1/full"))
        self.assertFalse(ilink._validate_upload_url(
            "https://user@cdn.example/full"))
        self.assertFalse(ilink._validate_upload_url(
            "https://cdn.example:8443/full"))
        self.assertFalse(ilink._validate_upload_url(
            "file:///etc/passwd"))

    def test_upload_full_url_allowed_hosts_pass(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url

            class Resp:
                headers = {"x-encrypted-param": "DLPARAM"}

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return Resp()

        def fake_api(*args, **kwargs):
            return {"upload_full_url": "https://cdn.qpic.cn/full?x=1"}

        orig_open = urllib.request.urlopen
        orig_api = ilink.api
        urllib.request.urlopen = fake_urlopen
        ilink.api = fake_api
        try:
            up = ilink._upload_media("u1", b"hello", 4, "tok")
        finally:
            urllib.request.urlopen = orig_open
            ilink.api = orig_api
        self.assertEqual(captured["url"],
                         "https://cdn.qpic.cn/full?x=1")
        self.assertEqual(up["media"]["encrypt_query_param"], "DLPARAM")

    def test_client_id_is_32_hex(self):
        seen = {}

        def fake_api(method, path, body=None, token=None, timeout=None):
            seen["client_id"] = body["msg"]["client_id"]
            return {"code": 0, "message_id": "m1"}

        orig_api = ilink.api
        ilink.api = fake_api
        try:
            ilink._send_raw("u1", "ctx", "hi", "tok")
        finally:
            ilink.api = orig_api
        self.assertRegex(seen["client_id"],
                         r"^muse-wechat-[0-9a-f]{32}$")


class BindCorruptOwnerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fix4sec-bind-")
        self.state = tempfile.mkdtemp(prefix="ilink-fix4sec-bind-state-")
        ilink.BRIDGE = self.dir
        os.environ["ILINK_HOOK_STATE_DIR"] = self.state
        with open(os.path.join(self.dir, "session.json"), "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-1"}, f)
        ilink.SESSION_FILE = os.path.join(self.dir, "session.json")
        ilink.CONTACTS_FILE = os.path.join(self.dir, "contacts.json")
        ilink.SEEN_FILE = os.path.join(self.dir, "seen_ids.json")
        self._orig_api = ilink.api
        ilink.api = lambda *a, **k: {"msgs": [], "get_updates_buf": "BUF-1"}
        self.addCleanup(self._restore)

    def _restore(self):
        ilink.api = self._orig_api

    def _run_bind(self, wait_secs=0, force=False):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ilink.cmd_bind(wait_secs, force=force)
        return code, buf.getvalue()

    def test_corrupt_owner_refuses_window(self):
        with open(os.path.join(self.dir, "owner.json"), "w") as f:
            f.write("{not json")
        code, out = self._run_bind()
        self.assertEqual(code, 1)
        self.assertIn("BIND_OWNER_CONFIG_ERROR", out)
        self.assertNotIn("BIND_WAITING", out)

    def test_missing_owner_opens_window(self):
        code, out = self._run_bind()
        self.assertEqual(code, 3)  # BIND_TIMEOUT: window opened, nobody came
        self.assertIn("BIND_WAITING:0", out)

    def test_corrupt_owner_with_force_opens_window(self):
        with open(os.path.join(self.dir, "owner.json"), "w") as f:
            f.write("{not json")
        code, out = self._run_bind(force=True)
        self.assertEqual(code, 3)
        self.assertIn("BIND_WAITING:0", out)

    def test_corrupt_owner_with_live_claim_resumes(self):
        with open(os.path.join(self.dir, "owner.json"), "w") as f:
            f.write("{not json")
        with open(os.path.join(self.dir, "bind_state.json"), "w") as f:
            json.dump({"owner_id": "owner1",
                       "claimed_at": int(time.time()),
                       "welcome_sent": 0,
                       "commit": {"cursor": "BUF-1", "ids": []}}, f)
        with mock.patch.object(ilink, "_deliver_pending_welcome",
                               return_value=0) as resumed:
            code, out = self._run_bind()
        self.assertEqual(code, 0)
        self.assertNotIn("BIND_OWNER_CONFIG_ERROR", out)
        resumed.assert_called_once()


class LoginRedactionTest(unittest.TestCase):
    def test_redirect_prints_host_and_path_only(self):
        self.assertEqual(
            ilink._redact_login_redirect(
                "https://ilinkai.weixin.qq.com/login/cb?token=SECRET&x=1"),
            "ilinkai.weixin.qq.com/login/cb")
        self.assertEqual(
            ilink._redact_login_redirect("redirect/path"),
            "ilinkai.weixin.qq.com/redirect/path")

    def test_qrcode_and_verify_code_are_quoted(self):
        seen = []

        def fake_api(method, path, body=None, token=None, timeout=None):
            seen.append(path)
            return {"status": "canceled"}

        orig_api = ilink.api
        ilink.api = fake_api
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink.cmd_login("QR&X#Y", wait_secs=5)
        finally:
            ilink.api = orig_api
        self.assertEqual(code, 1)
        self.assertTrue(any("qrcode=QR%26X%23Y" in p for p in seen), seen)

    def test_qr_code_desensitized_when_not_a_tty(self):
        data = {"qrcode": "QR-1234567890ABCDEF", "qrcode_img_content": ""}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ilink._print_qrcode(data)
        out = buf.getvalue()
        self.assertIn("QR_CODE:QR-12345", out)
        self.assertNotIn("QR-1234567890ABCDEF", out)


class HealthPollSummaryTest(unittest.TestCase):
    def test_summary_keeps_type_and_time_only(self):
        line = ("[2026-12-15 10:00:00] COMMIT_FAILED: payload kept, "
                "secret message text here")
        out = ilink._poll_log_summary(line)
        self.assertEqual(out, "poll: last error COMMIT_FAILED at 2026-12-15 10:00:00")
        self.assertNotIn("secret", out)

    def test_health_never_prints_poll_log_text(self):
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok", "login_at": int(time.time())}, f)
        with open(os.path.join(DATA_DIR, "poll.log"), "w") as f:
            f.write("[2026-12-15 10:00:00] POLL_ERROR: "
                    "fake-secret-message-text\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ilink.cmd_health(offline=True)
        out = buf.getvalue()
        self.assertNotIn("fake-secret-message-text", out)
        self.assertIn("poll: last error POLL_ERROR at 2026-12-15 10:00:00",
                      out)


@unittest.skipUnless(__import__("shutil").which("bash")
                     and __import__("shutil").which("jq"),
                     "needs bash + jq")
class HookUmaskTest(unittest.TestCase):
    ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")

    def test_scripts_set_umask_077_and_pass_bash_n(self):
        for name in ("ilink-watch.sh", "ilink-warm-wait.sh",
                     "ilink-keeper.sh"):
            path = os.path.join(self.ROOT, "examples", "muse-hook", name)
            with open(path) as f:
                content = f.read()
            self.assertIn("umask 077", content, name)
            r = subprocess.run(["bash", "-n", path],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_warm_marker_lands_0600(self):
        state = tempfile.mkdtemp(prefix="ilink-fix4sec-warm-")
        env = dict(os.environ)
        env.update({"ILINK_HOOK_STATE_DIR": state,
                    "ILINK_WARM_IDLE": "30", "ILINK_WARM_POLL": "1",
                    "ILINK_WARM_TOTAL": "1800"})
        helper = os.path.join(self.ROOT, "examples", "muse-hook",
                              "ilink-warm-wait.sh")
        proc = subprocess.Popen(["bash", helper], env=env,
                                stdout=subprocess.PIPE, text=True)
        try:
            marker = os.path.join(state, "ilink-warm.json")
            for _ in range(50):
                if os.path.exists(marker):
                    break
                time.sleep(0.1)
            self.assertTrue(os.path.exists(marker))
            self.assertEqual(stat.S_IMODE(os.stat(marker).st_mode), 0o600)
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
