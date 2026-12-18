#!/usr/bin/env python3
"""Regression tests for durable atomic writes (review 2026-12-10, round 3).

_atomic_write used to rely on os.replace alone: a process crash could
not tear the file, but a power loss could leave a landed batch
unwritten on disk while the cursor was already committed — the exact
messages-lost scenario the two-phase commit exists to prevent. Now the
tmp file is flushed + fsynced before the replace, and the parent
directory is fsynced after it.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_atomic_write_fsync.py
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ["ILINK_DATA_DIR"] = tempfile.mkdtemp(prefix="ilink-test-fsync-")
import ilink  # noqa: E402


class AtomicWriteFsyncTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fsync-")

    def test_atomic_write_fsyncs_file_and_dir(self):
        calls = []
        real_fsync = os.fsync

        def recording(fd):
            calls.append(fd)
            return real_fsync(fd)

        target = os.path.join(self.dir, "state.json")
        with mock.patch.object(os, "fsync", side_effect=recording):
            ilink._atomic_write(target, lambda f: f.write('{"a": 1}'))
        # Once for the tmp file, once for the parent directory.
        self.assertGreaterEqual(len(calls), 2)
        with open(target) as f:
            self.assertEqual(f.read(), '{"a": 1}')

    def test_fsync_dir_opens_the_parent_dir(self):
        opened = []
        real_open = os.open

        def recording(path, *args, **kwargs):
            opened.append(path)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=recording):
            ilink._fsync_dir(self.dir)
        self.assertIn(self.dir, opened)

    def test_fsync_dir_tolerates_failures(self):
        # A filesystem without directory fsync must not break writes.
        with mock.patch.object(os, "open", side_effect=OSError("nope")):
            ilink._fsync_dir(self.dir)  # must not raise
        with mock.patch.object(os, "open", return_value=99), \
                mock.patch.object(os, "fsync", side_effect=OSError("nope")), \
                mock.patch.object(os, "close"):
            ilink._fsync_dir(self.dir)  # must not raise


if __name__ == "__main__":
    unittest.main()
