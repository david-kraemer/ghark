# Design

## Goal

Let a coding session address review comments, failing CI checks, and merge
conflicts on the pull requests it opens without being prompted. Keep setup
local and small. The session reads events with `pending_events` (and can trigger
an immediate check or inspect poller health with `poll_now` and `status`). A
Claude Code hook wakes it for configured triggers, and channel messages are sent
where policy allows them.

## Process model

One stdio server process belongs to one client session. It holds that session's
active subscriptions, GraphQL cursors, pending events, and delivery state in
memory, and persists each watch's last-drained checkpoint to
`<session ID>.state.json` on `subscribe`, `unsubscribe`, and `pending_events`
drain. This avoids cross-session routing while preserving watch cursors across
restarts. When no saved state exists, a new process discovers the session's PRs
from the project's git checkout (including linked worktrees).

The server polls GitHub at a configurable interval over GraphQL and REST against
`github.com` (or a configured GitHub Enterprise Server host via `GHARK_HOST` /
`GH_HOST`) with a token from `GH_ENTERPRISE_TOKEN` (for enterprise hosts),
`GH_TOKEN`, `GITHUB_TOKEN`, or `gh auth token`. It does not accept webhooks or
open a network listener. The `ghark` CLI defaults to running the stdio MCP
server (`ghark` / `ghark serve`) and also provides `ghark setup` and
`ghark doctor`.

## Architecture and invariants

`ghark` enforces an acyclic five-layer dependency hierarchy; imports point only
downward:

```text
Layer 4 (Composition / CLI):   __main__.py, server.py, cli.py
Layer 3 (Coordination):        watcher.py
Layer 2 (Adapters & Config):   gh/{client,schema,gql}.py, git.py,
                               channel.py, discovery.py, store.py, config.py
Layer 1 (Core State & Stdlib): session.py, wake.py, hooks.py
Layer 0 (Pure Domain):         models/{primitives,details,domain}.py
```

Permanent architectural invariants:

- **Zero-dependency hook hot path**: `ghark/__init__.py` stays empty, and
  `models/`, `session.py`, `wake.py`, and `hooks.py` import only the standard
  library so short-lived Claude Code hooks never pay third-party import latency.
  Likewise, `git.py`, `config.py`, `discovery.py`, and `cli.py` do not eagerly
  import the HTTP or MCP stacks.
- **Single mutable aggregate and synchronous state transitions**: `SessionState`
  is the sole owner of active watches, committed checkpoints, and the unread
  event queue. All mutating methods (`subscribe`, `configure`, `unsubscribe`,
  `record_poll`, `flush_pending`) are synchronous (`await`-free); one event loop
  serializes mutations, and stale in-flight polls are discarded by watch object
  identity.
- **Immutable boundary values**: Records crossing module boundaries are frozen
  `slots=True` dataclasses with canonical typed fields (enums, UTC `datetime`,
  closed polymorphic detail payloads). Display formatting happens strictly at
  output boundaries (`ActivityEvent`, `ChannelMessage`, wire serializers).
- **Commit-on-drain persistence**: Disk checkpoints advance only on `subscribe`
  (including policy updates, which preserve uncommitted cursors), `unsubscribe`,
  and `pending_events` drain—never during `poll()`.
- **Single agent-signature predicate**: Both the server (`models`) and the
  signature hook (`hooks.py`) share `has_agent_signature` on the last non-empty,
  non-quoted line—matching a standalone Claude Code signature line or a
  trailing `<!-- ghark:agent -->` marker—so quoting an earlier signed comment
  or mentioning the phrase in prose never masks an unsigned human reply.
- **Complexity boundaries on peripheral tooling**: `hooks.py` uses stdlib
  `shlex` with lightweight heredoc extraction as a fail-open advisory guard,
  and `cli.py` sticks to straightforward settings/MCP management and health
  checks rather than growing into a full Bash or config linter.

## State boundary

