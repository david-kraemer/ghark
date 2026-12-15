<p align="center">
  <img src="assets/ghark-logo.png" alt="ghark logo" width="160">
</p>

<h1 align="center">ghark</h1>

<p align="center">
  A local MCP server that wakes your coding session when a pull request needs a response.
</p>

`ghark` lets a coding session respond to review comments, failing CI checks, and
merge conflicts on the pull requests it opens without being prompted. When a
reviewer comments or checks fail, the session wakes, makes the changes, pushes,
and replies. It runs locally as a stdio MCP server—no webhooks, public host, or
shared daemon required.

## Design principles

- **Session-scoped and local**: One stdio server process belongs to one client
  session. It owns its subscriptions, cursors, pending events, and delivery
  state in memory, polls GitHub over GraphQL and conditional REST, and exits
  when the session ends. No inbound network listener or cross-session routing is
  needed.
- **At-least-once durability via commit-on-drain**: Disk checkpoints advance
  only when subscriptions change (`subscribe`, `unsubscribe`) or events are
  consumed (`pending_events`)—never during background polling. Unread events are
  never serialized; after a crash or restart, `ghark` resumes from the last
  committed checkpoint so offline activity is not lost.
- **Reliable waking beyond channels**: Because MCP channels may be unavailable
  or disabled by policy, `ghark` pairs compact channel notifications with a
  durable `pending_events` read path and a kernel-enforced `flock` wake protocol
  that wakes idle Claude Code sessions, survives `/resume`, and releases
  automatically on exit or `SIGKILL`.
- **Read-only, host-pinned, and reviewer-scoped**: `ghark` never writes to a
  pull request. Only configured reviewers trigger actionable wakes; comments
  from anyone else are treated as untrusted input. Tokens remain in memory and
  are sent only over HTTPS to the validated GitHub host.
- **Layered boundaries and a fast hook hot path**: A five-layer acyclic package
  structure keeps pure domain types, session state, and short-lived Claude Code
  hooks on the Python standard library alone, avoiding third-party import
  latency on every hook invocation. State transitions are immutable at module
  boundaries and serialized synchronously through a single session aggregate.

## Requirements

- Python 3.12 or later
- A POSIX OS (macOS or Linux; uses `fcntl.flock` and `ps`)
- A GitHub personal access token in `GH_TOKEN` or `GITHUB_TOKEN` (or
  `GH_ENTERPRISE_TOKEN` for GitHub Enterprise Server), or an active `gh` login
  (`gh auth token` is used as a fallback)
- `uv` to install and run the server
- Claude Code for wake hooks and optional channel delivery; other MCP clients
  (such as Google Antigravity with Gemini, or Codex) can use `poll_now`,
  `pending_events`, and `status`

The token needs read access to the repositories and pull requests you watch.
Fine-grained tokens need **Pull requests: read-only**, **Contents: read-only**,
and read access to checks and commit statuses.

## Quick start

Install the project in editable mode:

```sh
uv sync
```

### Claude Code

Install `ghark`'s Claude Code hooks and register the stdio MCP server
automatically:

```sh
uv run ghark setup
```

Verify your GitHub authentication, `gh` CLI, hook wiring, MCP server
registration, and state directory:

```sh
uv run ghark doctor
```

Or add `ghark` to Claude Code manually via `claude mcp add`:

```sh
claude mcp add --scope user ghark -- uv run --directory /path/to/checkout ghark
```

To enable channel delivery in Claude Code, start the session with the channel
server enabled:

```sh
claude --dangerously-load-development-channels server:ghark
```

Custom channels are a Claude Code preview feature. Without the channel flag, the
tools and wake hooks still work and events remain available through
`pending_events`.

### Google Antigravity (Gemini)

Register `ghark` as a stdio MCP server in `~/.gemini/config/mcp_config.json`
(global across Antigravity CLI, App, and IDE sessions) or inside a plugin's
`mcp_config.json`:

```json
{
  "mcpServers": {
    "ghark": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/checkout", "ghark"]
    }
  }
}
```

You can also point `"command"` directly at `/path/to/checkout/.venv/bin/ghark`
and pass optional `"env"` overrides (such as `GHARK_HOST`, `GHARK_REVIEWERS`, or
`GHARK_WAKE_ON`). Once connected, Antigravity automatically exposes all six
`ghark` tools to Gemini.

Antigravity does not use Claude Code's `asyncRewake` hooks or MCP channel
pushes, so there are two ways to run the review loop:

