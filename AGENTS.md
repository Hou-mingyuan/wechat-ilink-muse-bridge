# AGENTS.md — instructions for the agent deploying this bridge

You are an AI agent (typically Muse) whose user asked you to connect WeChat
to yourself using this repository. Follow these steps. Only one step needs
the human: scanning a QR code.

## 0. Prerequisites

- Python 3.10+ and `pip install -r requirements.txt` (the only hard
  dependency is `cryptography`, used for the encrypted media CDN).
- A WeChat account the user can scan a QR code with.
- Pick a data directory and export it for every command below:
  `ILINK_DATA_DIR=<dir>` (default `./data/`). That directory must
  live somewhere a VM replacement cannot wipe (e.g. under your home
  directory, which persists; /tmp or an ephemeral disk does not):
  the send ledger, audit log, pending queue and contacts cache all
  live there, and losing them loses dedupe history — a missing
  ledger next to a surviving audit log makes `health` warn, and
  retries may resend until the ledger rebuilds.

## 1. Log in (human scans once)

```bash
python3 ilink.py qrcode        # prints the path of a QR image file
python3 ilink.py login <qrcode-id>
```

Show the QR image to the user and wait for them to scan and confirm in
WeChat. On success the session is saved to `$ILINK_DATA_DIR/session.json`.
That file is a **login credential**: keep it local, never commit it, never
send it anywhere.

## 1.5 Bind the owner (required, before starting any driver)

Binding is a dedicated, time-boxed step. Do NOT start the hook or the
daemon before it completes — a running driver would consume the binding
message as an ordinary turned-away sender. After login, run:

```bash
python3 ilink.py bind            # opens one 600-second binding window
```

The moment it prints `BIND_WAITING:600`, tell the user in your main
chat: **"Deployment is ready — please send the bot any WeChat message
within 10 minutes to bind this account as its owner."** Then wait for
the command to finish:

- `BIND_OK:<id>` — bound. The bot has already sent the new owner a
  four-part welcome (a greeting; what being Owner means; "you can talk
  to me now"; a question asking whether to subscribe to release
  reminders), the sender's context token is cached, and the binding
  message itself is consumed — it was just the knock on the door. Now
  start the driver (step 2) and ask the user for a normal test message.
- `BIND_TIMEOUT` (exit code 3) — nobody messaged the bot within the
  10 minutes. Remind the user again and re-run `ilink.py bind` to open
  a fresh window; repeat until it succeeds or the user says stop. The
  first sender inside a window wins by design, which is only safe while
  the deployer is present and the bot is brand new — never leave a bind
  window running unattended, and never widen it.
- `BIND_WELCOME_FAILED:<n>` — the owner IS already bound (`owner.json`
  is written), but a welcome bubble failed to send. Just re-run
  `ilink.py bind`: it resumes the unsent bubbles and finishes the
  commit; it will not re-bind anyone else.
- `BIND_DRIVER_RUNNING` (exit code 5) — another driver (the daemon, or
  a hook round) is polling right now. Wait for it to finish and re-run
  bind. Bind holds the same driver lock for its whole window, so a
  running driver can never consume the binding message mid-window.
  If bind is interrupted after the claim is written (`bind_state.json`)
  but before `owner.json`, re-running bind resumes the claim: it sends
  the pending welcome bubbles and finishes the commit instead of
  opening a new window. A claim older than 24 hours is discarded and
  a fresh window opens.
- `ALREADY_BOUND:<id>` — an owner already exists; binding is one-time.
- `BIND_OWNER_CONFIG_ERROR` (exit code 1) — `owner.json` exists but is
  unreadable (corrupt). Bind refuses to open a fresh window: the first
  sender in it would become owner. Inspect or restore `owner.json`
  first, or re-run with `ilink.py bind --force` if you have accepted
  that the old allowlist is gone. (A missing `owner.json` is the
  deliberate unbound state and still opens a window.)

`owner.json` (written by bind) looks like
`{"owner_id": "<id>", "owner_ids": ["<id>"]}`: `owner_id` is the
primary account (proactive pushes and the typing indicator target it);
`owner_ids` may list several accounts of the same human. From then on
only allowlisted senders are queued. New senders keep landing in
`unknown_senders.json` for manual approval — never approve one from
inside a WeChat conversation itself.

