#!/usr/bin/env python3
"""Regression tests for the fourth-round review (2026-12-15), update
mechanism module: H-11, H-12, M-36..M-41, L-03 (update/rollback part).

Covers: atomic backup/swap via _atomic_write (H-11) + target mode
preserved across update and rollback (L-03); update-offer-check
(H-12); sha256 last-match + case-insensitive label (M-36); compare
unavailable -> direct AGENTS.md diff / contract-unknown warning in
the success message (M-37); BRIDGE preservation fail-closed +
old/new values printed (M-38); update manifest + hash-verified
rollback + AGENTS.md.new archiving + offer clearing + backup
pruning (M-39); prerelease version comparison, rate-limit
distinction and version-check caching (M-40); tag whitelist (M-41).

All values below are fake fixtures (fake owner ids, fake tags,
fake release bodies). Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_fix4_update.py
"""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-fix4-update-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

OLD_ILINK = 'VERSION = "1.2.0"\nprint("old")\n'
NEW_ILINK = 'VERSION = "1.3.0"\nprint("new")\n'
OLD_SH = "#!/usr/bin/env bash\necho old\n"
NEW_SH = "#!/usr/bin/env bash\necho new\n"

RAW = {"ilink.py": NEW_ILINK, "watch": NEW_SH, "warm": NEW_SH,
       "agents": "# new contract\n"}
COMPARE = {"files": [{"filename": "ilink.py"}]}
RELEASE_NOTES = {"body": None}
# version-check fake: {"mode": "ok"|"down"|"rate", "tag": "vX.Y.Z"}
URL_MODE = {"mode": "ok", "tag": "v1.3.0"}
REAL_URL_OPEN = urllib.request.urlopen


def fake_get_json(url):
    if "compare" in url:
        return COMPARE
    if "/releases/tags/" in url:
        if RELEASE_NOTES.get("body") is None:
            digest = hashlib.sha256(
                (RAW["ilink.py"] or "").encode("utf-8")).hexdigest()
            return {"body": f"ilink.py sha256: {digest}"}
        return RELEASE_NOTES
    raise AssertionError(f"unexpected json url: {url}")


def fake_get_json_compare_down(url):
    if "compare" in url:
        return None
    return fake_get_json(url)


def fake_get_text(url):
    if url.endswith("/ilink.py"):
        return RAW["ilink.py"]
    if url.endswith("examples/muse-hook/ilink-watch.sh"):
        return RAW["watch"]
    if url.endswith("examples/muse-hook/ilink-warm-wait.sh"):
        return RAW["warm"]
    if url.endswith("/AGENTS.md"):
        return RAW["agents"]
    raise AssertionError(f"unexpected text url: {url}")


class FakeResp:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_urlopen(req, timeout=None):
    mode = URL_MODE["mode"]
    if mode == "down":
        raise OSError("network down")
    if mode == "rate":
        raise urllib.error.HTTPError(
            "https://api.github.com/repos/x/releases/latest",
            403, "Forbidden", {"Retry-After": "120"}, io.BytesIO(b""))
    return FakeResp({
        "tag_name": URL_MODE["tag"],
        "body": "fake release notes",
        "html_url": f"https://example.com/releases/{URL_MODE['tag']}",
    })


def _run(fn, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*args, **kwargs)
    return code, buf.getvalue()