- **On-demand**: Ask Gemini to call `poll_now` followed by `pending_events` (or
  `status`) whenever you want an immediate check.
- **Periodic autonomous checks**: Use Antigravity's `/schedule` command to
  periodically prompt Gemini to call `pending_events` (or `poll_now` +
  `pending_events`) and address any new review comments, CI failures, or merge
  conflicts while the session stays open.

To keep Gemini's own PR comments and reviews from waking the loop when posting
with your GitHub token, add a workspace or global rule in `GEMINI.md` (or
`.agents/rules/`) instructing the agent to end every PR comment or review it
posts with the invisible marker `<!-- ghark:agent -->` on the last non-empty,
non-quoted line.

### Codex

Add a stdio server entry to `~/.codex/config.toml`:

```toml
[mcp_servers.ghark]
command = "uv"
args = ["run", "--directory", "/path/to/checkout", "ghark"]
```

Codex does not receive MCP channel pushes. Ask it to call `poll_now` followed by
`pending_events` when you want to check for new activity immediately.

## CLI commands

Running `ghark` with no subcommand (or `ghark serve`) starts the stdio MCP
server. Two additional subcommands manage setup and diagnostics:

- `ghark setup` idempotently installs or updates `ghark`'s four Claude Code hook
  entries in `~/.claude/settings.json` and registers the `ghark` stdio MCP
  server in `~/.claude.json` using direct console-script paths (avoiding
  per-call `uv run` overhead), preserving all unrelated settings, hooks, and MCP
  servers via atomic writes.
  - `--project`: target `./.claude/settings.json` and `./.mcp.json` instead of
    user config
  - `--settings PATH`: target an explicit settings JSON file (hooks only)
  - `--timeout SECONDS`: wake hook timeout in seconds (default `86400`)
  - `--dry-run`: print resulting hook and MCP config without writing
- `ghark doctor` checks the configured GitHub host, token resolution source,
  live GitHub API connectivity, `gh` CLI availability, hook wiring, Claude Code
  MCP server registration, and state-directory permissions and active leases.
  - `--project` / `--settings PATH`: choose which config files to inspect
  - `--offline`: skip the live GitHub API check

## MCP tools

- `subscribe` watches its `pr` argument (a GitHub PR URL or `OWNER/REPO#N`) and
  loads a baseline snapshot without replaying existing activity. Calling
  `subscribe` on an already-watched PR with `wake_on` and/or `reviewers` updates
  its policy in place without resetting cursors or committing unread
  checkpoints; calling it without overrides is an idempotent no-op.
  - `wake_on`: explicit trigger list/CSV (e.g. `"review,merged,ci_failure"` or
    `"none"`) or `+`/`-` deltas against the current/session default (e.g.
    `"+approved,-conflict"`)
  - `reviewers`: list of GitHub logins whose comments are actionable on that PR
- `unsubscribe` takes the same `pr` argument and stops watching it.
- `subscriptions` lists this process's active PRs, waiting up to 30 seconds for
  startup discovery to finish.
- `pending_events` drains unread events with bounded context (`wake_triggers`,
  UTC `timestamp`, comment and review bodies capped at 8,000 characters, inline
  thread metadata and trailing `diff_hunk` capped at 20 lines / 2,000
  characters, and failing check names and URLs), commits watch checkpoints to
  disk, lowers the wake flag, and reports any events dropped at the queue limit.
- `status` inspects watched PR snapshots, effective `wake_on` and `reviewers`,
  pending and dropped event counts, pending wake triggers, and poller backoff or
  rate-limit state.
- `poll_now` immediately runs a single non-coalesced poll across all watched PRs
  (interrupting any active coalescing window or backoff sleep) and returns a
  summary (`polled_prs`, `new_events`, `pending_events`, `next_delay_seconds`,
  `rate_limited`).

Tracked activity covers commits, submitted reviews, issue comments, inline
review-thread comments (and edited inline review-thread comments when
`comment_edited` is enabled), check rollup state changes (with failing check
details fetched on demand), mergeability changes, PR close/merge/reopen
transitions, review requests, ready-for-review transitions, and labels. Merged
PRs always leave the active watch list after reporting; closed PRs leave the
watch list unless `reopened` is enabled for that watch.

## Wake triggers and reviewer scoping

An event is *actionable* when it is a review, issue comment, or inline
review-thread comment by a configured reviewer, other than a bare approval or
dismissed review. Reviewers come from `GHARK_REVIEWERS` (comma-separated),
per-PR `subscribe(..., reviewers=...)`, or by default the token's owner.

