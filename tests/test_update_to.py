#!/usr/bin/env python3
"""Tests for self-update (ilink.py update-to).

update-to installs a RELEASE tag: ilink.py always; hook scripts when
--hook-dir is given and the release changed them; AGENTS.md is never
applied — a changed contract is downloaded to AGENTS.md.new for manual
sync. Two phases: download + verify everything first, then swap
everything (backups kept as .bak-<tag>). Any verification failure
replaces nothing.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_update_to.py
"""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-update-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

OLD_ILINK = 'VERSION = "1.2.0"\nprint("old")\n'
NEW_ILINK = 'VERSION = "1.3.0"\nprint("new")\n'
OLD_SH = "#!/usr/bin/env bash\necho old\n"
NEW_SH = "#!/usr/bin/env bash\necho new\n"

RAW = {"ilink.py": NEW_ILINK, "watch": NEW_SH, "warm": NEW_SH,
       "dispatch": NEW_SH, "keeper": NEW_SH, "watchdog": NEW_SH,
       "agents": "# new contract\n"}
COMPARE = {"files": [{"filename": "ilink.py"}]}
# L12: release notes body used by the sha256 check. Default is None,
# meaning the fake release publishes the hash of whatever the fake
# server serves (like a real release cut with the AGENTS.md publisher
# note). A test that wants the no-hash / wrong-hash path sets
# RELEASE_NOTES["body"] explicitly and restores it after.
RELEASE_NOTES = {"body": None}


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


def fake_get_text(url):
    if url.endswith("/ilink.py"):
        return RAW["ilink.py"]
    if url.endswith("examples/muse-hook/ilink-watch.sh"):
        return RAW["watch"]
    if url.endswith("examples/muse-hook/ilink-warm-wait.sh"):
        return RAW["warm"]
    if url.endswith("examples/muse-hook/ilink-dispatch.sh"):
        return RAW["dispatch"]
    if url.endswith("examples/muse-hook/ilink-keeper.sh"):
        return RAW["keeper"]
    if url.endswith("examples/muse-hook/ilink-pending-watchdog.sh"):
        return RAW["watchdog"]
    if url.endswith("/AGENTS.md"):
        return RAW["agents"]
    raise AssertionError(f"unexpected text url: {url}")


