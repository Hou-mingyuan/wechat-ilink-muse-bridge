# Security Policy

## Supported versions

Only the latest `main` branch is supported. Releases are cut as
versioned tags (`vX.Y.Z`); `ilink.py update-to <tag>` installs a tag
and verifies it against the sha256 published in that release's
notes — see AGENTS.md for the publisher note. There is no signature
yet (sigstore/GPG is a documented future direction); the trust
anchor for an update is the security of the GitHub account that
cuts the release.

## Reporting a vulnerability

**Do not open a public issue for a security vulnerability.**

Use GitHub's private vulnerability reporting instead: go to the
repository's **Security** tab → **Report a vulnerability**. Include
what the problem is, how to reproduce it, and what an attacker could
gain. You should get a reply within a few days.

## The one rule that matters most here

The bridge's data directory (`ILINK_DATA_DIR`, default `./data/`)
contains `session.json` with the bot's **login token — a credential**.
Anyone holding it can operate the bot session.

Sensitive files — treat all of these like credentials and never
commit them or paste their contents into an issue or PR:

- `session.json` — bot login token.
- `contacts.json` — per-owner `context_token` values (usable for
  proactive pushes) plus typing tickets.
- `qrcode.*` — QR login images (scanning one logs in as the bot).
- `ilink-pending.json` / `ilink-processing.json` (in the hook state
  dir, `~/hooks/state` by default) — queued batches with message
  text and `context_token` values in cleartext.
- `send_ledger.json` / `send_audit.jsonl` — send history and
  idempotency keys.
- `*.bak-*` backup files and `AGENTS.md.new` — copies of the bridge
  code / contract; the backups sit next to the data dir.
- The hook state directory as a whole (`~/hooks/state` by default)
  is sensitive: besides the queue files above it holds the daemon
  heartbeat/status, alert state, and the warm-worker marker.

- Never commit the data directory, a session file, a QR login image,
  or unredacted chat logs to git, an issue, or a pull request.
- When reporting bugs, strip tokens, session contents and user IDs
  from logs before pasting them anywhere.
- If you accidentally published a token, treat it as compromised:
  log the bot in again (fresh QR scan) as soon as possible and remove
  the leaked copy, including from git history where feasible.

---

# 安全政策（中文摘要）

- 发现安全漏洞**不要公开提 issue**，请走仓库 Security 标签页的
  私密漏洞报告通道。
- 数据目录里的 `session.json` 是登录凭证：绝不要把数据目录、
  session 文件、登录二维码、未打码的聊天记录提交到仓库或贴到
  issue/PR 里。token 一旦泄露，立刻重新扫码登录并清理泄露副本。