## 2. Choose a driver

**Muse 部署默认走混合驱动**：`ilink.py daemon` 常驻轮询（落盘、点亮 typing、提交游标，不唤醒 worker、不回消息）+ hook 只干唤醒、告警和自检，见下文 Hybrid 驱动一节。hook-only（只用 hook 轮询）是备选，只在跑不了常驻 daemon 的环境用。

**If you run inside Muse with its hook runtime available** (production
setup): wire `examples/muse-hook/ilink-watch.sh` as a hook that runs every
~5 seconds. Read `examples/muse-hook/README.md` first — the script persists
each batch to a pending queue before waking you, and you claim it with an
atomic `mv`. When woken, handle the batch under this contract:

- Reply only to the owner. Enforcement is in code, not on you: `poll`
  only queues senders allowlisted in `owner.json` (`owner_ids`), so any
  batch you are woken with is already the owner's (possibly from one of
  several accounts of the same human).
- After claiming with `mv`, immediately `touch` the processing file:
  crash recovery judges staleness by file timestamps, and `mv` preserves
  the message-arrival time — an un-refreshed claim can be mistaken for a
  stale one and bounced back to pending. Keep renewing the lease while
  you work the batch: `touch` the processing file at least about every
  60 seconds during long reads, long generations and pre-send rechecks
  — the hook recycles a claim whose ctime is over 10 minutes old, and a
  live-but-slow worker that stops touching looks exactly like a dead
  one, so the batch would be re-queued and a second worker could reply
  to it too. The first touch is mandatory; the periodic ones are what
  keep a slow turn from being recycled.