Because agents post with the user's token, their replies carry the reviewer's
login. Both the server and the signature hook share a single predicate checking
the last non-empty, non-quoted line of a comment: if it is Claude Code's
signature (`🤖 Generated with [Claude Code](https://claude.com/claude-code)`) or
the invisible multi-agent marker `<!-- ghark:agent -->`, the comment is never
actionable and never fires `approved` or `comment_edited`. Quoting an earlier
signed comment or mentioning the phrase in prose never masks an unsigned human
reply.

Configured wake triggers raise the session's wake flag whenever matching events
are unread. Configure session defaults with `GHARK_WAKE_ON` (an explicit list,
`none`, or `+`/`-` deltas such as `+approved,-conflict`) or override per PR via
`subscribe`:

| Tier | Triggers | Default | Notes |
|---|---|---|---|
| **Core & autonomous action** | `review`, `merged`, `closed`, `ci_failure`, `conflict` | **ON** | `ci_failure` and `conflict` suppress repeated wakes on the same `head_oid` until checks recover to `SUCCESS` or mergeability clears to `MERGEABLE`; newly failing jobs on a commit with checks still in progress continue to be reported. |
| **Workflow opt-in** | `approved`, `ci_success`, `behind`, `reopened`, `review_requested`, `ready_for_review`, `labeled`, `comment_edited` | **OFF** | Enable via `GHARK_WAKE_ON` or per-PR `subscribe(..., wake_on=...)`. `approved` and `comment_edited` apply only to configured reviewers; `reopened` keeps closed PRs watched until reopened. |

Additional lifecycle rules:

- **Pending reviews**: Unsubmitted draft reviews are ignored; baselines record
  pending review IDs so their inline comments are still reported once submitted,
  even if drafted before subscription.
- **Inline comment edits**: `comment_edited` tracks edits to inline
  review-thread comments returned by REST `/pulls/{n}/comments` (deduplicated
  per `(comment_id, updated_at)`). GraphQL timeline pagination does not re-emit
  edited issue comments or review bodies, so those edits are not tracked.
- **Untrusted input**: Comments from anyone other than a configured reviewer are
  never a default-on wake trigger and should be treated as untrusted input.

## How it works

### Polling, coalescing, and resilience

Background polling batches first-page timeline queries across watched PRs into
chunked aliased GraphQL requests, isolating per-PR errors and falling back to
per-PR queries only for pagination or untargeted batch failures. When a PR's
`updatedAt` has not advanced (and is at least one second older than the server
clock, with no new timeline items), `ghark` skips the REST review-comment
request; otherwise it sends a cached `If-None-Match` (`ETag`) header so
unchanged threads return `304 Not Modified` at zero quota cost.

Events enter an in-memory queue (bounded at 1,000 events; oldest events drop on
overflow and `pending_events` reports the dropped count). A short lock-free
`batch_window` re-polls only PRs that had activity in the first pass (skipped
under rate limits and interruptible by `poll_now`) so bursty activity coalesces
into a single compact channel notification (180-character event summaries) while
`pending_events` preserves the full bounded context.

Failure and edge-case handling:

- **Transient `UNKNOWN` reconciliation**: While GitHub recalculates checks or
  mergeability after a push, transient `UNKNOWN` values preserve the last known
  `checks` for the same `head_oid` and preserve `mergeable`/`merge_state` unless
  `head_oid` moved off a conflicting commit.
- **On-demand failed checks**: Check changes come from the latest commit's
  rollup; transient or rate-limit errors while fetching failing check details
  propagate so the poll retries rather than locking in an empty `failed_checks`
  list.
- **Rate limits and transient errors**: `403`/`429`, GraphQL `RATE_LIMITED`,
  `Retry-After`, `X-RateLimit-Reset`, and `5xx`/network failures preserve
  cursors and back off with jitter.

### Persistence and worktree-aware discovery

When the server holds its session lease, it atomically persists committed
watches and reviewers to `<state directory>/<session ID>.state.json`
(host-scoped, versioned JSON).

- **Restore on startup**: If a valid state file exists for the configured host,
  the server restores those watches, skips git discovery, and polls immediately
  so review comments or CI failures that arrived while offline wake the session
  right away. Missing, corrupt, cross-host, or unsupported-version files degrade
  cleanly to startup discovery.
