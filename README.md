<p align="center">
  <img src="assets/ghark-logo.png" alt="ghark logo" width="160">
</p>

<h1 align="center">ghark</h1>

<p align="center">
  A local MCP server that wakes your coding session when a pull request needs a response.
</p>

`ghark` lets a Claude Code session respond to review comments, failing CI
checks, and merge conflicts on the pull requests it opens. When a reviewer
comments or checks fail, the session wakes, makes the changes, pushes, and
replies, without being told to. It runs as a local stdio MCP server.

Each server process owns its subscriptions. No webhook endpoint, public host,
or shared service is required. The process polls GitHub while the session is
open, persists committed watch checkpoints per session, and stops when the
session ends.

## Requirements

- Python 3.12 or later
- A POSIX OS (macOS or Linux; uses `fcntl.flock` and `ps`)
- A GitHub personal access token in `GH_TOKEN` or `GITHUB_TOKEN` (or
  `GH_ENTERPRISE_TOKEN` for GitHub Enterprise Server), or an active `gh` login
  (`gh auth token` is used as a fallback)
- `uv` to install and run the server
- Claude Code for wake hooks and optional channel delivery; other MCP clients
  (such as Codex) can use `poll_now`, `pending_events`, and `status`

The token needs read access to the repositories and pull requests you watch.
Fine-grained tokens need **Pull requests: read-only**, **Contents: read-only**,
and read access to checks and commit statuses.

## Quick start

Install the project in editable mode:

```sh
uv sync
```

Install `ghark`'s Claude Code hooks and MCP server automatically:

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

Custom channels are a Claude Code preview feature. Without the channel flag,
the tools and wake hooks still work and events remain available through
`pending_events`.

For Codex, add a stdio server entry to `~/.codex/config.toml`:

```toml
[mcp_servers.ghark]
command = "uv"
args = ["run", "--directory", "/path/to/checkout", "ghark"]
```

Codex does not receive MCP channel pushes. Ask it to call `poll_now` followed
by `pending_events` when you want to check for new activity immediately.

## CLI commands

Running `ghark` with no subcommand (or `ghark serve`) starts the stdio MCP
server. Two additional subcommands manage setup and diagnostics:

- `ghark setup` idempotently installs or updates `ghark`'s four Claude Code
  hooks in `~/.claude/settings.json` and registers the `ghark` stdio MCP server
  in `~/.claude.json` using direct console-script paths (no per-call `uv run`
  overhead), preserving all unrelated settings, hooks, and MCP servers.
  - `--project`: target `./.claude/settings.json` and `./.mcp.json` instead of
    user config
  - `--settings PATH`: target an explicit settings JSON file (hooks only)
  - `--timeout SECONDS`: wake hook timeout in seconds (default `86400`)
  - `--dry-run`: print resulting hook and MCP config without writing
- `ghark doctor` checks the configured GitHub host, token resolution source,
  live GitHub API connectivity, `gh` CLI availability, hook wiring, Claude Code
  MCP server registration, and state-directory permissions / active leases.
  - `--project` / `--settings PATH`: choose which config files to inspect
  - `--offline`: skip the live GitHub API check

## Tools

- `subscribe` watches its `pr` argument (a GitHub PR URL or `OWNER/REPO#N`), or
  updates `wake_on`/`reviewers` in place on an already-watched PR without losing
  cursors:
  - `wake_on`: explicit trigger list/CSV (e.g. `"review,merged,ci_failure"` or
    `"none"`) or `+`/`-` delta modifiers against the current/session default
    (e.g. `"+approved,-conflict"`)
  - `reviewers`: list of GitHub logins whose comments are actionable on that PR
- `unsubscribe` takes the same `pr` argument and stops watching it.
- `subscriptions` lists this process's active PRs. It waits up to 30 seconds
  for startup discovery to finish.
- `pending_events` drains unread events with full bounded context (`wake_triggers`,
  UTC `timestamp`, comment and review bodies, inline thread file/line/diff hunk,
  failing check names and URLs), commits watch checkpoints to disk, lowers the
  wake flag, and reports any events dropped at the queue limit.
- `status` inspects watched PR snapshots, effective `wake_on`/`reviewers`,
  pending/dropped event counts, pending wake triggers, and poller backoff /
  rate-limit state.
- `poll_now` immediately runs a single non-coalesced poll across all watched
  PRs and returns a summary (`polled_prs`, `new_events`, `pending_events`,
  `next_delay_seconds`, `rate_limited`).

The server reports commits, submitted reviews, issue comments, inline review
thread comments (and edited inline review-thread comments when `comment_edited`
is enabled), check rollup state changes (with failing check details),
mergeability changes, PR close/merge/reopen transitions, review requests,
ready-for-review transitions, and labels. Merged PRs always leave the active
watch list; closed PRs leave the watch list unless `reopened` is enabled.

## Wake triggers and review requests

An event is *actionable* when it is a review, issue comment, or review-thread
comment by a reviewer, other than a bare approval or dismissed review. The
reviewers are the logins in `GHARK_REVIEWERS` (comma-separated), per-PR
`subscribe(..., reviewers=...)`, or by default the token's owner.

Agents post with the user's token, so their replies carry the reviewer's login.
Comments ending with Claude Code's signature,
`🤖 Generated with [Claude Code](https://claude.com/claude-code)`, or the
invisible multi-agent marker `<!-- ghark:agent -->` (on the last non-empty,
non-quoted line) are never actionable, so agent replies do not wake the session
in a loop.

Configured wake triggers raise the session's wake flag file
(`<state directory>/<session ID>.pending`) whenever matching events are unread,
waking an idle Claude Code session even where channels are disabled. Configure
session defaults with `GHARK_WAKE_ON` (either an explicit list, `none`, or
`+`/`-` deltas such as `+approved,-conflict`):