- `ghark.gh` translates GitHub GraphQL and REST responses into frozen domain
  records in `ghark.models` with per-node fault isolation.
- `PullRequestSnapshot` reconciles transient `UNKNOWN` check and mergeability
  values and computes inferred state transitions directly as typed
  `ActivityDetail` payloads.
- `WatchState` pairs a `PullRequestSnapshot` with `WatchCursors` (pagination,
  review clock, seen comment IDs, pending review IDs, and seen edit timestamps)
  and `WatchPolicy` (per-PR `wake_on` and `reviewers` overrides).
  `WatchState.apply_poll` produces `(next_watch, events)` without mutating
  inputs.
- `SessionState` owns subscriptions, committed checkpoints, and the unread
  queue. `SessionService` (in `server.py`) owns MCP tool dispatch (`subscribe`,
  `unsubscribe`, `subscriptions`, `pending_events`, `status`, `poll_now`),
  persistence, startup discovery, and wake-flag clearing.
- `PullRequestPoller` and `BackoffPolicy` (in `watcher.py`) coordinate API
  reads, interruptible backoff sleeps, lock-free `batch_window` coalescing,
  wake-flag updates, and channel delivery without holding a second copy of
  session state.
- `GitHubClient` (in `gh/client.py`) owns the HTTP connection and a bounded
  REST ETag cache. `ClaudeChannel` (in `channel.py`) owns the active MCP
  transport. Local `git` and `gh` subprocess helpers live in `git.py`.
- Seen review comment IDs last for the life of the watch to cover REST cursor
  overlap and edits; this is session correctness state, not a performance cache.

## Data flow

1. `subscribe` parses a PR URL or `OWNER/REPO#N` and loads its baseline state
   without replaying existing activity. Calling `subscribe` on an already
   watched PR with `wake_on` and/or `reviewers` updates its policy in place
   without resetting cursors or committing unread poll checkpoints; calling it
   without overrides is an idempotent no-op.
2. Background polling batches first-page timeline polls across watched PRs into
   chunked aliased GraphQL requests, isolating per-PR schema errors and falling
   back to per-PR queries only for pagination or untargeted batch failures.
   When `updatedAt` has not advanced (and is at least one second older than the
   server clock, with no new timeline items), it skips the REST review-comment
   call; otherwise `GitHubClient` sends a cached `If-None-Match` (`ETag`) so
   unchanged lists return `304 Not Modified` at zero quota cost.
3. `WatchState.apply_poll` converts new timeline items, review comments, and
   state changes to `(next_watch, events)`.
4. Events enter the in-memory queue. A short lock-free `batch_window` (which
   `poll_now()` can interrupt) re-polls only PRs that had activity in the first
   pass (skipped on rate limits) and combines events for each PR into one
   channel message.
5. If the client supports Claude Code channels, the server sends
   `notifications/claude/channel`. `pending_events` returns unread events for
   clients without channel support and serves as the durable read path for
   Claude Code.

## Activity and wake triggers

Tracked events cover commits, submitted reviews, issue comments, inline review
thread comments (and edited inline review-thread comments when `comment_edited`
is enabled), check rollup state changes (with failing check details fetched on
demand), mergeability changes, PR close/merge/reopen transitions, review
requests, ready-for-review transitions, and label additions. Transient or
rate-limit errors while fetching failing check details propagate so the poll
retries instead of locking in an empty `failed_checks` list.

Wake triggers (`WakeTrigger`) are configured via `GHARK_WAKE_ON` (explicit
lists, `'none'`, or `+`/`-` deltas against defaults) and optional per-PR
`wake_on` overrides on `subscribe`:

- **Default triggers (ON)**: `review`, `merged`, `closed`, `ci_failure`, and
  `conflict`. `ci_failure` and `conflict` suppress repeated wakes for the same
  `head_oid` until checks recover to `SUCCESS` or mergeability clears back to
  `MERGEABLE`; while in-progress checks remain on a failing commit, subsequent
  polls re-query failed checks so newly failing jobs are reported.
