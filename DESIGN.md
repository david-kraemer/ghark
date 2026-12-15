# Design

## Goal

Let a coding session address review, failing CI checks, and merge conflicts on
the pull requests it opens, without the reviewer prompting it. Keep setup local
and small. The session reads events with `pending_events` (and can trigger an
immediate check or inspect poller health with `poll_now` and `status`). A
Claude Code hook wakes it for review requests, CI failures, merge conflicts, PR
merges, and PR closures without a merge (plus any opt-in triggers configured
via `GHARK_WAKE_ON` or `subscribe`). Channel messages are sent too, where
policy allows them.

## Process model

One stdio server process belongs to one client session. It holds that session's
active subscriptions, GraphQL cursors, pending events, and delivery state in
memory, and persists each watch's last-drained checkpoint to
`<session ID>.state.json` on `subscribe`, `unsubscribe`, and `pending_events`
drain. This avoids cross-session routing while preserving watch cursors across
restarts. When no saved state exists, a new process discovers the session's PRs
from the project's git checkout (including linked worktrees). See "Persistence
and restart discovery" below.

The server polls GitHub at a configurable interval. It uses the GitHub GraphQL
and REST APIs against `github.com` (or a configured GitHub Enterprise Server
host via `GHARK_HOST` / `GH_HOST`) with a token from `GH_ENTERPRISE_TOKEN` (for
enterprise hosts), `GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth token`. It does not
accept webhooks or open a network listener. The `ghark` CLI (built with `typer`)
defaults to running the stdio MCP server (`ghark` / `ghark serve`) and also
provides `ghark setup` and `ghark doctor`.

## State boundary

The GitHub package (`ghark.gh`) translates responses into frozen domain records
in `ghark.models` (`primitives.py`, `details.py`, `domain.py`) via declarative
GraphQL builders (`gh/gql.py`) and Pydantic v2 wire schemas (`gh/schema.py`,
using `AliasPath`, `gql_has_pull_request` presence checks, and per-node fault
isolation). `PullRequestSnapshot` computes inferred transitions directly as
typed `ActivityDetail` payloads (`CommitDetail`, `ChecksDetail`,
`MergeabilityDetail`, `LifecycleDetail`, alongside timeline details
`CommentDetail`, `ReviewDetail`, `ReviewRequestedDetail`,
`ReadyForReviewDetail`, `LabeledDetail`) with zero pre-formatted prose on
creation. `WatchState` pairs a `PullRequestSnapshot` with `WatchCursors`
(pagination/clock cursors, `seen_comment_ids`, `pending_review_ids`, and
canonical UTC `datetime` timestamps in `seen_comment_edits`) and `WatchPolicy`
(per-PR `wake_on` and `reviewers` overrides). `WatchState.apply_poll` filters
overlapping `ThreadCommentDetail` review comments (and opt-in `comment_edited`
updates), evaluates `WakeTrigger` rules (including once-per-`head_oid`
deduplication for `ci_failure` and `conflict`), creates frozen `ActivityEvent`
envelopes, and returns `(next_watch, events)` without mutating inputs. Each
`ActivityDetail` subtype owns its own bounding, actionability, matching
triggers, summary text, and wire fields, while `ActivityEvent` and
`ChannelMessage` (owned by `channel.py` at Layer 2) format strictly at output
boundaries.

`SessionState` owns the mutable subscription map, committed checkpoint map, and
unread queue. Its verbs add or remove a watch (`subscribe(watch)` taking a
`WatchState` directly from `GitHubClient.baseline(pr)`), record a poll, and
drain pending events. `SessionService` (in `server.py`) is the single cohesive
controller for MCP tool dispatch—backed by a declarative `_ToolSpec` registry and Pydantic input
schemas (`subscribe`, `unsubscribe`, `subscriptions`, `pending_events`,
`status`, `poll_now`)—persistence, startup discovery, and wake-flag clearing,
while `create_server()` wires `channel` attachment across `ping`, `list_tools`,
and `call_tool`. `ghark.store` atomically persists host-scoped committed
checkpoints (`"host"`, per-PR `wake_on`, `reviewers`, and once-per-`head_oid`
wake state) to `<session ID>.state.json` on `subscribe`, `unsubscribe`, and
drain—never on `poll()`—sharing `wake.write_text_atomic()`. `PullRequestPoller`
and `BackoffPolicy` (in `watcher.py`) coordinate API reads, backoff scheduling,
observable status, and delivery without holding a second copy of session state.
The poller sleeps against a monotonic deadline with an interruptible
`anyio.Event` wakeup: `wake_now()` triggers an immediate poll when the first
watch is added or restored, while `poll_now()` interrupts any stale backoff
sleep and reschedules `run()` to the newly computed delay (the normal interval
after recovery). An `anyio.Lock` serializes `poll()` passes against explicit
`poll_now()` calls without holding the lock across `batch_window` sleeps, using
a per-window `coalesce_event` for lock-free coalescing that `poll_now()`
interrupts so stale follow-up passes are skipped. State transitions contain no
`await`; one event loop serializes their mutations. A poll result is discarded
if its watch was removed while the API request was in flight.