- **Worktree-aware discovery**: When no saved state exists (and `GHARK_DISCOVER`
  is not disabled), a background startup task resolves the project directory
  from `CLAUDE_PROJECT_DIR` (falling back to `PWD`, then cwd). If `PWD` or cwd
  points into a linked git worktree sharing `git rev-parse --git-common-dir`
  with the project directory (such as `.claude/worktrees/*`), discovery uses the
  worktree's branch without letting unrelated directories hijack it. It matches
  git remotes against the configured host and subscribes to the viewer's open
  PRs for that branch.

Set `GHARK_DISCOVER=0` to disable startup discovery. Two sessions in the same
repository without saved state discover the same branch's PRs; use `unsubscribe`
or `GHARK_DISCOVER=0` to separate them.

### Wake protocol and Claude Code hooks

To wake idle Claude Code sessions even when MCP channels are disabled, `ghark`
uses three per-session files in the state directory (`$XDG_STATE_HOME/ghark`,
defaulting to `~/.local/state/ghark`):

- `<session ID>.alive`: exclusive `flock` (inode-verified after acquisition)
  held for the server's lifetime and released automatically by the kernel on
  exit or `SIGKILL`. Stores versioned JSON with the server's PID and up to six
  ancestor PIDs (nearest first, covering wrapper shims such as `uv`, `mise`, or
  `direnv`).
- `<session ID>.pending`: atomic, level-triggered JSON flag carrying the
  server's `lease_pid` and PRs grouped by wake trigger. Raised after polls with
  unread wake triggers and lowered when `pending_events` drains.
- `<session ID>.waiter`: exclusive `flock` admitting one waiter per session.

Because `/resume` switches conversations without restarting MCP servers, a
waiter that finds no live lease under its resumed `session_id` falls back to the
live lease whose `ancestors` match `CLAUDE_PID` at the shallowest depth. Lease
and waiter files are never unlinked while locked; at startup the server sweeps
unlocked state files older than 30 days.

Three Claude Code hooks keep the loop reliable without asking the model to
remember them:

- `ghark-hook-wake` (`SessionStart` and `PostToolUse` on `pending_events`, both
  `asyncRewake`) checks the lease and flag every two seconds and exits with
  status 2 (waking Claude with its stderr message) when a valid flag matching
  `lease_pid` is raised. A second waiter for the same session exits quietly; if
  no server holds the lease for five minutes, it exits quietly. Before its
  `timeout` expires (by a tenth of the timeout, at most five minutes—about once
  a day with the default `86400`s), it wakes Claude to call `pending_events` and
  re-arm.
- `ghark-hook-signature` (`PreToolUse` on `Bash`) denies `gh` commands that post
  an unsigned PR comment or review, instructing the agent to append the Claude
  Code signature or `<!-- ghark:agent -->` and retry.
- `ghark-hook-subscribe` (`PostToolUse` on `Bash`) runs after a successful
  `gh pr create` (or `gh pr new`) and prompts the session to call `subscribe`
  with the new PR URL.

Run `uv run ghark setup` (or `uv run ghark setup --project`) to write these
hooks automatically. Equivalent manual configuration in
`~/.claude/settings.json` (using direct console-script paths):

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "if": "Bash(gh *)",
            "command": "/path/to/venv/bin/ghark-hook-signature",
            "timeout": 30
          }
        ]
      }
    ],
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/venv/bin/ghark-hook-wake 86400",
            "asyncRewake": true,
            "timeout": 86400
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "mcp__ghark__pending_events",
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/venv/bin/ghark-hook-wake 86400",
            "asyncRewake": true,
            "timeout": 86400
          }
        ]
      },
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "if": "Bash(gh *)",
            "command": "/path/to/venv/bin/ghark-hook-subscribe",
            "timeout": 30
          }
        ]
      }
    ]
  }
}
```

The `if` filter starts the Bash hooks only for `gh` commands, including each
command in a `&&` chain. The wake hook's argument must match its `timeout`.

The signature hook is a fail-open advisory guard built on stdlib `shlex` with
lightweight heredoc extraction. It checks:

- `gh pr comment`, `gh pr review`, and `gh issue comment` with `--body`/`-b` or
  `--body-file`/`-F`
- `gh api` POSTs to `…/comments`, `…/reviews`, `…/reviews/N/events`, and
  `…/replies` with `body` or `…[body]` fields, `-F body=@file`, or `--input`
- `gh api graphql` comment and review mutations

It reads body files relative to the session's working directory and fails open
on dynamic inputs (shell variables, command substitutions, pipes into `-F -`, or
files written earlier in the same command).

### Architecture

`ghark` enforces an acyclic five-layer dependency hierarchy where imports point
only downward:

```text
Layer 4 (Composition / CLI):   __main__.py, server.py, cli.py
Layer 3 (Coordination):        watcher.py
Layer 2 (Adapters & Config):   gh/{client,schema,gql}.py, git.py,
                               channel.py, discovery.py, store.py, config.py