| Tier | Triggers | Default | Notes |
|---|---|---|---|
| **Core & autonomous action** | `review`, `merged`, `closed`, `ci_failure`, `conflict` | **ON** | `ci_failure` and `conflict` suppress repeated wakes on the same `head_oid` until checks recover to `SUCCESS` or conflicts clear; additional checks failing while jobs remain in progress are still reported. |
| **Workflow opt-in** | `approved`, `ci_success`, `behind`, `reopened`, `review_requested`, `ready_for_review`, `labeled`, `comment_edited` | **OFF** | Enable via `GHARK_WAKE_ON` or per-PR `subscribe(..., wake_on=...)`. `approved` and `comment_edited` apply to configured reviewers (`comment_edited` covers inline review-thread comments); `reopened` keeps closed PRs watched until reopened. |

Comments from anyone other than a configured reviewer are never a default-on
wake trigger and are treated as untrusted input.

## Persistence and restarted sessions

`ghark` persists each session's committed watch checkpoints (cursors, seen
comment IDs, reviewers, and per-PR wake settings) to
`<state directory>/<session ID>.state.json` using commit-on-drain atomic
writes: disk checkpoints advance on `subscribe`, `unsubscribe`, and
`pending_events` drain—never during `poll()`.

- When a session restarts or resumes in a new Claude Code process and its
  `.state.json` exists, the server restores those watches, skips git discovery,
  and polls immediately so review comments or CI failures that arrived while
  offline wake the session right away.
- When no saved state exists (and `GHARK_DISCOVER` is not `0`), startup
  discovery resolves the active git checkout—including linked git worktrees
  such as `.claude/worktrees/*` when `PWD` points into a worktree of the same
  repository—matches remotes for the configured GitHub host, and subscribes to
  the viewer's open PRs for the checked-out branch.

Set `GHARK_DISCOVER=0` to disable startup discovery. Two sessions in the same
repository without saved state discover the same branch's PRs; use
`unsubscribe` or `GHARK_DISCOVER=0` if you want to separate them.

Channel delivery is best effort. The pending queue holds up to 1,000 events;
`pending_events` reports how many older events were dropped when that limit was
reached.

## Hooks

Three Claude Code hooks keep the wake loop reliable without asking the model to
remember them:

- `ghark-hook-wake` (SessionStart and PostToolUse on `pending_events`, both
  `asyncRewake`) wakes Claude for any raised wake triggers (`review`,
  `ci_failure`, `conflict`, `merged`, `closed`, and enabled opt-in triggers).
  It starts with every session and again after every `pending_events` call. A
  second waiter for the same session exits at once and silently. Before its
  `timeout` expires (about once a day with the default `86400`s), it wakes
  Claude to call `pending_events` and re-arm. It exits quietly five minutes
  after the session's `ghark` server is gone.
- `ghark-hook-signature` (PreToolUse) denies Bash commands that post an
  unsigned PR comment or review, instructing the agent to append the Claude
  Code signature or `<!-- ghark:agent -->` and retry.
- `ghark-hook-subscribe` (PostToolUse) runs after a successful `gh pr create`
  (or `gh pr new`) and prompts the session to call `subscribe` with the new PR
  URL.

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

The signature hook checks:

- `gh pr comment`, `gh pr review`, and `gh issue comment` with `--body`/`-b`
  or `--body-file`/`-F`
- `gh api` POSTs to `…/comments`, `…/reviews`, `…/reviews/N/events`, and
  `…/replies` with `body` or `…[body]` fields, `-F body=@file`, or `--input`
- `gh api graphql` comment and review mutations

It reads body files relative to the session's working directory and fails open
on dynamic inputs (shell variables, command substitutions, pipes into `-F -`,
or files written earlier in the same command).

## Configuration

| Environment variable | Default | Purpose |
|---|---|---|
| `GH_TOKEN` / `GITHUB_TOKEN` | `gh auth token` | GitHub API token (`GH_ENTERPRISE_TOKEN` is checked first when using a non-`github.com` host). |
| `GHARK_HOST` / `GH_HOST` | `github.com` | GitHub or GitHub Enterprise Server hostname. |
| `GHARK_REVIEWERS` | Token owner | Comma-separated GitHub logins whose comments/reviews are actionable. |
| `GHARK_WAKE_ON` | `review,merged,closed,ci_failure,conflict` | Wake triggers (explicit list, `none`, or `+`/`-` deltas). |
| `GHARK_POLL_SECONDS` | `30` | Base polling interval in seconds (minimum `5`). |
| `GHARK_BATCH_SECONDS` | `5` | Coalescing window in seconds for bursty PR activity (`0` disables). |
| `GHARK_DISCOVER` | `1` | Set to `0`, `false`, `no`, or `off` to disable startup discovery. |
| `GHARK_LOG_FILE` | `$XDG_STATE_HOME/ghark/ghark.log` | Log file path (defaults to `~/.local/state/ghark/ghark.log`). |

## Development

```sh
uv run ghark
```

Check formatting, lint, and static types with:

```sh
uv run ruff format --check ghark tests
uv run ruff check ghark tests
uv run ty check ghark
```

Run the offline unit and MCP stdio tests with:

```sh
uv run python -W error::ResourceWarning -m unittest discover -s tests -v
```

Each log line carries the process ID and records why each process stopped:
the client closed the connection, a signal, or an uncaught exception. A log
that ends without one of these means the process was killed with SIGKILL.

See [DESIGN.md](DESIGN.md) for architecture, design invariants, and behavior
details.