def run_update(tag, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ilink.cmd_update_to(tag, **kwargs)
    return code, buf.getvalue()


class UpdateToTest(unittest.TestCase):
    def setUp(self):
        ilink.BRIDGE = DATA_DIR
        ilink.VERSION = "1.2.0"
        ilink.UPDATE_OFFER_FILE = os.path.join(DATA_DIR, "update_offer.json")
        ilink.UPDATE_MANIFEST_FILE = os.path.join(DATA_DIR,
                                                  "update_manifest.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        self.script = os.path.join(DATA_DIR, "ilink.py")
        with open(self.script, "w") as f:
            f.write(OLD_ILINK)
        self.hook_dir = os.path.join(DATA_DIR, "hooks")
        os.makedirs(self.hook_dir, exist_ok=True)
        with open(os.path.join(self.hook_dir, "ilink-watch.sh"), "w") as f:
            f.write(OLD_SH)
        with open(os.path.join(self.hook_dir, "ilink-warm-wait.sh"), "w") as f:
            f.write(OLD_SH)
        self._real_json = ilink._github_get_json
        self._real_text = ilink._github_get_text
        ilink._github_get_json = fake_get_json
        ilink._github_get_text = fake_get_text
        RAW["ilink.py"] = NEW_ILINK
        RAW["watch"] = NEW_SH
        RAW["warm"] = NEW_SH
        RAW["dispatch"] = NEW_SH
        RAW["keeper"] = NEW_SH
        RAW["watchdog"] = NEW_SH
        RAW["agents"] = "# new contract\n"
        COMPARE["files"] = [{"filename": "ilink.py"}]

    def tearDown(self):
        ilink._github_get_json = self._real_json
        ilink._github_get_text = self._real_text

    def read(self, path):
        with open(path) as f:
            return f.read()

    def test_swap_restore_failure_reports_incomplete(self):
        # Post-swap verification fails AND the restore of the backup
        # fails too: the output must say ROLLBACK_INCOMPLETE, never
        # ROLLED_BACK (review 2026-12-10, P2 — the old code swallowed
        # the restore error with `except OSError: pass`).
        real_replace = os.replace
        calls = {"n": 0}
        orig_verify = ilink._verify_python_source

        def flaky_verify(src):
            calls["n"] += 1
            if calls["n"] >= 2:
                return "boom"
            return orig_verify(src)

        def flaky_replace(src, dst):
            # Fail only the restore itself (src IS the backup file):
            # phase 2 now writes the backup via _atomic_write, whose
            # tmp name is "<backup>.tmp-<pid>-<tid>" — matching on
            # ".bak-" would also break the backup write itself
            # (review 2026-12-15 fix4, H-11).
            if src.endswith(".bak-v1.3.0"):
                raise OSError("disk gone")
            return real_replace(src, dst)

        ilink._verify_python_source = flaky_verify
        try:
            with mock.patch.object(os, "replace",
                                   side_effect=flaky_replace):
                code, out = run_update("v1.3.0", script_path=self.script)
        finally:
            ilink._verify_python_source = orig_verify
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:swap", out)
        self.assertIn("ROLLBACK_INCOMPLETE", out)
        self.assertNotIn("ROLLED_BACK", out)

    def test_ilink_only_update(self):
        with open(ilink.UPDATE_OFFER_FILE, "w") as f:
            json.dump({"tag": "v1.3.0", "owners": ["o1"],
                       "offered_at": 1}, f)
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OK:v1.3.0", out)
        self.assertIn("UPDATED:ilink.py", out)
        self.assertEqual(self.read(self.script), NEW_ILINK)
        self.assertEqual(self.read(self.script + ".bak-v1.3.0"), OLD_ILINK)
        self.assertFalse(os.path.exists(ilink.UPDATE_OFFER_FILE))

    def test_up_to_date(self):
        code, out = run_update("v1.2.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("UP_TO_DATE", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)

    def test_older_refused(self):
        code, out = run_update("v1.1.0", script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:not_newer", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)

    def test_bad_tag(self):
        code, out = run_update("a/b", script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:bad_tag", out)

    def test_verify_failure_replaces_nothing(self):
        RAW["ilink.py"] = "def broken(:\n"
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)
        self.assertFalse(os.path.exists(self.script + ".bak-v1.3.0"))

    def test_missing_hash_refuses_update(self):
        # The sha256 check is mandatory since round 3: a release
        # without a published hash refuses to install, replacing
        # nothing (the old code only warned and installed unverified).
        old_body = RELEASE_NOTES["body"]
        RELEASE_NOTES["body"] = ""
        try:
            code, out = run_update("v1.3.0", script_path=self.script)
        finally:
            RELEASE_NOTES["body"] = old_body
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify:hash_missing", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)
        self.assertFalse(os.path.exists(self.script + ".bak-v1.3.0"))

    def test_wrong_hash_refuses_update(self):
        old_body = RELEASE_NOTES["body"]
        RELEASE_NOTES["body"] = "ilink.py sha256: " + "0" * 64
        try:
            code, out = run_update("v1.3.0", script_path=self.script)
        finally:
            RELEASE_NOTES["body"] = old_body
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify:hash_mismatch", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)
        self.assertFalse(os.path.exists(self.script + ".bak-v1.3.0"))

    def test_version_mismatch_refused(self):
        RAW["ilink.py"] = 'VERSION = "9.9.9"\nprint("x")\n'
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify:version_mismatch", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)

    def test_download_failure(self):
        RAW["ilink.py"] = None
        real_text = ilink._github_get_text

        def none_text(url):
            if url.endswith("/ilink.py"):
                return None
            return real_text(url)
        ilink._github_get_text = none_text
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:download", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)

    def test_hook_scripts_updated(self):
        COMPARE["files"] = [{"filename": "ilink.py"},
                            {"filename": "examples/muse-hook/ilink-watch.sh"},
                            {"filename": "examples/muse-hook/ilink-warm-wait.sh"}]
        code, out = run_update("v1.3.0", script_path=self.script,
                               hook_dir=self.hook_dir)
        self.assertEqual(code, 0)
        self.assertIn("UPDATED:ilink-watch.sh", out)
        self.assertIn("UPDATED:ilink-warm-wait.sh", out)
        self.assertEqual(
            self.read(os.path.join(self.hook_dir, "ilink-watch.sh")), NEW_SH)
        self.assertEqual(
            self.read(os.path.join(self.hook_dir, "ilink-watch.sh.bak-v1.3.0")),
            OLD_SH)

    def test_hook_script_verify_failure_replaces_nothing(self):
        COMPARE["files"] = [{"filename": "ilink.py"},
                            {"filename": "examples/muse-hook/ilink-watch.sh"}]
        RAW["watch"] = "if [\n"
        code, out = run_update("v1.3.0", script_path=self.script,
                               hook_dir=self.hook_dir)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify", out)
        # Two-phase: the good ilink.py is NOT swapped either.
        self.assertEqual(self.read(self.script), OLD_ILINK)
        self.assertEqual(
            self.read(os.path.join(self.hook_dir, "ilink-watch.sh")), OLD_SH)

    def test_dispatcher_scripts_updated(self):
        # 2026-12-16: the dispatcher, keeper and pending-watchdog
        # scripts joined HOOK_SCRIPT_FILES, so update-to replaces
        # them like watch/warm-wait when the release changed them
        # (backups kept as .bak-<tag>, same as the other scripts).
        COMPARE["files"] = [
            {"filename": "ilink.py"},
            {"filename": "examples/muse-hook/ilink-dispatch.sh"},
            {"filename": "examples/muse-hook/ilink-keeper.sh"},
            {"filename": "examples/muse-hook/ilink-pending-watchdog.sh"}]
        for name in ("ilink-dispatch.sh", "ilink-keeper.sh",
                     "ilink-pending-watchdog.sh"):
            with open(os.path.join(self.hook_dir, name), "w") as f:
                f.write(OLD_SH)
        code, out = run_update("v1.3.0", script_path=self.script,
                               hook_dir=self.hook_dir)
        self.assertEqual(code, 0)
        for name in ("ilink-dispatch.sh", "ilink-keeper.sh",
                     "ilink-pending-watchdog.sh"):
            self.assertIn(f"UPDATED:{name}", out)
            self.assertEqual(
                self.read(os.path.join(self.hook_dir, name)), NEW_SH)
            self.assertEqual(
                self.read(os.path.join(self.hook_dir,
                                       name + ".bak-v1.3.0")),
                OLD_SH)

    def test_dispatcher_script_missing_skipped(self):
        # A deployed hook dir without the dispatcher script yet (an
        # old deployment, pre-dispatcher): the missing script is
        # skipped with a note and the rest still update.
        COMPARE["files"] = [{"filename": "ilink.py"},
                            {"filename": "examples/muse-hook/ilink-dispatch.sh"},
                            {"filename": "examples/muse-hook/ilink-watch.sh"}]
        code, out = run_update("v1.3.0", script_path=self.script,
                               hook_dir=self.hook_dir)
        self.assertEqual(code, 0)
        self.assertIn("SKIPPED:ilink-dispatch.sh:missing", out)
        self.assertIn("UPDATED:ilink-watch.sh", out)
        self.assertEqual(self.read(self.script), NEW_ILINK)

    def test_dispatcher_script_verify_failure_replaces_nothing(self):
        COMPARE["files"] = [{"filename": "ilink.py"},
                            {"filename": "examples/muse-hook/ilink-dispatch.sh"}]
        with open(os.path.join(self.hook_dir, "ilink-dispatch.sh"),
                  "w") as f:
            f.write(OLD_SH)
        RAW["dispatch"] = "if [\n"
        code, out = run_update("v1.3.0", script_path=self.script,
                               hook_dir=self.hook_dir)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify", out)
        # Two-phase: the good ilink.py is NOT swapped either.
        self.assertEqual(self.read(self.script), OLD_ILINK)
        self.assertEqual(
            self.read(os.path.join(self.hook_dir, "ilink-dispatch.sh")),
            OLD_SH)

    def test_contract_downloaded_not_applied(self):
        COMPARE["files"] = [{"filename": "ilink.py"},
                            {"filename": "AGENTS.md"}]
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("CONTRACT:AGENTS.md.new", out)
        self.assertEqual(
            self.read(os.path.join(DATA_DIR, "AGENTS.md.new")),
            "# new contract\n")

    def test_compare_unavailable(self):
        # Only the compare endpoint is down: the release notes (and
        # their sha256) still come through, so the update proceeds.
        # But the contract status is now UNKNOWN, not silently
        # skipped: the direct AGENTS.md diff cannot run either
        # (there is no local AGENTS.md next to the temp script), so
        # the success message must carry the contract-unknown
        # warning (review 2026-12-15, M-37 — the old expectation
        # "update proceeds, only COMPARE:unavailable is printed"
        # is replaced by this).
        def fake_json_compare_down(url):
            if "compare" in url:
                return None
            return fake_get_json(url)

        ilink._github_get_json = fake_json_compare_down
        code, out = run_update("v1.3.0", script_path=self.script,
                               hook_dir=self.hook_dir)
        self.assertEqual(code, 0)
        self.assertIn("UPDATED:ilink.py", out)
        self.assertIn("COMPARE:unavailable", out)
        self.assertIn("SKIPPED:hook-scripts:compare-unavailable", out)
        self.assertIn("CONTRACT:unknown", out)
        self.assertIn("WARNING:contract-unknown", out)
        self.assertEqual(
            self.read(os.path.join(self.hook_dir, "ilink-watch.sh")), OLD_SH)

    def test_no_hook_dir_skips_changed_scripts(self):
        COMPARE["files"] = [{"filename": "ilink.py"},
                            {"filename": "examples/muse-hook/ilink-watch.sh"}]
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("SKIPPED:hook-scripts:no-hook-dir", out)
        self.assertEqual(self.read(self.script), NEW_ILINK)

    def test_swap_failure_rolls_back(self):
        real_replace = os.replace
        calls = {"n": 0}

        def flaky_replace(src, dst):
            # Phase 2 now swaps via _atomic_write (tmp names are
            # "<target>.tmp-<pid>-<tid>", not "<target>.tmp-update-"
            # — review 2026-12-15 fix4, H-11). The first replace is
            # the backup write, the second is the target swap: fail
            # that one so the restore path is exercised.
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("injected swap failure")
            return real_replace(src, dst)
        os.replace = flaky_replace
        try:
            code, out = run_update("v1.3.0", script_path=self.script)
        finally:
            os.replace = real_replace
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:swap", out)
        self.assertIn("ROLLED_BACK", out)
        self.assertEqual(self.read(self.script), OLD_ILINK)

    # BRIDGE preservation (v1.3.2): a deployment's local BRIDGE
    # override must survive update-to; the release file always
    # carries the repo default.
    REPO_DEFAULT_BRIDGE = (
        'BRIDGE = os.environ.get(\n'
        '    "ILINK_DATA_DIR",\n'
        '    os.path.join(os.path.dirname(os.path.abspath(__file__)), '
        '"data"),\n'
        ')\n')
    OLD_WITH_OVERRIDE = ('VERSION = "1.2.0"\n'
                         'BRIDGE = os.path.expanduser("~/my-bridge")\n'
                         'print("old")\n')
    NEW_WITH_DEFAULT = ('VERSION = "1.3.0"\n' + REPO_DEFAULT_BRIDGE
                        + 'print("new")\n')
    EXPECTED_PRESERVED = ('VERSION = "1.3.0"\n'
                          'BRIDGE = os.path.expanduser("~/my-bridge")\n'
                          'print("new")\n')

    def test_bridge_override_preserved(self):
        with open(self.script, "w") as f:
            f.write(self.OLD_WITH_OVERRIDE)
        RAW["ilink.py"] = self.NEW_WITH_DEFAULT
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertIn("UPDATE_OK:v1.3.0", out)
        self.assertIn("PRESERVED:BRIDGE", out)
        self.assertEqual(self.read(self.script), self.EXPECTED_PRESERVED)
        # The backup keeps the pre-update file, override included.
        self.assertEqual(self.read(self.script + ".bak-v1.3.0"),
                         self.OLD_WITH_OVERRIDE)

    def test_bridge_identical_no_preserve(self):
        old = ('VERSION = "1.2.0"\n' + self.REPO_DEFAULT_BRIDGE
               + 'print("old")\n')
        with open(self.script, "w") as f:
            f.write(old)
        RAW["ilink.py"] = self.NEW_WITH_DEFAULT
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertNotIn("PRESERVED:BRIDGE", out)
        self.assertEqual(self.read(self.script), self.NEW_WITH_DEFAULT)

    def test_bridge_override_preserved_with_hash(self):
        # The published hash is checked on the pristine download,
        # before the override is spliced in.
        digest = hashlib.sha256(
            self.NEW_WITH_DEFAULT.encode("utf-8")).hexdigest()
        old_body = RELEASE_NOTES["body"]
        RELEASE_NOTES["body"] = f"ilink.py sha256: {digest}"
        try:
            with open(self.script, "w") as f:
                f.write(self.OLD_WITH_OVERRIDE)
            RAW["ilink.py"] = self.NEW_WITH_DEFAULT
            code, out = run_update("v1.3.0", script_path=self.script)
        finally:
            RELEASE_NOTES["body"] = old_body
        self.assertEqual(code, 0)
        self.assertIn("PRESERVED:BRIDGE", out)
        self.assertEqual(self.read(self.script), self.EXPECTED_PRESERVED)

    def test_bridge_unparseable_old_file_no_preserve(self):
        # The old file textually assigns BRIDGE but does not parse,
        # so the override cannot be extracted safely: fail closed
        # (review 2026-12-15, M-38) instead of silently installing
        # the repo default over an unknown override. The old
        # expectation ("install as-is") is replaced by this.
        with open(self.script, "w") as f:
            f.write('BRIDGE = os.path.expanduser("~/x")\ndef broken(:\n')
        RAW["ilink.py"] = self.NEW_WITH_DEFAULT
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 1)
        self.assertIn("UPDATE_FAILED:verify:bridge_unparseable", out)
        self.assertEqual(
            self.read(self.script),
            'BRIDGE = os.path.expanduser("~/x")\ndef broken(:\n')

    def test_bridge_unparseable_old_file_without_bridge_installs(self):
        # No BRIDGE assignment at all in the unparseable old file:
        # nothing to preserve, install proceeds as before.
        with open(self.script, "w") as f:
            f.write('X = 1\ndef broken(:\n')
        RAW["ilink.py"] = self.NEW_WITH_DEFAULT
        code, out = run_update("v1.3.0", script_path=self.script)
        self.assertEqual(code, 0)
        self.assertNotIn("PRESERVED:BRIDGE", out)
        self.assertEqual(self.read(self.script), self.NEW_WITH_DEFAULT)


if __name__ == "__main__":
    unittest.main()