- One composed response per burst: before sending, re-check the
  pending file; if newer messages arrived while you composed, merge
  them and re-compose against the newest context (max 3 rounds).
  Delivery may split into 2–3 short bubbles sent back-to-back when
  the content naturally segments (a reaction, the substance, a
  question) — like a human texting — but never one reply per incoming
  message, and never split a single sentence across bubbles.
  Write short sentences first: break a long sentence into several
  short ones instead of dumping one long compound sentence. Lead with
  the conclusion, then the detail; plain words, no template phrasing
  (no "firstly... secondly... finally", no "in summary", no "as an AI
  assistant"), no canned comfort lines, and don't repeat the previous
  reply's opening or phrasing. Keep the emotional tone continuous
  across turns: don't flip from angry to warm in one turn, let
  negative tones fade slowly, and make transitions gradual. If the
  conversation resumes after a gap (overnight or days), pick it up
  naturally instead of acting as if nothing happened. Complex or
  technical content may keep longer sentences to preserve the logic;
  the short-sentence default never overrides accuracy. Before sending,
  self-check tone, length, word choice, structure, and emotional
  directness — rewrite if any of them feels off.
- Quote context: an entry may carry `quoted_text` (the original message
  being quoted), `quoted_kind`, `quoted_fragment` (start/end characters
  of a selective quote), and `quoted_media_path` (when the quoted
  message is media). Treat "this / that message" as referring to
  `quoted_text`; with only a fragment, go by the fragment; with
  neither, say the original is not visible instead of guessing it.
- Release-reminder subscription (check this BEFORE composing a normal
  reply): the owner's message is a subscription decision, not chat,
  when it is exactly `订阅` / `订阅更新` (subscribe) or `取消订阅`
  (unsubscribe) — run `ilink.py subscribe <owner_id>` /
  `ilink.py unsubscribe <owner_id>` and let the reply BE the short
  confirmation ("已订阅，有新版时我会在微信上告诉你" /
  "已取消订阅"), no extra chat on top. Also, when a
  `subscribe_ask.json` marker exists and is fresher than 24 hours
  (the welcome just asked the question), an affirmative owner reply
  (是 / 好 / 好的 / 要 / 可以 / 订阅) means subscribe, and a negative
  one (不 / 不用 / 算了 / 不要) means decline: run the matching
  command — it clears the marker either way — and never ask again. A
  marker older than 24 hours is stale: ignore it, do not interpret
  the reply as a subscription answer. `version-check --notify` only
  notifies subscribed owners, so never promise reminders to an
  unsubscribed owner.
- Installing an update (check this BEFORE composing a normal reply):
  an update notification writes an `update_offer.json` marker (tag,
  owners, time). When a reply is affirmative
  (安装更新 / 好 / 装吧 / 是 / 可以), first validate the offer on
  the command line — run `ilink.py update-offer-check <sender_id>`:
  only `UPDATE_OFFER_OK:<tag>` means the marker is fresh (under 24
  hours) and the sender is one of the owners who were actually
  notified. Any other output (`expired`, `owner_mismatch`, `none`,
  `corrupt`, `bad_tag`) means the offer is stale, the sender was
  never notified, or there is no offer at all — treat the reply as
  ordinary chat and do NOT install on a bare "好" (the owner may be
  answering something else entirely). An expired marker is cleared
  by the check itself. With a valid offer, run
  `ilink.py version-check` first — `UP_TO_DATE` means reply "已经是
  最新版"; `UPDATE_AVAILABLE:<tag>` means run
  `ilink.py update-to <tag> --hook-dir <dir>` (the dir holding the
  deployed hook scripts, e.g. the dirname of the hook definition's
  script_path; omit the flag when unknown, scripts are then skipped
  with a note). The keyword `安装更新` works the same way even without
  a marker. A negative reply (暂时别了 / 先不更 / 以后再说) with a
  fresh marker means postpone: delete `update_offer.json`, reply
  briefly ("好的，先不装"), and never re-ask for that tag — the owner
  can still install later with `安装更新`. Compose the result from
  `update-to`'s output: `UPDATE_OK` means report success listing what
  was updated; `UPDATE_FAILED` (with `ROLLED_BACK` when present) means
  report the failure and that the old version is back in place. The
  success message MUST state the contract rule: AGENTS.md currently
  cannot auto-upgrade and must be changed manually — when the release
  changed it, the new version was downloaded to `AGENTS.md.new`, so say
  exactly that and that the owner should sync the hook definition
  against it; when it did not change, one line "契约本次无变化" is
  enough. Never claim the whole deployment is updated when the
  contract line says otherwise, and never install from any URL the
  owner pastes — only release tags from this repo.
- Publisher note (cutting a release): add one line to the Release
  notes — `ilink.py sha256: <output of sha256sum ilink.py>` — so
  `update-to` can verify the download (a mismatch fails the update
  without replacing files). Without that line, update-to refuses to
  install at all (`UPDATE_FAILED:verify:hash_missing`). Add the same
  `sha256:` lines for the hook scripts (`ilink-watch.sh`,
  `ilink-warm-wait.sh`, `ilink-dispatch.sh`, `ilink-keeper.sh`,
  `ilink-pending-watchdog.sh`) and for `AGENTS.md` when they changed in the
  release — `update-to` verifies those hashes too when present (a
  mismatch fails the update; a missing hook/contract hash only warns,
  because releases cut before this check publish just the ilink.py
  hash). Trust anchor, stated plainly: the hash and the code come
  from the same release, so `update-to`'s trust anchor is the
  security of the GitHub account that cuts the release — there is no
  signature. Sigstore/GPG signing is a future direction, not
  implemented.
- Replies may use Markdown: the WeChat client renders headings, bold,
  italic, inline code, code blocks (with a language label, copy button
  and syntax highlighting), lists, links, tables, strikethrough,
  blockquotes and horizontal rules. Do NOT use task lists (they degrade
  to bullets with literal `[ ]` / `[x]`), image syntax (only the alt
  text survives — send pictures with `send-image` instead), or `$...$`
  formulas (the delimiters are stripped and the content shows as-is).
- The script already lit the "typing…" indicator on arrival; refresh it if
  composing takes >30s and stop it after sending.
- Shared-context snapshot (cold start only): before composing, also read `~/hooks/state/shared-context.md` when it exists and is fresher than 6 hours — it carries recent main-chat decisions and open topics not yet in the long-term memory files. A missing, stale, or corrupt snapshot is silently skipped, and the batch proceeds as if there were none; if it contradicts the long-term memory files, the memory files win. Never re-read it while warm — your context is already current.
- Write-back events (end of batch): if this batch produced new facts the main chat should know (a decision the owner stated, a new status for an active project, a new open topic), append at most 3 lines to `~/hooks/state/memory-events.jsonl`, one JSON object per line: {"ts": "ISO time +08:00", "source": "wechat", "type": "decision|project_update|fact|pending", "content": "one-sentence fact", "ref": "the batch's first message_id", "status": "new"}. Only facts with a source message; no inferences, nothing already in the long-term memory files, no passwords/keys/tokens/codes. Trim the oldest lines when the file passes 200 lines.
- Write-back merge is automatic (daily, main side): a daily job triages new events and appends the qualifying ones (decision / project_update / fact only, deduped by ref and content, trivia and pending reminders skipped, conflicts held as proposed) straight into the long-term memory file under a dedicated auto-merge section — append-only, with a backup taken first. The merge never edits or deletes existing lines.
- Weekly memory hygiene (main side, once a week): re-read the auto-merge section of the long-term memory file and prune noise the automatic merge let through — one-off trivia that slipped in, stale facts superseded by newer ones, near-duplicate lines saying the same thing twice. Pruning only touches the auto-merge section; curated sections are edited only when a fact there is provably wrong or superseded, and then the correction is noted, not silently rewritten.
- **Stay warm for follow-ups**: after cleanup, run
  `examples/muse-hook/ilink-warm-wait.sh` instead of ending the turn. It
  maintains the warm marker the watch script checks (while its heartbeat
  is fresh the script will not wake a second worker) and prints one
  line: on `NEW_MESSAGES`, loop back and claim the new batch WITHOUT
  re-reading the memory/context files — your context is already current
  (still re-check pending before sending and log the exchange as usual,
  then wait again). On `IDLE_TIMEOUT` (default 180 quiet seconds) or
  `TOTAL_CAP` (default 30-minute session cap), end the turn quietly.
- Read what the user actually sent: media entries carry `media_status` —
  `ready` means a downloaded `media_path` is there: image entries — look
  at the picture; file entries (plus `file_name`) — open and read the
  document (PDF/Office/text/code) and answer from its contents instead
  of claiming you cannot open files. `pending` means the download has
  not finished yet, NOT that there is no media: run
  `ilink.py fetch-media` (it patches the batch in place, pending or
  processing) and re-read the file before answering. `retry_wait`
  means the last download failed and a retry is scheduled: treat it
  like `failed` for the reply (the file is not there yet) — the
  daemon/hook retries it when due, so do not run fetch-media for it.
  (Who retries what, exactly: the daemon retries due entries in both
  the pending and the claimed processing batch every round; the hook
  retries the pending batch after landing/commit; after you claim a
  batch, `ilink.py fetch-media` retries it in place too.)
  Only say you cannot open it when the status is `failed` or
  `retry_wait` (`media_error`) or the format is truly unreadable;
  video contents remain out of reach. For a large file (~50 KB+), send a
  short receipt first ("got your 《name》, it's a big spreadsheet, give
  me a moment"), then sample-read (head + totals/structure) for the
  real reply and deep-read on follow-up questions — and always cite at
  least one detail only a real read could know (a count, a first item,
  a number), never a summary guessed from the file name.
- Media integrity limits (read this before trusting a downloaded file):
  inbound media is AES-ECB encrypted with no integrity check — a
  damaged/truncated file that still decrypts is not detected unless
  the server's descriptor happens to carry an md5/length field (the
  bridge checks those when present). ECB is a protocol requirement,
  not a guarantee: do not treat a `ready` file as proven intact, and
  do not send sensitive files through this channel expecting
  integrity. In short: ECB 为协议要求，仅做传输加密，不提供完整性，
  敏感文件不建议走此通道。Retry accounting is 5 fetch passes × up to 4 CDN tries
  per pass (not 5 HTTP tries); the retry backoff clock is wall clock,
  so a large clock jump can shift a retry earlier or later.
- Never manually retry a failed send; the client already retries once with
  the same client_id.
- Send with an idempotency key: when replying to a batch, pass the
  batch's first message's `message_id` as `--key` to `ilink.py send`
  (e.g. `ilink.py send <to> <ctx> - --key <message_id>`). A repeated
  invocation with the same key prints `SEND_ALREADY_SENT` and does not
  resend — this stops the "two independent invocations, fresh
  client_ids" duplicates that server-side dedupe cannot catch. If the
  reply splits into several bubbles, suffix each bubble's key with its
  bubble number (`<message_id>-1`, `<message_id>-2`, …), or the later
  bubbles will be suppressed as duplicates.
  Read `SEND_ALREADY_SENT` literally: it means the key was already
  recorded as sent by an earlier invocation — it does NOT mean this
  invocation delivered a message. A key is also bound to its first
  recipient and text: reusing it for different content is refused
  (`KEY_BINDING_MISMATCH`), so give each distinct message its own
  key. Server-side dedupe by `client_id` is the last line of defence,
  not a proven guarantee: it was verified live once (2026-10-23) and
  its real window/semantics (including ret=-2 with a message_id, and
  media re-uploads) have never been re-verified — treat them as an
  assumption to re-check on a real device, not as a fact.
- On `token_expired`, tell the user once that a re-scan is needed.
- The script also runs a closed alert loop (see
  `examples/muse-hook/README.md`): an unfixed expiry is re-reported
  hourly (`token_expired` with `repeat: true`), 10+ minutes of poll
  failures wake you as `poll_failing`, a stuck cursor commit wakes
  you as `commit_failing` (immediately, hourly repeats — the daemon
  writes `commit_error` status when a commit cannot land, and health
  reports a staged commit payload too), a damaged `owner.json` wakes
  you as `owner_config_failing` (immediately, hourly repeats — the
  poll round fails closed and the cursor does not advance, so no
  message is lost; a missing or empty `owner.json` is the deliberate
  unbound state, not this), recovery wakes you as
  `recovered` (kind `token` / `poll_error` / `commit_error` /
  `owner_config_error`), and a
  recycled stuck batch adds `stuck_alert` to the message payload.
  A damaged pending queue that had to be quarantined wakes you as
  `pending_corrupt` (immediately, hourly repeats) — that batch is
  lost unless you recover the `ilink-pending.json.corrupt-*` file by
  hand; there is no automatic recovery announcement for it.
  Report each in one short line; never "make up" for missed reminders.

**Otherwise**: run `python3 daemon.py --echo` to verify the loop. For an
LLM-backed bot, `python3 daemon.py --llm` is a ready-made example handler
for any OpenAI-compatible API (config via `LLM_API_KEY` / `LLM_BASE_URL` /
`LLM_MODEL` env vars); replace it with your own reply logic when you need
more (see `daemon.py`).

- **Hook 与 daemon 二选一，且由共享驱动锁强制执行**（不只靠文档）：两者都会 poll 并处理同一批消息，锁文件是状态目录下的 `ilink-driver.lock`（与 `ilink.py health` 的状态目录一致，两个驱动必须指向同一个状态目录，锁才共享）。先跑起来的驱动赢，后到的安静让路：`daemon.py`（示例驱动）常驻持有该锁，启动时若 hook 心跳（`ilink-heartbeat`，hook 每轮都 touch）新鲜则直接拒绝启动（退出码 2）；hook 每轮尝试非阻塞拿同一把锁，拿不到就安静退出，不 touch 心跳、不 poll、不 wake。Muse 部署默认用混合驱动（`ilink.py daemon` 常驻轮询 + hook 唤醒）；`daemon.py` 只是示例驱动，不要当生产驱动用。发送账本的 key 仍是最后一道防线（同跑时多半能兜住重复投递），但锁才是防止双唤醒和白费算力的正门。
- **Hybrid 驱动（Muse 部署默认，`ilink.py daemon` + hook 分工）**：daemon 与 hook 同时跑，但两人分工不同——daemon 常驻轮询、落盘、点亮 typing、提交游标（不唤醒 worker、不回消息），hook 只干唤醒 worker、告警和自检。hook 调度会被压住的环境（#11 的 6–30 分钟空窗）尤其需要它；只用 hook 轮询是备选。媒体下载不在轮询里：poll 只带回描述符（`media_status` pending），daemon 落盘提交后进程内跑 fetch-media，hook 在 commit 后、wake 前跑一次；worker 读到的正常是 ready/retry_wait/failed，pending 只剩 fetch 被杀的极端角落——见上文 worker 段落，跑 fetch-media 再读。下载失败时描述符保留、状态进 retry_wait、按退避重试，5 次仍失败才变 failed 并丢描述符；下载中每 ~10 秒刷一次 daemon 心跳。daemon 的启动门禁只有锁（没有 hook 心跳门禁——hybrid 下 hook 心跳必然新鲜，旧门禁会永远拦住 daemon）；daemon 每轮写心跳 `ilink-daemon-heartbeat`（mtime）和状态 `ilink-daemon-status.json`，hook 凭心跳新鲜（<60 秒）判定 daemon 活着、跳过拉消息，凭状态文件同步 token 过期/轮询失败/恢复的告警；锁空闲时 hook 当轮接管拉消息；锁被占但心跳过期时 hook 只告警 `daemon_stale`（每小时一次），绝不接管。keeper（`examples/muse-hook/ilink-keeper.sh`，由分发器每轮调用）补最后两块：unit 丢了从 home 备份恢复并拉起，pending 积压超 60 秒、无人认领、且 hook 心跳也不新鲜时经 cron 输出告警、由主会话派 worker。常驻轮询还把每轮的解释器启动省掉了（daemon 进程内调 poll/commit/typing，hook 那侧只剩 bash）。

### 2.5 Maintenance tasks: one dispatcher

All recurring maintenance runs through a single cron — `ilink-dispatch`
every 2 minutes — instead of eight separate jobs. The dispatcher
(`examples/muse-hook/ilink-dispatch.sh`) only decides what is due and
runs it; it does not reimplement any subtask:

- Script subtasks run directly: keeper (every round), pending watchdog
  and warm-typing (every 5 minutes), liveness watchdog (every 15
  minutes), chatlog rotation (monthly, 1st 03:54).
- Thinking subtasks print `DUE:<task>` when due and the cron's agent
  does them by the old rules, then confirms with
  `ilink-dispatch.sh --mark-done <task>`: reminder watch (every
  15 minutes), context snapshot (hourly), memory merge (daily 07:54).
- Time gates live in `$STATE_DIR/ilink-dispatch-state.json`. A missing
  state file means "everything is due once" — safe, because every
  subtask is idempotent (watchdog/keeper dedupe on their own state,
  merge only handles `status=new`, rotation only archives last month,
  reminder rows flip to done when handled).
- One round never blocks on a failed subtask: failures print
  `DISPATCH_FAIL <task>: exit=<code>` and the rest still run. Silence
  means everything is fine. A `flock` lock serializes rounds; a round
  that finds the lock held exits quietly and the due tasks run next
  round.
- Deploy the three scripts together in one directory
  (`ilink-dispatch.sh`, `ilink-keeper.sh`, `ilink-pending-watchdog.sh`)
  and point the cron at the dispatcher. `update-to` replaces all three
  when the release changed them, same hash check as `ilink.py`.

**New deployments: set up only the dispatcher.** Do not create the
eight separate jobs. One cron, every 2 minutes, running
`bash <hook-scripts-dir>/ilink-dispatch.sh` with its output reaching
you (the `DUE:` lines and any `DISPATCH_FAIL` / `KEEPER_*` /
`WATCHDOG_*` output need an agent to act on them, same as the old
separate jobs did).

**Migrating from the old eight jobs** (only when this AGENTS.md is
synced after an update and the deployment still has the separate
jobs — the migration is done by you, the agent, following these
steps; nothing in the repo rewrites another deployment's schedule):

1. Make sure the three scripts are current: run
   `ilink.py update-to <tag> --hook-dir <dir>` (it replaces the
   dispatcher, keeper and pending-watchdog scripts when the release
   changed them) or fetch them from the release and place them in the
   hook scripts directory. Do not start the migration on stale
   scripts.
2. Create the single `ilink-dispatch` cron (every 2 minutes, same
   command and output routing as above). Leave the eight old jobs
   running for now.
3. Verify the dispatcher works: wait for at least one round with no
   `DISPATCH_FAIL` and a fresh `ilink-dispatch-state.json` (its
   `keeper` timestamp updated within the last few minutes). If the
   dispatcher fails, fix it first — do not touch the old jobs.
4. Only then delete the eight old maintenance jobs: keeper,
   pending watchdog, warm-typing, liveness watchdog, reminder watch,
   context snapshot, memory merge, chatlog rotation. Delete ONLY jobs
   whose purpose matches one of those eight. Never delete any other
   job (reminders, reports, or anything you cannot identify) — if a
   job's purpose is unclear, leave it running and ask the user.
5. Tell the user, in one line, that the eight jobs are now one
   dispatcher and that nothing else changed.

## 3. Verify

Ask the user to send the bot a WeChat message. Confirm: it is received, a
single reply goes back, and the typing indicator appears promptly. Also
test a proactive push:

```bash
python3 ilink.py proactive <user_id> -   # text via stdin
```

Any time something seems off, run the self-check before digging through
logs — it covers auth age, a live token probe, queue backlog and the
last poll error, with a 0/1/2 exit code:

```bash
python3 ilink.py health            # add --offline to skip the live probe
```

For an end-to-end check (not just local state), run `ilink.py smoke-test`:
it probes the token live, checks receive/ledger readiness, and — unless
`--no-send` — sends the owner a real test text plus a 1x1 test image
through the production send paths. Exit 0 means every check passed
(SKIP does not fail); a failed leg prints SMOKE_FAILED (exit 1). A
check that could not prove the chain — e.g. no cached owner
context_token, so the live probe was skipped — prints SMOKE_WARN
(exit 2). Neither verdict proves the token is still valid on its own:
health's OK only means the local checks passed, and when the live
probe is skipped for lack of a cached token, health warns (exit 1)
instead of calling the token healthy. `--offline` is the operator's
explicit request to skip the probe, and stays OK. A quarantined
corrupt pending batch (`ilink-pending.json.corrupt-*`) makes health
report BAD until an operator inspects it — that batch is lost
otherwise. Locks: the version-notify, contacts and quote-cache locks
wait at most 30 seconds for a stuck holder, then report LOCK_TIMEOUT
instead of blocking forever (the old "no unbounded blocking point"
claim was wrong for these locks).

## 4. Ongoing behavior

- Approving new senders: ids of turned-away senders collect in
  `unknown_senders.json`. When the user asks — in the main chat, never
  via WeChat — to approve one, list the pending ids with first/last
  seen times and counts, add only the id the user confirms to
  `owner.json`'s `owner_ids`, and remove that entry from
  `unknown_senders.json`. Takes effect on the next poll; no restart.
- Session lifetime is unpredictable: early community reports suggested
  roughly 24h, but in production one login has stayed valid for 3+ days.
  When commands report `TOKEN_EXPIRED` / `NO_TOKEN`, ask the user to
  re-scan. With the hook driver, the script's alert loop handles the
  cadence (first notice, hourly repeats, recovery announcement) — don't
  nag on your own schedule on top of it. `TOKEN_STALE` is different:
  a -14 inside the backoff window, meaning the token may self-heal —
  do NOT ask the user to re-scan; treat it as transient and retry
  later.
- Send ledger damage: if `health` reports the send ledger corrupt
  (or `ledger_corrupt.json` exists in the data dir), keyed sends
  fail closed until an operator fixes it. Standard recovery: inspect
  `send_ledger.json`, then move it away — the ledger rebuilds empty
  and sends resume. That move LOSES the dedupe history: every old
  key forgets it was sent, so a retry of an old key may deliver a
  second time. Only do it after checking the audit log
  (`send_audit.jsonl`) for what actually went out, and never
  auto-delete or auto-quarantine the damaged file.
- Hook liveness: the watch script touches `ilink-heartbeat` in the
  hook state dir on every run, and `ilink.py watchdog` (default: 30
  minutes stale) is the dead-man's switch for it — the dispatcher runs it
  every 15 minutes and reports only the first stale sighting and the
  recovery. If the bridge is intentionally stopped, touch
  `ilink-watchdog-off` in the same dir to silence it, and remove the
  flag when the bridge resumes (the flag expires after 24 hours, so a
  forgotten flag cannot silence the watchdog forever — an expired flag
  is reported once as `WATCHDOG_OFF_EXPIRED` and the normal check
  runs). In hybrid mode the watchdog also checks the daemon heartbeat:
  a non-`stopped` daemon status with a heartbeat older than 5 minutes
  reports `WATCHDOG_DAEMON_STALE`. A silent bridge with a fresh
  heartbeat is a healthy idle bridge; a silent bridge with a stale
  heartbeat is a dead hook — check the heartbeat before assuming
  anything else.
- Typing-ticket warmup: cached typing tickets live 9 minutes, so the
  first message after a quiet gap pays one extra getconfig round trip
  (~0.5s) before "typing..." can light. `ilink.py warm-typing`
  refreshes each owner's ticket once it is older than 7 minutes
  (no indicator shown, cache only); the dispatcher runs it every 5
  minutes. It never burns model tokens — getconfig is a plain
  protocol call.
- Hybrid daemon (`ilink.py daemon`, systemd service `ilink-daemon`,
  `Restart=always`): resident poller that lands batches, lights
  typing and commits the cursor; it never wakes the worker and never
  replies. Heartbeat `ilink-daemon-heartbeat` (mtime) + status
  `ilink-daemon-status.json` + log `ilink-daemon.log`, all in the
  state dir. Cutover is install the unit (template in
  `examples/muse-hook/ilink-daemon.service`, keep an edited copy next
  to the data dir — `/etc` does not survive a VM replacement) +
  start the service + the keeper cron; the hook yields automatically.
  Rollback is just `systemctl stop ilink-daemon` + remove the keeper
  cron — the hook resumes polling on its next run (lock free).
  A systemd service does not inherit the agent shell's proxy
  environment: if polling fails with SSL WRONG_VERSION_NUMBER while
  hooks and manual commands poll fine on the same machine, add
  no-auth proxy variables to the unit (never an authenticated proxy
  URL — the password must not land in a unit file), or start the
  daemon from the agent shell with the dispatcher keeping it alive
  (issue #25).
- Keeper (`examples/muse-hook/ilink-keeper.sh`, run by the dispatcher
  every round):
  (a) restores a missing unit from the home backup and starts an
  inactive service; (b) prints `KEEPER_WAKE` when a batch sits in
  pending over 60 seconds with nobody claiming it and no warm worker
  on duty (a cron script cannot call the hook runtime's `wake()`,
  so the wake goes through the cron output into the main chat, where
  the main agent dispatches a worker). Touch
  `ilink-daemon-off` in the state dir to pause leg (a) while the
  bridge is intentionally stopped; remove it to resume.
- Chatlog rotation: `ilink.py rotate-chatlog` (run by the dispatcher,
  monthly) archives
  past-month `chatlog.md` lines into `chatlog-YYYY-MM.md` files and
  keeps current-month lines in place. Reading the last 30 lines of
  `chatlog.md` still works after rotation; the archives exist only
  for manual lookup of older months. Append new lines only through
  `ilink.py append-chatlog` (text via stdin) — it takes the same
  lock rotation holds, so an append can never race rotation's
  read-then-replace and be dropped; never append to `chatlog.md`
  directly.
- The bot only receives messages sent **to the bot**. It cannot read the
  user's main-account chats, contacts, or Moments; the protocol has no
  such endpoints. Do not promise otherwise.
- Media you send (`send-image` / `send-file` / `proactive-image` /
  `proactive-file`) goes through the encrypted CDN upload implemented in
  `ilink.py`; the protocol traps are documented in its comments.
