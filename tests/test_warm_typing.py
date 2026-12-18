#!/usr/bin/env python3
"""Tests for `ilink.py warm-typing` (BACKLOG: typing-ticket warmup).

A cached typing_ticket lives 9 minutes. warm-typing refreshes each
owner's ticket once it is older than 7 minutes, so the next inbound
message can light "typing..." without a getconfig round trip first.
No indicator is shown; only the cache is refreshed. A 5-minute cron
never double-refreshes inside the TTL.

Run from the repo root:

    python3 -m unittest discover -s tests -v
    # or: python3 tests/test_warm_typing.py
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
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-warmtyping-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

CALLS = {"getconfig": 0}


def fake_api(*args, **kwargs):
    path = args[1] if len(args) > 1 else ""
    if "getconfig" in path:
        CALLS["getconfig"] += 1
        return {"ret": 0, "typing_ticket": "ticket-%d" % CALLS["getconfig"]}
    return {"ret": 0}


def run_warm_typing():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ilink.main(["ilink.py", "warm-typing"])
    return code, buf.getvalue().strip()


def seed(owner, ticket=None, ticket_at=0, ctx="ctx-1"):
    contacts = {owner: {"context_token": ctx}}
    if ticket is not None:
        contacts[owner]["typing_ticket"] = ticket
        contacts[owner]["typing_ticket_at"] = ticket_at
    with open(ilink.CONTACTS_FILE, "w") as f:
        json.dump(contacts, f)


class WarmTypingTest(unittest.TestCase):
    def setUp(self):
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.SEEN_FILE = os.path.join(DATA_DIR, "seen_ids.json")
        ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
        ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok", "cursor": ""}, f)
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            json.dump({"owner_ids": ["owner-1"]}, f)
        ilink.api = fake_api
        CALLS["getconfig"] = 0

    def test_fresh_ticket_not_refreshed(self):
        now = int(time.time())
        seed("owner-1", ticket="ticket-old", ticket_at=now - 60)
        code, out = run_warm_typing()
        self.assertEqual(code, 0)
        self.assertEqual(out, "WARM_TYPING_OK:0")
        self.assertEqual(CALLS["getconfig"], 0)

    def test_stale_ticket_refreshed(self):
        now = int(time.time())
        seed("owner-1", ticket="ticket-old", ticket_at=now - 500)
        code, out = run_warm_typing()
        self.assertEqual(code, 0)
        self.assertEqual(out, "WARM_TYPING_OK:1")
        self.assertEqual(CALLS["getconfig"], 1)
        with open(ilink.CONTACTS_FILE) as f:
            entry = json.load(f)["owner-1"]
        self.assertEqual(entry["typing_ticket"], "ticket-1")
        self.assertGreaterEqual(entry["typing_ticket_at"], now - 5)

    def test_missing_ticket_fetched(self):
        seed("owner-1", ticket=None)
        code, out = run_warm_typing()
        self.assertEqual(code, 0)
        self.assertEqual(out, "WARM_TYPING_OK:1")
        self.assertEqual(CALLS["getconfig"], 1)

    def test_owner_without_context_token_skipped(self):
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({"owner-1": {}}, f)
        code, out = run_warm_typing()
        self.assertEqual(code, 0)
        self.assertEqual(out, "WARM_TYPING_OK:0")
        self.assertEqual(CALLS["getconfig"], 0)

    def test_no_token(self):
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({}, f)
        code, out = run_warm_typing()
        self.assertEqual(code, 1)
        self.assertEqual(out, "NO_TOKEN")


if __name__ == "__main__":
    unittest.main()