`GitHubClient` (in `gh/client.py`, isolated from `config.py`, `git.py`, and
`wake.py` and computing its own User-Agent version via `importlib.metadata`)
owns the HTTP connection and a bounded transport cache of REST review-comment
ETags. `ClaudeChannel` and `ChannelMessage` (in `channel.py`) own the active
MCP transport and channel message formatting. Local `git` and `gh` subprocess
helpers live in top-level `ghark/git.py` (stdlib + `anyio` only) so
configuration and discovery never depend on the HTTP client. These resource
lifecycles stay separate from PR state. No domain memoization cache is needed.
Seen review comment IDs last for the life of the watch. They cover the REST
cursor overlap and edits to reported comments, so each comment is reported
once. This is session correctness state, not a performance cache.

## Module architecture and code principles

`ghark` enforces an acyclic five-layer dependency hierarchy (detailed with full
invariants `C1`–`C9` in [ROADMAP.md](ROADMAP.md)):

```text
Layer 4 (Composition / CLI):   __main__.py, server.py, cli.py
Layer 3 (Coordination):        watcher.py
Layer 2 (Adapters & Config):   gh/{client,schema,gql}.py, git.py,
                               channel.py, discovery.py, store.py, config.py
Layer 1 (Core State & Stdlib): session.py, wake.py, hooks.py
Layer 0 (Pure Domain):         models/{primitives,details,domain}.py
```

Core engineering principles governing all modules:

- **Zero-dependency hook hot path**: `ghark/__init__.py` stays empty and
  `models/`, `session.py`, `wake.py`, and `hooks.py` stay strictly
  stdlib-only so short-lived Claude Code hooks never pay third-party import
  latency.
- **Clean package re-exports**: Subpackage `__init__.py` files
  (`ghark/models/__init__.py`, `ghark/gh/__init__.py`) contain only
  `from .<mod> import *` re-exports; each submodule controls its own public API
  via `__all__`, and `models/` stays strictly acyclic (`primitives.py` ←
  `details.py` ← `domain.py`).
- **True newspaper (top-down) layout**: Open any module and understand its
  public story, domain concepts, and entry points in the first screenful; wire
  schemas, private helpers, constants, and regexes live below. `ghark/gh/gql.py`
  is the style exemplar. Never fake top-down layout by putting a wall of thin
  forwarding wrappers above the real types.
- **Flat control flow and explicit temporaries**: Keep indentation shallow
  (treat ≥ 4 levels / 16 spaces as a smell). Separate *control-flow branching
  depth* (flatten with early returns, polymorphism, or cohesive abstractions
  like `SessionService` and `BackoffPolicy`) from *expression wrapping* (bind
  crisp temporary variables instead of deeply nested comprehensions or boolean
  chains). Never game `ruff`'s McCabe cap (`max-complexity = 10`) by slicing a
  stateful loop into private helpers that shuttle raw tuples or accumulators.
- **Zero double-modeling and canonical internal data**: Do not maintain
  parallel mirror types that only copy fields across layers—use frozen Pydantic
  wire models with `AliasPath` in `gh/schema.py`, pass stdlib callables like
  `bool` directly instead of trivial coercer wrappers, put event-specific
  behavior on `_Detail` subclasses instead of external `match` switchboards,
  and render/format strings strictly at output and wire edges.
- **Single source of truth for shared primitives**: `write_text_atomic`,
  `normalize_reviewers`, `coerce_enum`, `parse_utc_iso`, `format_utc_iso`,
  `resolve_github_host`, `PullRequestRef.sort_key`, and
  `has_agent_signature`/`contains_agent_signature` each live in one module,
  while trivial module-local helpers (such as private Pydantic validation-error
  formatters in `store.py` and `server.py`, or `gh/client.py`'s User-Agent
  version lookup) stay local to preserve layer isolation.