class Fix4UpdateTest(unittest.TestCase):
    def setUp(self):
        ilink.BRIDGE = DATA_DIR
        ilink.VERSION = "1.2.0"
        ilink.UPDATE_OFFER_FILE = os.path.join(DATA_DIR, "update_offer.json")
        ilink.UPDATE_MANIFEST_FILE = os.path.join(DATA_DIR,
                                                  "update_manifest.json")
        ilink.VERSION_CHECK_CACHE_FILE = os.path.join(
            DATA_DIR, "version_check_cache.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        self.script = os.path.join(DATA_DIR, "ilink.py")
        with open(self.script, "w") as f:
            f.write(OLD_ILINK)
        self.hook_dir = os.path.join(DATA_DIR, "hooks")
        os.makedirs(self.hook_dir, exist_ok=True)
        for name in ("ilink-watch.sh", "ilink-warm-wait.sh"):
            with open(os.path.join(self.hook_dir, name), "w") as f:
                f.write(OLD_SH)
        self._real_json = ilink._github_get_json
        self._real_text = ilink._github_get_text
        ilink._github_get_json = fake_get_json
        ilink._github_get_text = fake_get_text
        urllib.request.urlopen = fake_urlopen
        RAW["ilink.py"] = NEW_ILINK
        RAW["watch"] = NEW_SH
        RAW["warm"] = NEW_SH
        RAW["agents"] = "# new contract\n"
        COMPARE["files"] = [{"filename": "ilink.py"}]
        RELEASE_NOTES["body"] = None
        URL_MODE.update({"mode": "ok", "tag": "v1.3.0"})

    def tearDown(self):
        ilink._github_get_json = self._real_json
        ilink._github_get_text = self._real_text
        urllib.request.urlopen = REAL_URL_OPEN

    def read(self, path):
        with open(path) as f:
            return f.read()

    def run_update(self, tag, **kwargs):
        return _run(ilink.cmd_update_to, tag, **kwargs)

    def run_rollback(self, **kwargs):
        return _run(ilink.cmd_rollback, **kwargs)

    # -- H-11: atomic backup/swap -------------------------------------
    def test_backup_overwrites_atomically_and_keeps_mode(self):
        # A pre-existing backup for the same tag must be replaced
        # atomically (never truncated in place): after the update it
        # holds the pre-update content, not the sentinel, and no
        # *.tmp-update-* / *.tmp-* leftovers remain.
        with open(self.script + ".bak-v1.3.0", "w") as f:
            f.write("SENTINEL\n")
        os.chmod(self.script, 0o755)
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OK:v1.3.0", out)
        self.assertEqual(self.read(self.script + ".bak-v1.3.0"), OLD_ILINK)
        self.assertEqual(self.read(self.script), NEW_ILINK)
        leftovers = [n for n in os.listdir(DATA_DIR)
                     if ".tmp-update-" in n or n.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        self.assertEqual(os.stat(self.script).st_mode & 0o777, 0o755)
        self.assertEqual(
            os.stat(self.script + ".bak-v1.3.0").st_mode & 0o777, 0o755)

    def test_rollback_restores_mode(self):
        # L-03 (update part): rollback must not turn an executable
        # ilink.py back into 0644 via the backup replace.
        with open(self.script + ".bak-v1.0.0", "w") as f:
            f.write("x = 2\n")
        os.chmod(self.script, 0o755)
        code, out = self.run_rollback(script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("ROLLBACK_OK", out)
        self.assertEqual(self.read(self.script), "x = 2\n")
        self.assertEqual(os.stat(self.script).st_mode & 0o777, 0o755)

    # -- H-12: update-offer-check --------------------------------------
    def _write_offer(self, tag="v1.3.0", owners=("owner-1",),
                     offered_at=None):
        with open(ilink.UPDATE_OFFER_FILE, "w") as f:
            json.dump({"tag": tag, "owners": list(owners),
                       "offered_at": (int(time.time()) if offered_at is None
                                      else offered_at)}, f)

    def test_offer_check_valid(self):
        self._write_offer()
        code, out = _run(ilink.cmd_update_offer_check, "owner-1")
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OFFER_OK:v1.3.0", out)
        self.assertTrue(os.path.exists(ilink.UPDATE_OFFER_FILE))

    def test_offer_check_valid_without_owner_arg(self):
        self._write_offer()
        code, out = _run(ilink.cmd_update_offer_check)
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OFFER_OK:v1.3.0", out)

    def test_offer_check_expired_clears_marker(self):
        self._write_offer(offered_at=int(time.time()) - 90000)
        code, out = _run(ilink.cmd_update_offer_check, "owner-1")
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_OFFER:expired:v1.3.0", out)
        self.assertFalse(os.path.exists(ilink.UPDATE_OFFER_FILE))

    def test_offer_check_owner_mismatch_keeps_marker(self):
        self._write_offer()
        code, out = _run(ilink.cmd_update_offer_check, "owner-2")
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_OFFER:owner_mismatch", out)
        self.assertTrue(os.path.exists(ilink.UPDATE_OFFER_FILE))

    def test_offer_check_missing(self):
        code, out = _run(ilink.cmd_update_offer_check, "owner-1")
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_OFFER:none", out)

    def test_offer_check_corrupt_clears_marker(self):
        with open(ilink.UPDATE_OFFER_FILE, "w") as f:
            f.write("{not json")
        code, out = _run(ilink.cmd_update_offer_check, "owner-1")
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_OFFER:corrupt", out)
        self.assertFalse(os.path.exists(ilink.UPDATE_OFFER_FILE))

    def test_offer_check_bad_tag_clears_marker(self):
        self._write_offer(tag="latest")
        code, out = _run(ilink.cmd_update_offer_check, "owner-1")
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_OFFER:bad_tag", out)
        self.assertFalse(os.path.exists(ilink.UPDATE_OFFER_FILE))

    # -- M-36: sha256 last match + case-insensitive label ---------------
    def test_sha256_last_match_wins(self):
        old_body = RELEASE_NOTES["body"]
        RELEASE_NOTES["body"] = (
            "ilink.py sha256: " + "0" * 64 + "\n"
            "changelog quotes the old hash above\n"
            "ilink.py sha256: " + hashlib.sha256(
                NEW_ILINK.encode("utf-8")).hexdigest() + "\n")
        try:
            code, out = self.run_update("v1.3.0", script_path=self.script)
        finally:
            RELEASE_NOTES["body"] = old_body
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OK:v1.3.0", out)
        self.assertEqual(self.read(self.script), NEW_ILINK)

    def test_sha256_label_case_insensitive(self):
        old_body = RELEASE_NOTES["body"]
        digest = hashlib.sha256(NEW_ILINK.encode("utf-8")).hexdigest()
        RELEASE_NOTES["body"] = f"ILINK.PY SHA256: {digest}\n"
        try:
            code, out = self.run_update("v1.3.0", script_path=self.script)
        finally:
            RELEASE_NOTES["body"] = old_body
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OK:v1.3.0", out)

    # -- #29: release fetch failure is not hash_missing --------------
    def test_update_release_fetch_failure_reports_distinct_error(self):
        # #29: the reporter hit hash_missing, but the notes did publish
        # a hash — the release-metadata fetch itself had failed
        # (_github_get_json returns None on any failure). A failed
        # fetch must say so, and must not touch the installed file.
        def fake_json_release_down(url):
            if "/releases/tags/" in url:
                return None
            return fake_get_json(url)
        ilink._github_get_json = fake_json_release_down
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify:release_fetch_failed", out)
        self.assertNotIn("hash_missing", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)
        self.assertFalse(os.path.exists(self.script + ".bak-v1.3.0"))

    def test_update_notes_without_hash_still_reports_hash_missing(self):
        # The fetch succeeded but the notes carry no ilink.py hash:
        # still hash_missing (the mandatory check since round 3).
        old_body = RELEASE_NOTES["body"]
        RELEASE_NOTES["body"] = "Release 1.3.0\n\nNo hash line here.\n"
        try:
            code, out = self.run_update("v1.3.0", script_path=self.script)
        finally:
            RELEASE_NOTES["body"] = old_body
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify:hash_missing", out)
        self.assertNotIn("release_fetch_failed", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)
        self.assertFalse(os.path.exists(self.script + ".bak-v1.3.0"))

    # -- M-37: compare unavailable -> direct AGENTS.md diff ------------
    def test_compare_down_contract_changed(self):
        ilink._github_get_json = fake_get_json_compare_down
        with open(os.path.join(DATA_DIR, "AGENTS.md"), "w") as f:
            f.write("# old contract\n")
        code, out = self.run_update("v1.3.0", script_path=self.script,
                                    hook_dir=self.hook_dir)
        self.assertEqual(code, 0)
        self.assertIn("CONTRACT:AGENTS.md.new", out)
        self.assertNotIn("WARNING:contract-unknown", out)
        self.assertEqual(
            self.read(os.path.join(DATA_DIR, "AGENTS.md.new")),
            "# new contract\n")

    def test_compare_down_contract_unchanged(self):
        ilink._github_get_json = fake_get_json_compare_down
        with open(os.path.join(DATA_DIR, "AGENTS.md"), "w") as f:
            f.write("# new contract\n")
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("CONTRACT:unchanged", out)
        self.assertNotIn("WARNING:contract-unknown", out)
        self.assertFalse(
            os.path.exists(os.path.join(DATA_DIR, "AGENTS.md.new")))

    def test_compare_down_contract_fetch_fails_warns_in_success(self):
        ilink._github_get_json = fake_get_json_compare_down

        def text_no_agents(url):
            if url.endswith("/AGENTS.md"):
                return None
            return fake_get_text(url)
        ilink._github_get_text = text_no_agents
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OK:v1.3.0", out)
        self.assertIn("CONTRACT:unknown", out)
        self.assertIn("WARNING:contract-unknown", out)

    # -- M-38: BRIDGE preservation fail-closed --------------------------
    OLD_WITH_OVERRIDE = ('VERSION = "1.2.0"\n'
                         'BRIDGE = os.path.expanduser("~/my-bridge")\n'
                         'print("old")\n')
    NEW_WITH_DEFAULT = ('VERSION = "1.3.0"\n'
                        'BRIDGE = os.path.expanduser("~/repo-default")\n'
                        'print("new")\n')

    def test_bridge_missing_in_release_fails_closed(self):
        with open(self.script, "w") as f:
            f.write(self.OLD_WITH_OVERRIDE)
        RAW["ilink.py"] = 'VERSION = "1.3.0"\nprint("new")\n'
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify:bridge_missing_in_release", out)
        self.assertEqual(self.read(self.script), self.OLD_WITH_OVERRIDE)

    def test_bridge_multi_assign_last_wins(self):
        old = ('VERSION = "1.2.0"\n'
               'BRIDGE = os.path.expanduser("~/first-bridge")\n'
               'BRIDGE = os.path.expanduser("~/second-bridge")\n'
               'print("old")\n')
        with open(self.script, "w") as f:
            f.write(old)
        RAW["ilink.py"] = self.NEW_WITH_DEFAULT
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("PRESERVED:BRIDGE", out)
        final = self.read(self.script)
        self.assertIn("~/second-bridge", final)
        self.assertNotIn("~/first-bridge", final)
        self.assertNotIn("~/repo-default", final)

    def test_bridge_new_annassign_is_replaced(self):
        with open(self.script, "w") as f:
            f.write(self.OLD_WITH_OVERRIDE)
        RAW["ilink.py"] = (
            'VERSION = "1.3.0"\n'
            'BRIDGE: str = os.path.expanduser("~/repo-default")\n'
            'print("new")\n')
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("PRESERVED:BRIDGE", out)
        final = self.read(self.script)
        self.assertIn("~/my-bridge", final)
        self.assertNotIn("BRIDGE: str", final)

    def test_bridge_old_new_values_printed(self):
        with open(self.script, "w") as f:
            f.write(self.OLD_WITH_OVERRIDE)
        RAW["ilink.py"] = self.NEW_WITH_DEFAULT
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("BRIDGE_OLD:", out)
        self.assertIn("BRIDGE_NEW:", out)
        self.assertIn("~/my-bridge", out)

    # -- M-39: manifest + verified rollback + pruning -------------------
    def test_update_writes_manifest(self):
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        with open(ilink.UPDATE_MANIFEST_FILE) as f:
            manifest = json.load(f)
        self.assertEqual(manifest["tag"], "v1.3.0")
        self.assertEqual(len(manifest["files"]), 1)
        entry = manifest["files"][0]
        self.assertEqual(entry["kind"], "ilink.py")
        self.assertEqual(entry["target"], self.script)
        self.assertEqual(entry["backup"], self.script + ".bak-v1.3.0")
        self.assertEqual(
            entry["sha256"],
            hashlib.sha256(OLD_ILINK.encode("utf-8")).hexdigest())

    def test_rollback_verifies_manifest_hash(self):
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertEqual(self.read(self.script), NEW_ILINK)
        # Tamper with the backup after the manifest was written.
        with open(self.script + ".bak-v1.3.0", "w") as f:
            f.write("x = 999\n")
        code, out = self.run_rollback(script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("ROLLBACK_FAILED:verify:hash_mismatch", out)
        self.assertEqual(self.read(self.script), NEW_ILINK)

    def test_rollback_with_manifest_restores(self):
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        code, out = self.run_rollback(script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("ROLLBACK_OK", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)

    def test_rollback_archives_agents_new_and_clears_offer(self):
        with open(self.script + ".bak-v1.0.0", "w") as f:
            f.write("x = 2\n")
        with open(os.path.join(DATA_DIR, "AGENTS.md.new"), "w") as f:
            f.write("# new contract\n")
        self._write_offer()
        code, out = self.run_rollback(script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("ROLLBACK_OK", out)
        self.assertIn("CONTRACT:AGENTS.md.new:archived", out)
        self.assertIn("UPDATE_OFFER:cleared", out)
        self.assertFalse(
            os.path.exists(os.path.join(DATA_DIR, "AGENTS.md.new")))
        archived = [n for n in os.listdir(DATA_DIR)
                    if n.startswith("AGENTS.md.new.pre-rollback-")]
        self.assertEqual(len(archived), 1)
        self.assertFalse(os.path.exists(ilink.UPDATE_OFFER_FILE))

    def test_update_prunes_old_backups(self):
        now = int(time.time())
        for i in range(1, 13):
            path = self.script + f".bak-v0.{i}"
            with open(path, "w") as f:
                f.write("x = 0\n")
            os.utime(path, (now - 1000 + i, now - 1000 + i))
        code, out = self.run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        backups = sorted(n for n in os.listdir(DATA_DIR)
                         if n.startswith("ilink.py.bak-"))
        self.assertEqual(len(backups), 10)
        self.assertIn("ilink.py.bak-v1.3.0", backups)
        self.assertNotIn("ilink.py.bak-v0.1", backups)
        self.assertIn("PRUNED_BACKUPS:ilink.py:3", out)

    def test_rollback_prunes_old_backups(self):
        now = int(time.time())
        for i in range(1, 13):
            path = self.script + f".bak-v0.{i}"
            with open(path, "w") as f:
                f.write(f"x = {i}\n")
            os.utime(path, (now - 1000 + i, now - 1000 + i))
        newest = self.script + ".bak-v0.12"
        with open(ilink.UPDATE_MANIFEST_FILE, "w") as f:
            json.dump({"tag": "v0.12", "created_at": now, "files": [{
                "kind": "ilink.py", "target": self.script,
                "backup": newest,
                "sha256": hashlib.sha256(b"x = 12\n").hexdigest()}]}, f)
        code, out = self.run_rollback(script_path=self.script)
        self.assertEqual(code, 0)
        self.assertEqual(self.read(self.script), "x = 12\n")
        backups = sorted(n for n in os.listdir(DATA_DIR)
                         if n.startswith("ilink.py.bak-"))
        self.assertEqual(len(backups), 10)
        self.assertIn("ilink.py.bak-v0.12", backups)
        self.assertNotIn("ilink.py.bak-v0.1", backups)

    # -- M-40: prerelease comparison, rate limit, cache -----------------
    def test_prerelease_comparison(self):
        self.assertEqual(
            ilink._compare_versions("1.4.0-rc1", "1.4.0"), -1)
        self.assertEqual(
            ilink._compare_versions("1.3.2-beta", "1.3.2"), -1)
        self.assertEqual(
            ilink._compare_versions("1.4.0", "1.4.0-rc1"), 1)
        self.assertEqual(
            ilink._compare_versions("1.4.0-rc1", "1.4.0-rc2"), -1)
        # Semver rule: alphanumeric identifiers compare lexically
        # as wholes, so "rc2" > "rc10" (no numeric-suffix splitting).
        self.assertEqual(
            ilink._compare_versions("1.4.0-rc2", "1.4.0-rc10"), 1)
        # Numeric identifiers compare numerically, and sort before
        # alphanumeric ones: "1.4.0-1" < "1.4.0-2" < "1.4.0-alpha".
        self.assertEqual(
            ilink._compare_versions("1.4.0-1", "1.4.0-2"), -1)
        self.assertEqual(
            ilink._compare_versions("1.4.0-2", "1.4.0-alpha"), -1)
        self.assertEqual(
            ilink._compare_versions("1.4.0-alpha", "1.4.0-beta"), -1)
        self.assertEqual(
            ilink._compare_versions("1.2.3.4", "1.2.3"), 1)
        self.assertEqual(ilink._compare_versions("1.2", "1.2.0"), 0)
        self.assertEqual(ilink._compare_versions("1.10.0", "1.9.9"), 1)

    def test_fetch_latest_release_statuses(self):
        rel, status, retry_after = ilink._fetch_latest_release()
        self.assertEqual(status, "ok")
        self.assertEqual(rel["tag_name"], "v1.3.0")
        self.assertIsNone(retry_after)
        URL_MODE["mode"] = "rate"
        rel, status, retry_after = ilink._fetch_latest_release()
        self.assertEqual((rel, status, retry_after),
                         (None, "rate_limited", "120"))
        URL_MODE["mode"] = "down"
        rel, status, retry_after = ilink._fetch_latest_release()
        self.assertEqual((rel, status, retry_after),
                         (None, "network_error", None))

    def test_version_check_uses_cache_when_fetch_fails(self):
        code, out = _run(ilink.cmd_version_check)
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_AVAILABLE:v1.3.0", out)
        with open(ilink.VERSION_CHECK_CACHE_FILE) as f:
            cached = json.load(f)
        self.assertEqual(cached["tag"], "v1.3.0")
        URL_MODE["mode"] = "down"
        code, out = _run(ilink.cmd_version_check)
        self.assertEqual(code, 0)
        self.assertIn("VERSION_CHECK_FAILED:network_error", out)
        self.assertIn("VERSION_CHECK_CACHED:v1.3.0", out)
        self.assertIn("UPDATE_AVAILABLE:v1.3.0", out)

    def test_version_check_rate_limited_with_cache(self):
        code, out = _run(ilink.cmd_version_check)
        self.assertEqual(code, 0)
        URL_MODE["mode"] = "rate"
        code, out = _run(ilink.cmd_version_check)
        self.assertEqual(code, 0)
        self.assertIn("VERSION_CHECK_FAILED:rate_limited", out)
        self.assertIn("RATE_LIMIT_RETRY_AFTER:120", out)
        self.assertIn("VERSION_CHECK_CACHED:v1.3.0", out)

    def test_version_check_fails_without_cache(self):
        URL_MODE["mode"] = "down"
        code, out = _run(ilink.cmd_version_check)
        self.assertEqual(code, 1)
        self.assertIn("VERSION_CHECK_FAILED:network_error", out)
        self.assertNotIn("VERSION_CHECK_CACHED", out)

    # -- M-41: tag whitelist --------------------------------------------
    def test_bad_tags_rejected(self):
        for bad in ("v1.3", "1.3.0.4", "v1.3.0%", "latest", "", "v",
                    "v1.3.0/1", "v1.3.0?x", "v 1.3.0", "v1.3.0;rm",
                    "1.3.x", "v1.3.0-"):
            code, out = self.run_update(bad, script_path=self.script)
            self.assertEqual(code, 1, bad)
            self.assertIn("UPDATE_FAILED:bad_tag", out, bad)
            self.assertEqual(self.read(self.script), OLD_ILINK, bad)

    def test_prerelease_tag_installs(self):
        RAW["ilink.py"] = 'VERSION = "1.3.0-beta.1"\nprint("new")\n'
        code, out = self.run_update("1.3.0-beta.1", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OK:v1.3.0-beta.1", out)
        self.assertEqual(self.read(self.script),
                         'VERSION = "1.3.0-beta.1"\nprint("new")\n')


if __name__ == "__main__":
    unittest.main()
