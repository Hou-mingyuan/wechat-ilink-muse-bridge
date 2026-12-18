#!/usr/bin/env python3
"""Port repo ilink.py to a production-style deployment directory.

Production differs from the repo layout in exactly one place: BRIDGE
(plus the comment above it, which must not claim ILINK_DATA_DIR works
in production — it does not: BRIDGE is hardcoded here). The repo
defaults to <script-dir>/data (right for repo-layout deploys), but a
production deploy keeps its data next to the script, so BRIDGE must be
the hardcoded target directory. Copying the repo file verbatim breaks
the live bridge (it looks for the token in data/ and reports
TOKEN_EXPIRED — this happened on 2026-10-25). This script is the ONLY
supported way to port: backup -> copy -> patch BRIDGE + comment
(assert exactly one match each) -> py_compile -> consistency check
-> health gate (fails on BAD) -> prune old backups (keep newest 10).

Scope: ilink.py ONLY. Hook scripts (examples/muse-hook/) are NOT
ported by this script — they update through `ilink.py update-to
--hook-dir <dir>`; the maintenance scripts
(ilink-dispatch.sh, ilink-pending-watchdog.sh) are synced by hand
from examples/muse-hook/ (see README.md). (review 2026-12-15,
round 4, M-42)

Usage: python3 port_from_repo.py [target-dir]
  target-dir defaults to ~/workspace/wechat-bridge (this repo's
  production deployment). The target directory must already contain
  an ilink.py (it is backed up before replacement).
"""
import os
import py_compile
import shutil
import subprocess
import sys
import time

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ilink.py")

REPO_BRIDGE_BLOCK = (
    'BRIDGE = os.environ.get(\n'
    '    "ILINK_DATA_DIR",\n'
    '    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"),\n'
    ')'
)
REPO_BRIDGE_COMMENT = (
    '# Data directory (session token, contacts cache, downloaded media).\n'
    '# Override with the ILINK_DATA_DIR environment variable. Everything in here is\n'
    '# PRIVATE (the session file is a login credential) — never commit it.\n'
)

# Backups kept next to the production ilink.py (review 2026-12-15,
# round 4, L-32): the port used to leave one .bak-* per run with no
# cleanup (~30 had piled up). Oldest beyond this are pruned after a
# successful port.
PORT_BACKUP_KEEP = 10


def _prod_bridge_line(target_dir):
    return (f'BRIDGE = os.path.expanduser('
            f'"{os.path.abspath(target_dir)}")')


def _prod_bridge_comment():
    # The repo header above BRIDGE says ILINK_DATA_DIR can override
    # it — true in the repo, false in production (BRIDGE is hardcoded
    # here).
    return (
        '# Data directory (session token, contacts cache, downloaded media).\n'
        '# Production: BRIDGE is hardcoded below (the port script replaces the\n'
        '# repo default); ILINK_DATA_DIR does NOT apply here. Everything in here is\n'
        '# PRIVATE (the session file is a login credential) — never commit it.\n'
    )


def _normalized(text, prod_bridge_line, prod_bridge_comment):
    """Repo and production ilink.py with the BRIDGE block and its
    comment blanked out: the two files must be identical apart from
    that block (review 2026-12-10, round 3 — the repo/production
    pair used to drift silently, and a hand-edited production file
    would be overwritten by the next port without anyone noticing)."""
    return (text.replace(REPO_BRIDGE_BLOCK, "BRIDGE = <NORMALIZED>")
                .replace(REPO_BRIDGE_COMMENT, "# <BRIDGE COMMENT NORMALIZED>\n")
                .replace(prod_bridge_line, "BRIDGE = <NORMALIZED>")
                .replace(prod_bridge_comment, "# <BRIDGE COMMENT NORMALIZED>\n"))


def _prune_backups(target, keep=PORT_BACKUP_KEEP):
    """Delete oldest '<target>.bak-*' files, keeping the newest
    `keep` by mtime. Returns how many were removed. Best-effort: a
    prune failure must not fail the port (the just-written backup is
    always the newest, so it is never pruned)."""
    d = os.path.dirname(target) or "."
    base = os.path.basename(target) + ".bak-"
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    cands = [os.path.join(d, n) for n in names
             if n.startswith(base) and os.path.isfile(os.path.join(d, n))]
    if len(cands) <= keep:
        return 0
    cands.sort(key=lambda p: os.stat(p).st_mtime)
    pruned = 0
    for old in cands[:-keep]:
        try:
            os.remove(old)
            pruned += 1
        except OSError:
            pass
    return pruned


def _read_file(path):
    with open(path) as f:
        return f.read()


def port(target_dir):
    """Port REPO ilink.py into <target_dir>/ilink.py. Returns 0 on
    success, 1 on failure (the previous file is restored from the
    backup taken at the start)."""
    prod = os.path.join(target_dir, "ilink.py")
    prod_bridge_line = _prod_bridge_line(target_dir)
    prod_bridge_comment = _prod_bridge_comment()
    text = _read_file(REPO)
    assert text.count(REPO_BRIDGE_BLOCK) == 1, (
        "repo BRIDGE block changed; update this script, do not port blind")
    stamp = time.strftime("%Y%m%d-%H%M")
    backup = prod + f".bak-{stamp}-port"
    shutil.copy2(prod, backup)
    print(f"backup: {backup}")
    assert text.count(REPO_BRIDGE_COMMENT) == 1, (
        "repo BRIDGE comment changed; update this script, do not port blind")
    text = text.replace(REPO_BRIDGE_BLOCK, prod_bridge_line)
    text = text.replace(REPO_BRIDGE_COMMENT, prod_bridge_comment)
    with open(prod, "w") as f:
        f.write(text)
    py_compile.compile(prod, doraise=True)
    print("py_compile OK")
    if _normalized(_read_file(REPO), prod_bridge_line,
                   prod_bridge_comment) != _normalized(
                       _read_file(prod), prod_bridge_line,
                       prod_bridge_comment):
        print("consistency check FAILED: repo and production differ "
              "outside the BRIDGE block; restoring backup")
        shutil.copy2(backup, prod)
        return 1
    print("consistency check OK (identical apart from BRIDGE)")
    out = subprocess.run([sys.executable, prod, "health"],
                         capture_output=True, text=True)
    print(out.stdout)
    if "BAD" in out.stdout or out.returncode != 0:
        print("health gate FAILED, restoring backup")
        shutil.copy2(backup, prod)
        return 1
    pruned = _prune_backups(prod)
    if pruned:
        print(f"pruned {pruned} old backup(s), "
              f"keeping newest {PORT_BACKUP_KEEP}")
    print("port OK")
    return 0


def main(argv):
    target_dir = (argv[1] if len(argv) > 1
                  else os.path.expanduser("~/workspace/wechat-bridge"))
    return port(target_dir)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