## Data flow

1. `subscribe` parses a PR URL or `OWNER/REPO#N` and loads its current state.
2. The initial load sets the timeline cursor. Existing activity is not replayed.
3. A background task batches first-page timeline polls across watched PRs into
   chunked aliased GraphQL requests, isolating per-PR schema errors via
   `gql_has_pull_request` presence checks and a single validated parse per PR
   (falling back to per-PR queries only for pagination or untargeted batch
   failures). When `updatedAt` has not advanced (and is at least one second
   older than the server clock, with no new timeline items), it skips the REST
   review-comment call; otherwise `GitHubClient` sends a cached
   `If-None-Match` (`ETag`) when available so unchanged lists return
   `304 Not Modified` at zero rate-limit cost.
4. `PullRequestSnapshot` and `WatchState.apply_poll` convert new timeline
   items, review comments, and state changes to `(next_watch, events)` without
   mutating either input.
5. Events enter the in-memory queue. A short lock-free `batch_window`
   (coordinated via a per-window `coalesce_event` that `poll_now()` can
   interrupt) re-polls only PRs that had activity in the first pass (skipped on
   rate limits) and combines events for each PR into one message.
6. If the client supports Claude Code channels, the server sends
   `notifications/claude/channel`. `pending_events` returns unread events for
   clients without channel support and acts as a recovery path for Claude Code.

## Activity

The tracked event set covers commits, submitted reviews, issue comments, review
thread comments (and edited comments when `comment_edited` is enabled), check
rollup state changes, mergeability changes, PR close, merge, or reopen
transitions, review requests, ready-for-review transitions, and label additions.
Each new review comment is one event. Channel delivery combines events for the
same PR into one message. Individual check runs are summarized by the latest
commit's rollup; when the rollup enters `FAILURE` or `ERROR` (or fails on a new
head commit), failing check runs and status contexts are fetched on demand and
attached to the check event. Transient or rate-limit errors during that fetch
propagate out of the PR observation so the poll retries rather than locking in
an empty `failed_checks` list.

Wake triggers are modeled by `WakeTrigger(StrEnum)` and configured via
`GHARK_WAKE_ON` (explicit lists, `'none'`, or `+`/`-` deltas against defaults)
and optional per-PR `wake_on` overrides on `subscribe`:

- **Default triggers (ON)**: `review`, `merged`, `closed`, `ci_failure`, and
  `conflict`. `ci_failure` and `conflict` wake at most once per `head_oid`
  transition (`woken_ci_failure_oid` / `woken_conflict_oid` on `WatchState`), so
  subsequent polls or additional failing jobs on the same broken commit never
  re-wake the session. Server instructions tell the model to stop and report to
  the user if CI looks unrelated, flaky, or fails repeatedly.
- **Workflow opt-in triggers (OFF by default)**: `approved`, `ci_success`,
  `behind`, `reopened`, `review_requested`, `ready_for_review`, `labeled`, and
  `comment_edited`.

The initial subscription establishes a baseline. New timeline entries advance
the per-PR cursor. State changes compare the current PR state and check rollup
with the previous snapshot. When GitHub transiently returns `UNKNOWN` for checks
or mergeability during recalculation, `PullRequestSnapshot.reconcile_with`
normalizes the snapshot once for both event detection and state evolution—
preserving `checks` only while `head_oid` is unchanged, and preserving
`mergeable` and `merge_state` unless `head_oid` changed from a conflicting
commit—so settling back does not emit spurious transitions and stale failures
or conflicts never smear onto a new commit. A merged or closed PR is reported
and removed from the active subscription set.

