#!/usr/bin/env python3
"""Regression tests for locked contacts read-modify-write
(review 2026-12-10, P2).

Three writers share contacts.json — poll (context_token refresh),
bind (winner's token) and _typing_ticket (ticket refresh) — and an
unlocked interleaving drops the other's update: two processes both
load the same old dict, each saves only its own change. All three
now go through _contacts_merge (one flocked load-merge-save, merge
never replace). The two fields stay in one file by design: one entry
must stay atomic.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_contacts_lock.py
"""
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-contacts-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

ilink.BRIDGE = DATA_DIR
ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
ilink.CONTACTS_LOCK_FILE = os.path.join(DATA_DIR, "contacts.lock")
ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")


class ContactsLockTest(unittest.TestCase):
    def setUp(self):
        ilink.BRIDGE = DATA_DIR
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.CONTACTS_LOCK_FILE = os.path.join(DATA_DIR, "contacts.lock")
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)

    def read_contacts(self):
        with open(ilink.CONTACTS_FILE) as f:
            return json.load(f)

    def test_concurrent_merges_lose_nothing(self):
        # 4 threads x 25 merges each, all starting at once: without
        # the lock, interleaved load/save pairs would drop updates.
        barrier = threading.Barrier(4)
        errors = []

        def worker(n):
            try:
                barrier.wait(timeout=10)
                for i in range(25):
                    ilink._contacts_merge(
                        {f"u{n}-{i}": {"context_token": f"ctx-{n}-{i}"}})
            except Exception as e:  # noqa: BLE001 - collected, re-raised
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(n,))
                   for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        contacts = self.read_contacts()
        self.assertEqual(len(contacts), 100)
        for n in range(4):
            for i in range(25):
                self.assertEqual(contacts[f"u{n}-{i}"]["context_token"],
                                 f"ctx-{n}-{i}")

    def test_concurrent_token_and_ticket_merges_keep_both_fields(self):
        # Poll refreshing the token while typing refreshes the ticket
        # for the SAME user: the entry must end up with both fields.
        barrier = threading.Barrier(2)
        errors = []

        def token_side():
            try:
                barrier.wait(timeout=10)
                for i in range(20):
                    ilink._contacts_merge(
                        {"u1": {"context_token": f"ctx-{i}"}})
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        def ticket_side():
            try:
                barrier.wait(timeout=10)
                for i in range(20):
                    ilink._contacts_merge(
                        {"u1": {"typing_ticket": f"T-{i}",
                                "typing_ticket_at": 1000 + i}})
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=token_side),
                   threading.Thread(target=ticket_side)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        entry = self.read_contacts()["u1"]
        self.assertIn("context_token", entry)
        self.assertIn("typing_ticket", entry)

    def test_merge_never_replaces(self):
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({"u1": {"context_token": "ctx-1",
                              "typing_ticket": "T-1",
                              "typing_ticket_at": 100}}, f)
        ilink._contacts_merge({"u1": {"context_token": "ctx-2"}})
        entry = self.read_contacts()["u1"]
        self.assertEqual(entry["context_token"], "ctx-2")
        self.assertEqual(entry["typing_ticket"], "T-1")  # ticket survives
        ilink._contacts_merge({"u1": {"typing_ticket": "T-2"}})
        entry = self.read_contacts()["u1"]
        self.assertEqual(entry["context_token"], "ctx-2")  # token survives
        self.assertEqual(entry["typing_ticket"], "T-2")

    def test_merge_skips_corrupt_file(self):
        with open(ilink.CONTACTS_FILE, "w") as f:
            f.write("{broken")
        ilink._contacts_merge({"u1": {"context_token": "ctx-1"}})
        with open(ilink.CONTACTS_FILE) as f:
            self.assertEqual(f.read(), "{broken")

    def test_typing_ticket_merge_preserves_token(self):
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({"u1": {"context_token": "ctx-1",
                              "updated_at": 100}}, f)
        calls = []
        orig_api = ilink.api

        def fake_api(method, path, body=None, token=None, timeout=40):
            calls.append(path)
            return {"typing_ticket": "T-NEW"}

        ilink.api = fake_api
        try:
            ticket = ilink._typing_ticket("u1", "tok")
        finally:
            ilink.api = orig_api
        self.assertEqual(ticket, "T-NEW")
        self.assertEqual(calls, ["ilink/bot/getconfig"])
        entry = self.read_contacts()["u1"]
        self.assertEqual(entry["context_token"], "ctx-1")
        self.assertEqual(entry["typing_ticket"], "T-NEW")
        # Second call: cached ticket, no API call.
        ilink.api = fake_api
        try:
            self.assertEqual(ilink._typing_ticket("u1", "tok"), "T-NEW")
        finally:
            ilink.api = orig_api
        self.assertEqual(calls, ["ilink/bot/getconfig"])

    def test_poll_merge_preserves_other_users(self):
        # A poll round for owner u2 must not clobber u1's entry.
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({"u1": {"context_token": "ctx-1",
                              "typing_ticket": "T-1",
                              "typing_ticket_at": 100}}, f)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok", "cursor": "BUF-1"}, f)
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            json.dump({"owner_id": "u2"}, f)
        msg = {"message_id": 4242, "message_type": 1,
               "from_user_id": "u2", "context_token": "ctx-2",
               "item_list": [{"type": 1,
                             "text_item": {"text": "hi"}}]}
        orig_api = ilink.api
        ilink.api = lambda *a, **k: {"msgs": [msg],
                                    "get_updates_buf": "BUF-2"}
        try:
            status, payload = ilink._poll_round()
        finally:
            ilink.api = orig_api
        self.assertEqual(status, "ok")
        contacts = self.read_contacts()
        self.assertEqual(contacts["u1"]["typing_ticket"], "T-1")
        self.assertEqual(contacts["u2"]["context_token"], "ctx-2")


if __name__ == "__main__":
    unittest.main()
