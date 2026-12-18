#!/usr/bin/env python3
"""Tests for ilink.py's append-chatlog + the shared chatlog lock.

Appends must go through append-chatlog (never a direct write): it
takes the same flock rotate-chatlog holds, so a worker appending a
line can never race rotation's read-then-replace and be silently
dropped (review 2026-12-10, round 2).

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_append_chatlog.py
"""
import contextlib
import io
import os
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-append-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
import ilink  # noqa: E402


# Serializes redirect_stdout in the concurrent test below (see L-29
# note there): the redirect swaps the process-global sys.stdout.
_PRINT_LOCK = threading.Lock()


def _pin_paths():
    ilink.BRIDGE = DATA_DIR


_pin_paths()


class AppendChatlogTests(unittest.TestCase):
    def setUp(self):
        _pin_paths()
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.unlink(path)
        self.chatlog = os.path.join(DATA_DIR, "chatlog.md")

    def _run(self, text):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ilink.cmd_append_chatlog(text)
        return rc, buf.getvalue()

    def _read(self):
        with open(self.chatlog) as f:
            return f.read()

    def test_creates_file_and_adds_newlines(self):
        rc, out = self._run(
            "[2026-12-10 10:00] 用户：你好\n[2026-12-10 10:00] 我：你好呀")
        self.assertEqual(rc, 0)
        self.assertIn("APPEND_OK:2", out)
        self.assertEqual(
            self._read(),
            "[2026-12-10 10:00] 用户：你好\n[2026-12-10 10:00] 我：你好呀\n")

    def test_appends_to_existing_file(self):
        with open(self.chatlog, "w") as f:
            f.write("[2026-12-09 09:00] 用户：旧\n")
        rc, out = self._run("[2026-12-10 10:00] 用户：新")
        self.assertEqual(rc, 0)
        self.assertIn("APPEND_OK:1", out)
        self.assertEqual(
            self._read(),
            "[2026-12-09 09:00] 用户：旧\n[2026-12-10 10:00] 用户：新\n")

    def test_empty_input_is_noop(self):
        rc, out = self._run("")
        self.assertEqual(rc, 0)
        self.assertIn("APPEND_OK:0", out)
        self.assertFalse(os.path.exists(self.chatlog))

    def test_stdin_path_reads_text(self):
        # The CLI form (no argument) reads stdin.
        with mock.patch("sys.stdin", io.StringIO("[2026-12-10 10:00] 用户：stdin\n")):
            rc, out = self._run(None)
        self.assertEqual(rc, 0)
        self.assertIn("APPEND_OK:1", out)
        self.assertIn("stdin", self._read())

    def test_append_blocks_while_rotate_holds_lock(self):
        # Hold the lock in this thread; an appender in another thread
        # must not complete until the lock is released — and the line
        # must still land afterwards (blocked, not dropped).
        with ilink._chatlog_lock():
            done = threading.Event()

            def _append():
                rc, _ = self._run("[2026-12-10 10:00] 用户：等锁\n")
                self.assertEqual(rc, 0)
                done.set()

            t = threading.Thread(target=_append)
            t.start()
            time.sleep(0.3)
            self.assertFalse(done.is_set(), "append slipped past the lock")
            self.assertFalse(os.path.exists(self.chatlog))
        t.join(timeout=5)
        self.assertTrue(done.is_set(), "append never finished after unlock")
        self.assertIn("等锁", self._read())

    def test_concurrent_appends_and_rotates_lose_nothing(self):
        # 8 appender threads x 50 unique current-month lines, while a
        # rotate thread runs rotation 40 times; every line must
        # survive exactly once across chatlog.md + the archives.
        now = time.strftime("%Y-%m")
        past_month = "2026-10"
        seed = []
        for i in range(20):
            seed.append("[%s-05 10:00] 用户：旧消息 %d" % (past_month, i))
        for i in range(5):
            seed.append("[%s-01 09:00] 用户：本月 %d" % (now, i))
        with open(self.chatlog, "w") as f:
            f.write("\n".join(seed) + "\n")

        def _append_lines(n, tag):
            for i in range(n):
                # L-29: redirect_stdout swaps the process-global
                # sys.stdout, so two threads redirecting at once race:
                # whichever thread exits its context first restores
                # the real stdout while the other is still printing,
                # leaking APPEND_OK lines into the suite output.
                # Serialize the redirect+call with a lock.
                with _PRINT_LOCK:
                    with contextlib.redirect_stdout(io.StringIO()):
                        rc = ilink.cmd_append_chatlog(
                            "[%s-02 10:00] 用户：%s-%d" % (now, tag, i))
                self.assertEqual(rc, 0)

        def _rotate():
            for _ in range(40):
                with _PRINT_LOCK:
                    with contextlib.redirect_stdout(io.StringIO()):
                        ilink.cmd_rotate_chatlog()

        threads = [threading.Thread(target=_append_lines, args=(50, "t%d" % k))
                   for k in range(8)]
        threads.append(threading.Thread(target=_rotate))
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
            self.assertFalse(t.is_alive(), "thread hung")

        got = []
        for name in os.listdir(DATA_DIR):
            if name == "chatlog.md" or (name.startswith("chatlog-")
                                        and name.endswith(".md")):
                with open(os.path.join(DATA_DIR, name)) as f:
                    got.extend(line.rstrip("\n") for line in f if line.strip())
        want = list(seed)
        for k in range(8):
            want.extend("[%s-02 10:00] 用户：t%d-%d" % (now, k, i)
                        for i in range(50))
        self.assertEqual(Counter(got), Counter(want))
        self.assertEqual(len(got), len(want))


if __name__ == "__main__":
    unittest.main()