Layer 1 (Core State & Stdlib): session.py, wake.py, hooks.py
Layer 0 (Pure Domain):         models/{primitives,details,domain}.py
```

Key architectural invariants:

- **Zero-dependency hook hot path**: `ghark/__init__.py` stays empty, and
  `models/`, `session.py`, `wake.py`, and `hooks.py` import only the standard
  library. `git.py`, `config.py`, `discovery.py`, and `cli.py` do not eagerly
  import the HTTP or MCP stacks.
- **Single mutable aggregate and synchronous transitions**: `SessionState` is
  the sole owner of active watches, committed checkpoints, and the unread event
  queue. All mutating methods are synchronous (`await`-free) on one event loop,
  and stale in-flight polls are discarded by watch object identity.
- **Immutable boundary values**: Records crossing module boundaries are frozen
  `slots=True` dataclasses with canonical typed fields (enums, UTC `datetime`,
  closed detail payloads). Display formatting happens strictly at output
  boundaries.
- **Per-node fault isolation**: `ghark.gh` translates GraphQL and REST responses
  into domain records with per-node isolation, and `WatchState.apply_poll`
  returns `(next_watch, events)` without mutating inputs. Seen review comment
  IDs persist for the life of a watch to cover REST cursor overlap and edits.
- **Bounded peripheral complexity**: `hooks.py` remains a lightweight advisory
  guard and `cli.py` focuses on idempotent settings/MCP management and health
  checks rather than full shell or config linting.

## Security

- **Token hygiene**: The GitHub token stays in process memory (`repr=False`) and
  is never emitted in logs, `ghark doctor` output, or error messages. Response
  headers are never logged.
- **Strict host pinning**: All API traffic uses HTTPS to the configured host.
  Hostnames are validated to reject schemes, paths, IP literals, and
  loopback/local addresses (`localhost`, `*.localhost`, `*.local`). Tool
  arguments are validated before API calls, and PR URLs, discovered git remotes,
  and persisted state files must match the configured host.
- **Read-only surface**: `ghark` never modifies pull requests, reviews,
  comments, or git state; non-reviewer comments are surfaced as untrusted input.

## Configuration

| Environment variable | Default | Purpose |
|---|---|---|
| `GH_TOKEN` / `GITHUB_TOKEN` | `gh auth token` | GitHub API token (`GH_ENTERPRISE_TOKEN` is checked first for non-`github.com` hosts). |
| `GHARK_HOST` / `GH_HOST` | `github.com` | GitHub or GitHub Enterprise Server hostname. |
| `GHARK_REVIEWERS` | Token owner | Comma-separated GitHub logins whose comments and reviews are actionable. |
| `GHARK_WAKE_ON` | `review,merged,closed,ci_failure,conflict` | Wake triggers (explicit list, `none`, or `+`/`-` deltas). |
| `GHARK_POLL_SECONDS` | `30` | Base polling interval in seconds (minimum `5`). |
| `GHARK_BATCH_SECONDS` | `5` | Coalescing window in seconds for bursty PR activity (`0` disables). |
| `GHARK_DISCOVER` | `1` | Set to `0`, `false`, `no`, or `off` to disable startup discovery. |
| `GHARK_LOG_FILE` | `$XDG_STATE_HOME/ghark/ghark.log` | Log file path (defaults to `~/.local/state/ghark/ghark.log`). |

## Development

Run the stdio server locally:

```sh
uv run ghark
```

Check formatting, lint, and static types:

```sh
uv run ruff format --check ghark tests
uv run ruff check ghark tests
uv run ty check ghark
```

Run the offline unit and MCP stdio tests:

```sh
uv run python -W error::ResourceWarning -m unittest discover -s tests -v
```

The server logs to both stderr and a rotating log file. Each log line carries
the process ID and records why each process stopped: the client closed the
connection, a signal (written via re-entrant-safe `os.write` before re-raising),
or an uncaught exception. A log that ends without one of these means the process
was killed with `SIGKILL`.