- **Workflow opt-in triggers (OFF by default)**: `approved`, `ci_success`,
  `behind`, `reopened`, `review_requested`, `ready_for_review`, `labeled`, and
  `comment_edited`.

Lifecycle and reviewer rules:

- **Snapshot reconciliation**: When GitHub transiently returns `UNKNOWN` for
  checks or mergeability during recalculation, `reconcile_with` preserves
  `checks` while `head_oid` is unchanged, and preserves `mergeable` and
  `merge_state` unless `head_oid` changed from a conflicting commit.
- **Terminal watches**: A merged PR is always removed from active watches after
  reporting. A closed (unmerged) PR is removed unless `reopened` is enabled for
  that watch, in which case it stays watched so a subsequent reopen is detected
  and wakes the session.
- **Actionable events and reviewers**: Reviews and comments by a configured
  reviewer (`GHARK_REVIEWERS`, per-PR `reviewers`, or the token's owner by
  default), other than a bare approval or dismissed review, are marked
  actionable. `approved` and `comment_edited` triggers likewise apply only to
  configured reviewers. Comments ending with Claude Code's signature
  (`🤖 Generated with [Claude Code](https://claude.com/claude-code)`) or
  `<!-- ghark:agent -->` on the last non-empty, non-quoted line are never
  actionable and never fire `approved` or `comment_edited`.
- **Pending reviews**: Unsubmitted draft reviews are not reported; the baseline
  records pending review IDs so their inline comments are reported once
  submitted even if originally created before subscription.
- **Inline comment edits**: `comment_edited` tracks edits to inline
  review-thread comments returned by REST `/pulls/{n}/comments` (deduplicated
  per `(comment_id, updated_at)`). GraphQL `timelineItems(after: cursor)` does
  not re-emit edited issue comments or review bodies, so those edits are not
  tracked.

## Delivery and wake protocol

Channel messages stay compact (180-character event summaries), while
`pending_events` returns bounded context: `wake_triggers`, UTC `timestamp`
when available, full comment and review bodies (capped at 8,000 characters),
inline thread metadata (`comment_id`, `in_reply_to_id`, `review_id`, `path`,
`line`, trailing `diff_hunk` capped at 20 lines / 2,000 characters,
`comment_url`, `review_state`), and `failed_checks` details.
Comments by anyone other than a configured reviewer are untrusted input; the
server never performs write actions on a PR.

Because channels can be disabled by policy, waking uses three per-session files
in the state directory:

- `<session ID>.alive`: exclusive `flock` (inode-verified after acquisition to
  prevent unlink races during sweeps) held for the server's lifetime (released
  automatically by the kernel on exit or `SIGKILL`). Stores versioned JSON
  (`version`, server `pid`, and up to six `ancestors` PIDs, nearest first,
  covering wrapper shims such as `uv`, `mise`, or `direnv`). Legacy
  line-per-PID `.alive` leases from older servers remain readable during
  in-place upgrades.
- `<session ID>.pending`: level-triggered flag raised atomically after polls
  when unread wake triggers exist and lowered on `pending_events` drain. Stores
  versioned JSON (`version`, `lease_pid`, and `triggers` mapping trigger names
  to PR lists). Under a modern JSON lease, the waiter accepts only JSON flags
  matching `lease_pid`. Under a live legacy line-per-PID lease, the waiter
  accepts legacy plain-text flags while continuing to ignore unverified JSON
  flags.
- `<session ID>.waiter`: exclusive `flock` admitting one waiter per session.

`/resume` switches the conversation without restarting MCP servers, so hooks
receive the resumed `session_id` while the server keeps its startup ID. When a
waiter finds no live lease under its own session ID, it falls back to the live
lease whose `ancestors` match `CLAUDE_PID` at the shallowest depth and caches
that lease until it drops or a server starts under its own session ID.