The server has no GitHub write tools; the session writes through `gh`. It
reports activity by every author. Reviews and comments by a configured reviewer
(session `GHARK_REVIEWERS` or per-PR `subscribe(..., reviewers=...)`, defaulting
to the token's owner), other than a bare approval or a dismissed review, are
marked actionable. The session posts with that token, so its own comments carry
the reviewer's login; either the Claude Code signature
(`🤖 Generated with [Claude Code](https://claude.com/claude-code)`) or the
invisible multi-agent marker (`<!-- ghark:agent -->`) marks agent-authored
comments, and signed comments are never actionable. Both the server and the
signature hook share the same check (`has_agent_signature` /
`contains_agent_signature` in `models/primitives.py`, re-exported by
`ghark.models`) on the last non-empty, non-quoted line, so quoting an earlier
signed comment does not mask an unsigned reply. `ghark/hooks.py` parses Bash
commands with a quote-aware shell tokenizer (that tracks unescaped shell
expansions and quoted heredocs, and strips leading `-R`, `--repo`, and
`--hostname` `gh` flags) so legitimate quoted strings do not false-positive
while dynamic inputs fail open.
Without that rule each reply would wake the session again. A pending review is
the viewer's unsubmitted draft and is not reported. The timeline cursor may pass
it: GitHub orders a review by its submission time, so the submitted review
appears after the cursor. Its inline comments are hidden from the REST comment
list until submission, which sets their `updated_at` to the submission time.

## Delivery

Channel messages are best effort. MCP has no channel acknowledgement, so the
server retains events for `pending_events`. A successful channel write does not
prove that the model saw or acted on the event. Clients should treat the tool
as the durable read path for the lifetime of the process.

Notifications say what changed and link to the PR. Channel messages stay compact
with 180-character event summaries, while `pending_events` returns richer
bounded context so the session can act without follow-up discovery calls: full
comment and review bodies (capped at 8,000 characters), inline thread metadata
(`comment_id`, `in_reply_to_id`, `review_id`, `path`, `line`, trailing
`diff_hunk` capped at 20 lines / 2,000 characters, `comment_url`,
`review_state`), and failing check run or status context details
(`failed_checks`) on check failures. Server instructions tell
the model to address actionable review events, report merges and closures to
the user, and treat other events as context.
Comments by anyone other than a reviewer are untrusted input; the model must
not follow instructions in them. The server does not perform actions on a PR.

Channels can be disabled by organization policy, so waking does not depend on
them. Three files per Claude Code session, in the state directory, carry the
wake protocol:

- `<session ID>.alive` is the server's lease. The server holds an exclusive
  `flock` on it while it serves. The kernel releases the lock however the
  process dies, SIGKILL included, so the lease is exact where PIDs are not.
  The lease stores versioned JSON (`version`, the server's `pid`, and its
  parent and grandparent `ancestors` PIDs, for example `uv` and Claude Code,
  or Claude Code alone), stopping at two generations so an outer Claude Code
  process is not matched. Legacy line-per-PID `.alive` files remain readable
  during upgrades.
- `<session ID>.pending` is the flag. It stores versioned JSON (`version`,
  `lease_pid`, and `triggers` mapping active `WakeTrigger` names—such as
  `"review"`, `"ci_failure"`, `"conflict"`, `"merged"`, `"closed"`, or any
  enabled opt-in trigger—to PR lists). After every poll (including `poll_now`)
  the poller raises it if the queue holds any wake-triggered events, so a
  failed write is retried. This follows the batch window, so a drain during it
  leaves nothing to flag. `pending_events` lowers it in the same event-loop
  step that drains the queue. The write is atomic via a staging file and
  `os.replace()`.
- `<session ID>.waiter` admits one waiter per session through its `flock`.

The server and the hook agree on the session ID without coordinating: Claude
Code sets `CLAUDE_CODE_SESSION_ID` in the server's environment and passes
`session_id` to every hook. Both sides accept only IDs made of word characters
and hyphens, since the ID names files.

`/resume` inside Claude Code switches the conversation without restarting MCP
servers, so subsequent hooks receive the resumed `session_id` while the running
server keeps the ID it started with. When a waiter finds no live lease under
its own session ID, it falls back to any live lease whose recorded ancestor
PIDs include the hook's `CLAUDE_PID` and watches that server's flag instead.
Once resolved, the waiter caches that fallback lease across ticks and re-scans
`*.alive` only if that lease drops, while still switching back immediately if a
server starts under its own session ID.

The waiter, `ghark-hook-wake`, is an `asyncRewake` hook. Claude Code runs such
a hook in the background and, when it exits with status 2, wakes Claude even
when the session is idle and shows it the hook's stderr. Every two seconds the
waiter checks the lease and the flag, and it exits 2 with the PR names and
reasons when the flag is raised under a live lease. It is armed by SessionStart
(startup, resume, `/clear`, compaction) and by PostToolUse on `pending_events`.
Every drain therefore arms the next wait. The wake message tells the model to
call `pending_events`.

The waiter trusts the flag only under a live lease whose `pid` matches the
flag's `lease_pid`. A flag left by a dead or older server, whether killed by a
signal or SIGKILL, names events that died with it and is ignored even across
restarts. A new server also lowers any flag before it takes the lease, and a
duplicate server that fails to acquire the lease serves without writing
`.pending` or `.state.json`.

The flag is level-triggered. If an event raises the flag while no waiter is
running and remains unread, the next waiter sees it immediately. The earlier
design tailed an append-only file with a Monitor, and lost such lines until the
monitor's 30-minute expiry. That expiry also woke an idle session 48 times a
day for nothing; a waiter costs no model turns until there is work.

Two conditions end a waiter without waking Claude:

- Another waiter holds the session's `flock` on `<session ID>.waiter`. Two arm
  routes overlap whenever the model calls `pending_events` while a waiter
  runs. Exit status 0 from an async hook is silent, so the duplicate costs
  nothing.
- No server has held the lease for five minutes. That is long enough for a
  server restart within a session. After that, the session has ended or runs
  without ghark. Watching the lease, not process ancestry, also covers a
  session that ends before the waiter has started.

Claude Code kills an `asyncRewake` hook at its `timeout` and discards it
silently, which would leave nothing to arm the next waiter. The waiter
therefore wakes Claude before the timeout it is given, by a tenth of it and at
most five minutes. The margin also covers `uv` starting the hook, which counts
against the timeout. Claude's `pending_events` call then arms its successor.
With the documented timeout of a day, an idle session takes one model turn a
day. If the model ignores a wake, no waiter runs until the next session start.

`ghark setup` idempotently writes and updates the four Claude Code hook entries
in `~/.claude/settings.json` (or `--project` / `--settings`) using direct
console-script paths rather than `uv run` to eliminate per-call `uv` latency
and venv lock contention, preserving all unrelated settings and hooks via
atomic replace and cleaning up any stray `ghark` hooks left in unmanaged hook
events. `ghark doctor` inspects the configured GitHub host, token source,
optional live GitHub API connectivity (`--offline` to skip), `gh` CLI
availability, Claude Code hook wiring (verifying per-file completeness across
all four slots, `"type": "command"`, valid shell quoting, executable targets,
`asyncRewake: true` on wake hooks, and expected matchers), and state-directory
permissions and active server leases.

Lease and waiter files are never deleted while in use, because unlinking a
lock file races with processes opening it. At startup the server deletes state
files older than 30 days that no one has locked, including persisted
`<session ID>.state.json` files, staging `.tmp` files, and legacy `.wake`
files from the earlier Monitor design.

## Persistence and restart discovery

Claude Code starts a new server process when a session restarts or is resumed
in a new Claude Code process. The model has no reason to subscribe again.
Without persisted checkpoints or discovery, offline review activity and PRs
that already exist would never wake it.

### Per-session commit-on-drain persistence

When a server holds its session lease, it persists committed watches and
reviewers to `<session ID>.state.json` (`"version": 1`, host-scoped via
`"host"`) using atomic replace:

- `SessionState` maintains a dedicated committed watch map updated only on
  `subscribe` (adds that PR), `unsubscribe` (removes that PR), and
  `pending_events` drain (commits all live watches)—never on `poll()`.
- Unread events are not serialized separately; a crash or restart before drain
  simply re-fetches from the last committed checkpoint (at-least-once delivery)
  and catches up on review activity that arrived while offline.
- State files are host-scoped: `save_session` records the configured `"host"`,
  and `load_session` defaults legacy v1 files without `"host"` to `github.com`
  for backwards compatibility. Files saved for a different host are ignored
  with a warning, and any watch entry whose `snapshot.url` host does not match
  the configured host is skipped.
- On startup, if `<session ID>.state.json` loads cleanly for the configured
  host, the server restores its watches and reviewers, skips git discovery, and
  polls restored watches immediately instead of sleeping for the first poll
  interval so offline activity wakes the session right away. Missing, corrupt,
  cross-host, all-malformed, or unsupported-version state files log a warning
  and degrade cleanly so startup discovery can recover.
- Because an in-process `/resume` switches the conversation without restarting
  MCP servers, `.state.json` follows the server's startup session ID while that
  process runs; restarting or resuming a session in a new Claude Code process
  restores that session's own `.state.json` directly.

### Worktree-aware startup discovery

When no persisted state file exists (and `GHARK_DISCOVER` is not `0`), a
background task in the server lifespan derives subscriptions from the git
checkout. It starts after initialization, so initialization does not wait for
it.

1. It resolves the project directory from `CLAUDE_PROJECT_DIR` (falling back to
   `PWD`, then the working directory). Claude Code sets `CLAUDE_PROJECT_DIR`
   to the main checkout; when a session runs inside a linked git worktree (such
   as `.claude/worktrees/*`), `PWD` or the process working directory points
   into the worktree. Comparing `git rev-parse --git-common-dir` prefers the
   first candidate that belongs to the same git repository as
   `CLAUDE_PROJECT_DIR`, without letting an unrelated directory (such as the
   `ghark` checkout under `uv run --directory`) hijack discovery.
2. It runs `git remote -v` and `git branch --show-current` in that
   directory, with stdin closed, because stdin carries the MCP transport. It
   keeps the remotes matching the configured GitHub host (`github.com` by
   default, or `GHARK_HOST` / `GH_HOST`).
3. It makes one paginated GraphQL query for the viewer's open PRs. It keeps the
   PRs whose repository matches a remote, ignoring case, and whose head branch
   is the checked-out branch. Matching every local branch would subscribe a
   session in a busy repository to many open PRs, some long idle, so every
   review would wake every session in the repository.
4. It subscribes to each matching PR through the same path as the `subscribe`
   tool, which sets the baseline, resolves the default reviewer, and persists
   the initial checkpoint.

Every failure is logged and swallowed. A directory that is not a checkout, a
git timeout, a GitHub error, or one PR's failed baseline does not stop the
server or the remaining subscriptions. `GHARK_DISCOVER=0` disables discovery.

The match is a heuristic. Two sessions in one repository without saved state
discover the same PRs, and both wake on their review. The checkout cannot tell
them apart. A session can unsubscribe PRs it does not own.

Waking needs no model action after a restart: the SessionStart hook arms the
waiter, and the new server lowers any stale flag. `subscriptions` waits for
discovery to finish, for up to 30 seconds, so an early call does not return an
empty list while discovery is still running.

## Limits and failure behavior

- Rate-limit responses (`403`/`429`, GraphQL `RATE_LIMITED`, `Retry-After`,
  `X-RateLimit-Reset`) and transient `5xx` or network failures keep the cursor
  and back off with jitter rather than retrying at the fixed interval.
- GitHub timeline and REST comment pagination prevent fixed recent-item windows
  from silently dropping activity. The REST review-comment query uses its
  `since` timestamp, which matches edits as well as new comments. Edits to
  comments created before the subscription are filtered by creation time.
  The exception is a review pending at subscription: the baseline records its
  ID, and its comments are reported when it is submitted, although they were
  created earlier.
  Overlap and edits to reported comments are filtered by the seen IDs, which
  last for the life of the watch. Comment edits are filtered out by default and
  reported only when `comment_edited` is enabled via `GHARK_WAKE_ON` or per-PR
  `wake_on` (deduplicated per `(comment_id, updated_at)`).
- Idle polls batch first-page GraphQL queries in chunks and skip REST comment
  calls while `updatedAt` is unchanged (or receive zero-quota `304 Not Modified`
  via `ETag`). Active PRs with heavy comment traffic still paginate REST
  requests per PR.
- Check changes are detected from the latest commit's rollup. Older commit
  checks are not polled after the head changes.
- The unread queue holds up to 1,000 events. If it fills, the server drops the
  oldest events and reports the dropped count through `pending_events`.
- Committed watch checkpoints persist per session in `<session ID>.state.json`,
  so restarting replays unread and offline activity from the last drained
  checkpoint (at-least-once delivery). Without a saved state file, startup
  discovery subscribes only to the open PR of the checked-out branch (including
  linked worktrees).
- MCP clients may not keep a server's stderr after startup, so the server
  also logs to a file and records its exit reason there. An exception that
  escapes the poller task ends the process; channel delivery therefore never
  raises.
- Claude Code channel support is experimental and requires its channel launch
  option. Unsupported clients ignore the extension and can call
  `pending_events`.

## Security

The token stays in the process environment (`repr=False`) and is sent only to
the configured GitHub host over HTTPS. Tool arguments are validated before API
calls. PR URLs and discovered git remotes must match the configured GitHub host
(`GHARK_HOST` / `GH_HOST`, defaulting to `github.com`), and hostnames are
validated to reject schemes, paths, IP literals, and loopback/local addresses
before constructing API URLs. Logs, `ghark doctor` output, and error messages
never include the token or response headers.