The waiter (`ghark-hook-wake`, an `asyncRewake` hook armed on `SessionStart`
and `PostToolUse` for `pending_events`) checks the lease and flag every two
seconds and exits with status 2 (waking Claude with its stderr message) when a
valid flag is raised. It exits quietly (status 0) if another waiter holds the
lock or no server holds the lease for five minutes. Before its hook `timeout`
expires (by a tenth of the timeout, at most five minutes), it wakes Claude to
call `pending_events` and re-arm.

`ghark setup` idempotently writes `ghark`'s four Claude Code hooks and
registers the `ghark` stdio MCP server (`~/.claude.json` or `./.mcp.json`)
using direct console-script paths, preserving unrelated settings, hooks, and
MCP servers via atomic replace. `ghark doctor` checks the GitHub host, token
source, optional live API connectivity (`--offline` to skip), `gh` CLI, hook
wiring, Claude Code MCP server registration, and state-directory permissions
and active leases.

Lease and waiter files are never unlinked while locked. At startup the server
sweeps unlocked state files older than 30 days (including `.state.json`, `.tmp`,
and legacy `.wake` files).

## Persistence and restart discovery

### Per-session commit-on-drain persistence

When a server holds its session lease, it persists committed watches and
reviewers to `<session ID>.state.json` (`"version": 1`, host-scoped via
`"host"`) using atomic replace:

- Checkpoints update only on `subscribe`, `unsubscribe`, and `pending_events`
  drain—never on `poll()`. Unread events are not serialized; a crash or restart
  re-fetches from the last committed checkpoint (at-least-once delivery).
- Files saved for a different host are ignored with a warning, and watch entries
  whose `snapshot.url` host disagrees with the configured host are skipped.
  Legacy v1 files without `"host"` default to `github.com`.
- On startup, a valid state file restores watches and reviewers, skips git
  discovery, and polls immediately so offline activity wakes the session right
  away. Missing, corrupt, cross-host, or unsupported-version files degrade
  cleanly to startup discovery.

### Worktree-aware startup discovery

When no persisted state file exists (and `GHARK_DISCOVER` is not disabled), a
background lifespan task discovers PRs from the git checkout after server
initialization:

1. Resolves the project directory from `CLAUDE_PROJECT_DIR` (falling back to
   `PWD`, then cwd). If `PWD` or cwd points into a linked git worktree sharing
   `git rev-parse --git-common-dir` with the project directory, discovery uses
   the worktree's branch without letting unrelated directories hijack it.
2. Runs `git remote -v` and `git branch --show-current` (with stdin closed) and
   matches remotes for the configured GitHub host.
3. Queries the viewer's open PRs and subscribes to those matching a remote
   (case-insensitive) and the checked-out branch through the same path as
   `subscribe`.

Failures are logged and swallowed so discovery never blocks or crashes the
server. `subscriptions` waits up to 30 seconds for startup discovery to finish.

## Limits and failure behavior

- Rate limits (`403`/`429`, GraphQL `RATE_LIMITED`, `Retry-After`,
  `X-RateLimit-Reset`) and transient `5xx` / network errors preserve cursors and
  back off with jitter.
- Check changes come from the latest commit's rollup; older commit checks are
  not polled after the head changes.
- The unread queue holds up to 1,000 events, dropping oldest events on overflow
  and reporting the dropped count in `pending_events`.
- The server logs to both stderr and a rotating log file, using a re-entrant-safe
  `os.write` inside signal handlers to record a timestamped, PID-tagged entry
  to both stderr and the log file before re-raising the signal.

## Security

The token stays in process memory (`repr=False`) and is sent only over HTTPS to
the configured GitHub host. Tool arguments are validated before API calls. PR
URLs and discovered git remotes must match the configured host, and hostnames
are validated to reject schemes, paths, IP literals, and loopback/local
addresses (`localhost`, `*.localhost`, `*.local`). Logs, `ghark doctor` output,
and error messages never include the token or response headers.
