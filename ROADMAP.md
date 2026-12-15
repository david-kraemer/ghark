# Roadmap and Design Constraints

This document defines the **design constraints** that govern `ghark`'s
architecture and outlines the four-track roadmap to make `ghark` more
actionable, performant, resilient, and autonomous.

[DESIGN.md](DESIGN.md) remains the source of truth for shipped behavior. As each
track lands, its implemented behavior moves into `DESIGN.md`; the constraints
below are permanent invariants for all future changes.

---

## Design Constraints

These constraints are requirements on implementation and intra-`ghark`
interaction. Every change should be verifiable against them.

### C1. Strict Module Dependency Hierarchy

`ghark` follows a strict acyclic, five-layer import DAG. Imports may only point
downward (higher layer → lower layer); sibling cycles and upward imports are
forbidden.

```text
Layer 4 (Composition / CLI):   __main__.py, server.py, cli.py
                                      │
Layer 3 (Coordination):        watcher.py
                                      │
Layer 2 (Adapters & Config):   gh/{client,schema,gql}.py, git.py,
                               channel.py, discovery.py, store.py, config.py
                                      │
Layer 1 (Core State & Stdlib): session.py, wake.py, hooks.py
                                      │
Layer 0 (Pure Domain):         models/{primitives,details,domain}.py
```

Specific module rules:

- **`models/` (Layer 0)**: Zero internal upward imports, stdlib only.
  `models/__init__.py` contains only pure `from .<mod> import *` re-exports
  over a strictly acyclic internal graph (`primitives.py` ← `details.py` ←
  `domain.py`). Contains only frozen `slots=True` data records (including
  polymorphic `_Detail` payloads, `WatchCursors`, `WatchPolicy`, and
  `WatchState`), enums, parsers, and pure functions (including shared
  `normalize_reviewers`, `coerce_enum`, `parse_utc_iso`, `format_utc_iso`,
  pure `resolve_github_host(env: Mapping[str, str])`, `PullRequestRef.sort_key`,
  and agent-signature predicates). Must never perform I/O, read `os.environ`,
  or read wall-clock time (`datetime.now`).
- **`session.py` (Layer 1)**: Imports only `models` and stdlib. No
  `async`/`await`, no I/O, no `os.environ`.
- **`hooks.py` and `wake.py` (Layer 1)**: Import only `models` and stdlib
  (never `httpx`, `mcp`, `anyio`, `pydantic`, `graphql_query`, `jinja2`,
  `typer`, `git.py`, `gh.*`, `store.py`, or `config.py`). `ghark/__init__.py`
  must remain empty/side-effect-free so hook entry points (`ghark-hook-*`)
  never transitively import third-party packages. Shared stdlib filesystem
  primitives (such as `write_text_atomic`) live in Layer 1 so `wake.py`,
  `store.py`, and `cli.py` reuse one implementation.
- **`git.py` (Layer 2)**: Owns local `git` and `gh` subprocess helpers
  (`git*`, `gh*`, `github_token`). Depends only on stdlib and `anyio` so
  `config.py`, `discovery.py`, and `cli.py` (`ghark doctor`) never transitively
  import `httpx`, `pydantic`, or `graphql_query`.
- **`gh/__init__.py` (Layer 2)**: Pure package re-exports (`from .client import *`,
  `from .gql import *`, `from .schema import *`); each submodule controls its
  own public surface via `__all__`.
- **`gh/gql.py` (Layer 2)**: Declarative, composable GraphQL query builders
  using `graphql_query`, `models`, and stdlib only. Serves as the codebase's
  exemplar for top-down layout and idiomatic Python builders.
- **`gh/schema.py` (Layer 2)**: Pydantic v2 wire-response models for GitHub
  GraphQL and REST payloads (the inbound mirror of `gh/gql.py`), reusing
  `models.coerce_enum` and exposing `gql_has_pull_request` for per-PR batch
  presence checks. Imports only `pydantic`, `models`, and stdlib.
- **`store.py` (Layer 2)**: Uses `pydantic`, `models.coerce_enum`,
  `models.parse_utc_iso`, `models.format_utc_iso`, and
  `models.validate_github_host` for host-scoped, versioned `.state.json` schema
  validation (persisting `"host"` and validating `snapshot.url` host on load,
  with its own private validation-error formatter rather than exporting one to
  `server.py`), imports only `models` and `wake.write_text_atomic` internally
  (never `gh.*`), and takes `state_dir: pathlib.Path` explicitly rather than
  reading `os.environ` directly.
- **`gh/client.py` / `channel.py` / `discovery.py` (Layer 2)**: Own external
  transports (`gh/client.py` HTTP/GraphQL client, `GitHubError`, ETag cache,
  rate-limit handling, and batch orchestration—computing its own User-Agent
  version via `importlib.metadata` so `gh/` stays isolated from `config.py`,
  `git.py`, and `wake.py`; `channel.py` MCP channel push and `ChannelMessage`
  formatting) and checkout matching (`discovery.py` over `git.py`), translating
  validated wire payloads into frozen `models` records. Must never mutate
  `SessionState` or read/write wake flags.
- **`config.py` (Layer 2)**: Translates environment variables into frozen
  `Settings` (delegating host resolution to `models.resolve_github_host` and
  reading tokens via `git.py`, never importing `gh.*`). No Layer 0 or Layer 1
  module may import `config.py`.
- **`watcher.py` (Layer 3)**: Coordinates polling, backoff (`BackoffPolicy`),
  flagging, and channel delivery. Must never hold a second copy of
  subscriptions, cursors, or queues.
- **`server.py` / `cli.py` (Layer 4)**: The only layer that wires dependencies
  and reads startup environment configuration. `server.py` owns
  `SessionService`, a declarative `_ToolSpec` registry with Pydantic-backed MCP
  tool schemas over low-level `Server` (attaching `channel` on `ping` as well
  as tool requests), and its own private validation-error formatter; `cli.py`
  uses `typer` for `setup`, `doctor`, and `serve`.

### C2. State Containment and Single Source of Truth

- **Single mutable aggregate**: `SessionState` is the sole owner of active
  watches, cursors, seen comment IDs, and the unread event queue. Coordinators
  and adapters never cache shadow copies of watch state.
- **Synchronous, `await`-free state transitions**: Every mutating method on
  `SessionState` (`subscribe`, `unsubscribe`, `record_poll`, `flush_pending`)
  must be synchronous with zero `await`. One event loop serializes mutations,
  and stale in-flight polls are discarded by identity check
  (`self._watches.get(pr) is not previous`).
- **Immutable boundary values**: Every record crossing between modules is
  `@dataclass(frozen=True, slots=True)`. State evolution creates a new value
  via `dataclasses.replace`, never in-place mutation.
- **Canonical internal data; format only at output boundaries**: Internal
  domain records store structured canonical fields—using typed event payloads
  (closed frozen-dataclass unions like `ChecksDetail`, `MergeabilityDetail`,
  `ReviewDetail`), cohesive state components (`WatchCursors` with UTC
  `datetime.datetime` timestamps in `seen_comment_edits`, and `WatchPolicy`
  for per-PR overrides), and enums (`ReviewState`, `CheckState`, `Mergeability`,
  `MergeState`) rather than sparse bags of optional fields, positional tuples,
  or pre-formatted prose. Never pre-format a display string on ingestion or
  change detection that downstream business logic must inspect or parse back
  out. Client-facing formatting (`ActivityEvent.summary`, `as_dict()`, MCP tool
  payloads, and `ChannelMessage` at the `channel.py` output boundary) and
  outbound GraphQL rendering (`Operation.render()`) happen strictly at
  output/wire edges.
- **Single-pass bounding & idempotent classification**: Field bounds
  (`bound_body`, `bound_diff_hunk`) are applied once at the domain boundary,
  never redundantly across layers and never inside classification methods.
  Signature detection evaluates untruncated text before bounding so
  `for_reviewers()` remains pure and idempotent.
- **Bounded memory and disk**: Every long-lived collection has an explicit bound
  or lifecycle tie:
  - In-memory unread queue capped at `max_pending` (default 1,000).
  - Stored event fields (`body`, `diff_hunk`) bounded to explicit maximum sizes
    so a huge PR comment or diff cannot blow up memory or MCP tool responses.
  - `seen_comment_ids` and `pending_review_ids` live only for the watch's
    lifetime and are freed on unsubscribe or terminal status.
  - Per-session disk files (`.alive`, `.waiter`, `.pending`, `.state.json`) are
    swept by `sweep_state()` after `ABANDONED_AGE` (30 days) once unlocked.
- **Commit-on-drain persistence (Track 3)**: Disk persistence stores each
  watch's *last-drained* checkpoint via a dedicated committed map inside
  `SessionState`, not a serialized copy of the unread event queue or live
  uncommitted cursors. Cursors on disk advance only on `subscribe` (adds that
  PR), `unsubscribe` (removes that PR), and `pending_events` drain (commits all
  live watches)—never on `poll()`. A crash or restart with unread events simply
  re-fetches them from the last committed checkpoint (at-least-once delivery
  without dual-write queue complexity).

### C3. Idempotency and the Destructive-Read Boundary

Every operation has an explicit idempotency contract:

| Operation | Contract | Guarantee |
|---|---|---|
| `subscribe(pr)` | **Idempotent** | Re-subscribing (regardless of owner/repo case or URL subpath/fragment) is a no-op returning `already_subscribed`; never resets cursors or `seen_comment_ids`. |
| `unsubscribe(pr)` | **Idempotent** | Unsubscribing an unwatched PR returns `not_subscribed` cleanly. |
| `WatchState.apply_poll(...)` | **Pure / deterministic** | Returns `(next_watch, events)` cleanly without mutating inputs; same inputs always yield identical transitions and events, with overlapping REST windows and comment edits deduplicated by `seen_comment_ids` / `seen_comment_edits`. |
| `raise_flag(...)` / `clear_flag(...)` | **Idempotent** | Level-triggered atomic replace / `missing_ok=True` unlink; safe to retry on every poll or drain. |
| `store.save_session(...)` / `store.load_session(...)` | **Idempotent** | Atomic temp-file + `os.replace()`; missing, corrupt, cross-host, or all-malformed files return `None` without raising. |
| `sweep_state(now)` | **Idempotent & concurrency-safe** | Safe to run from multiple starting servers concurrently; never unlinks a locked `.alive` or `.waiter` file. |
| `ghark setup` | **Idempotent** | Repeated runs update only `ghark`'s own hook entries in settings without duplicating them or altering unrelated hooks. |
| `pending_events` (`flush_pending`) | **Intentionally destructive** | The **only** operation that drains the unread queue, lowers `.pending`, and commits advanced watch checkpoints to disk. |

Keeping `pending_events` as the sole destructive read guarantees that failed
channel pushes, failed flag writes, or process crashes prior to drain never
silently drop events.

### C4. Failure Isolation and Process Survival

- **The poller task must never raise**: An uncaught exception in
  `PullRequestPoller.run()` cancels the server task group and kills every
  subscription.
  - Per-PR poll errors (network, 404, 5xx, GraphQL errors, or malformed per-PR
    batch payloads isolated via `gql_has_pull_request`) are isolated so one
    failing PR never blocks polling other PRs; transient failed-checks fetch
    errors propagate so the PR retries on the next poll instead of locking in
    empty `failed_checks`.
  - `ClaudeChannel.send()` catches and logs all exceptions; it never raises.
  - Flag writes and state-file saves catch `OSError`, log, and retry naturally
    on the next poll or drain.
  - Startup discovery and persisted-state loading are best-effort; failures log
    a warning and leave the server serving.
- **Unreadable GitHub payloads never wedge cursors**: Unknown GraphQL
  `__typename` entries, unknown enum strings, or missing optional fields are
  logged/mapped to `UNKNOWN` and skipped so the timeline cursor always advances.
- **Role-appropriate hook failure modes**:
  - `ghark-hook-signature` (`PreToolUse`) **fails open** on unreadable or
    dynamic shell inputs (a false block stalls work; a rare miss costs one
    extra wake).
  - `ghark-hook-subscribe` (`PostToolUse`) fails silent on malformed stdin.
  - `ghark-hook-wake` (`asyncRewake`) exits `0` (silent) on duplicate waiter,
    unusable session ID, or expired server lease; exits `2` only for a verified
    live-lease flag or pre-timeout re-arm.
- **Subprocess safety**: Every child process (`git`, `gh`, `ps`, or future
  helpers) must pass `stdin=subprocess.DEVNULL` and an explicit timeout. `stdin`
  carries the MCP JSON-RPC transport and must never be inherited by children.

### C5. Clocks, Transient States, and Wake Deduplication

- **Server clock over local clock**: Review-comment cursors
  (`cursors.subscribed_at`, `cursors.review`) come from GitHub's HTTP `Date`
  response header normalized to UTC, falling back to local UTC only when
  missing or invalid, and are monotonically non-decreasing
  (`max(watch.cursors.review, server_now)`).
- **Single-point `UNKNOWN` reconciliation**: `PullRequestSnapshot.reconcile_with(previous)`
  is the single pure normalization step called once inside
  `WatchState.apply_poll()` for both `changes_from()` and state advancement. It
  preserves prior `checks` across `CheckState.UNKNOWN` **only when `head_oid`
  is unchanged**, and preserves prior `mergeable` and `merge_state` across
  `UNKNOWN` unless `head_oid` changed from a conflicting commit (so stale check
  failures or conflicts from an older commit never smear onto a newly pushed
  commit).
- **Once-per-`head_oid` autonomous state wakes**: State-driven wake triggers
  (`ci_failure`, `conflict`) fire at most once per `head_oid` transition—never
  repeatedly on subsequent polls for the same commit SHA or as multiple failing
  jobs finish sequentially on the same broken commit.

### C6. Security, Trust Boundaries, and Anti-Loop Guarantees

- **Read-only GitHub access**: `ghark` never exposes GitHub write tools over
  MCP. All repository/PR mutations happen in the client via `gh`.
- **Untrusted input boundary**: Only configured reviewers (`reviewers`,
  defaulting to the token's owner) produce `actionable=True` comment/review
  events. Arbitrary external commenters must never become a default-on wake
  trigger; server instructions explicitly classify non-reviewer comments as
  untrusted data.
- **Single signature predicate**: Agent-signature detection (`has_agent_signature`
  for trailing non-empty, non-quoted lines and `contains_agent_signature` for
  fail-open inline-query checks, covering `CLAUDE_SIGNATURE` and the
  `<!-- ghark:agent -->` marker) is implemented once in `models/primitives.py`
  (re-exported by `ghark.models`) and shared by both `ActivityEvent` and
  `hooks.py`. No other module may hardcode signature matching.
- **Input and path validation**:
  - Session IDs must match `[\w-]{1,128}` before naming any state file.
  - PR refs, URLs, and optional enterprise hostnames are validated before
    constructing API URLs.
  - Tokens stay `repr=False` and are never written to logs or error messages.

### C7. Performance, Quota, and Disk-Format Budgets

- **Zero-dependency hook hot path**: Hook entry points import stdlib +
  `models` only; setup installs/references direct console scripts rather
  than invoking `uv run` on every matching tool call.
- **Zero-quota idle REST polling (Track 2+)**: An unchanged PR must consume 0
  REST rate-limit points per poll (gated by GraphQL `updatedAt` and/or REST
  `If-None-Match` / `ETag` `304 Not Modified`).
- **Rate-limit citizenship**: Never retry `403`/`429` at a fixed interval; honor
  `Retry-After` and `X-RateLimit-Reset` with jittered backoff.
- **Compact push vs. rich pull**: Push notifications (`ChannelMessage` and wake
  messages) stay brief and scannable (≤180-char summaries). Rich structured
  payloads (full bodies, `comment_id`, `path`, `line`, trimmed `diff_hunk`,
  failing check names/URLs) belong in `pending_events` so the agent can act
  immediately without follow-up discovery shell calls.
- **Versioned atomic JSON on disk**: All structured files (`.state.json` and
  JSON `.pending`) include an integer `"version"` field, are written atomically
  via staging file + `os.replace()`, tolerate unknown keys on read, and degrade
  cleanly on version mismatch.

### C8. Testing and Observability

- **Offline, deterministic tests**: All tests run offline via
  `httpx.MockTransport`, isolated temporary `XDG_STATE_HOME` directories, and
  recorded GitHub fixtures for subtle API behaviors.
- **Pure-core testability**: Every new event kind, trigger rule, parser rule,
  and state transition is tested directly against `models` / `session.py`
  without requiring an event loop or MCP transport.
- **No silent swallows in server paths**: Best-effort failures (discovery,
  persistence load/save, channel send, flag write, skipped timeline nodes,
  rate-limit backoffs) must log at `WARNING` or `ERROR` with the relevant PR or
  session identifier.
- **Strict static checks**: Strict `ruff` linting (including McCabe
  `max-complexity = 10`, `SIM`, `PERF`, and `RUF`) is enforced across `ghark/`
  and `tests/` with zero `# noqa` suppressions in `ghark/`.

### C9. Code Craft, Module Layout, and Library Boundaries

`ghark/gh/gql.py` is the reference exemplar for module structure and Python style
across the codebase. Every contributor and coding agent should read both
[DESIGN.md](DESIGN.md) and this document before designing or editing code:

- **True newspaper (top-down) organization**: Open any module and understand
  its public API, core domain types, and high-level story within the first
  screenful; wire/disk schemas, private helpers, internal constants, and
  regexes live below. Do **not** fake top-down layout by stacking thin
  pass-through wrappers above the real types so a reader has to scroll hundreds
  of lines to see the data shapes.
- **Flat control flow & explicit temporaries**: Treat indentation ≥ 4 levels
  (16 spaces) as a readability smell and separate its two causes:
  - *Control-flow depth* ("how many branches can a function conceivably
    enter?"): flatten via early returns, polymorphic methods on domain types,
    or a missing cohesive abstraction (`SessionService`, `BackoffPolicy`,
    `_PollOutcome.merge()`).
  - *Expression wrapping* ("making the reader's life harder by refusing
    temporary variables"): bind crisp local variables instead of deeply nested
    comprehensions, generator chains, or multi-line boolean expressions.
  - **Never game McCabe (`max-complexity = 10`)** by slicing one stateful loop
    into private micro-helpers that shuttle raw 4-tuples or mutable
    accumulators. Hitting complexity 8–10 is a signal to simplify the control
    flow or introduce a real abstraction.
- **Zero double-modeling & polymorphism over switchboards**:
  - Do not maintain parallel mirror types that only copy fields across layers
    (no duplicate DTO dataclasses beside frozen Pydantic wire models, no
    single-field GraphQL path wrappers when Pydantic `AliasPath` handles
    nesting directly, no `ReviewComment` beside `ThreadCommentDetail` or
    `Baseline` beside `WatchState`).
  - Put event-specific behavior (`bounded`, `is_actionable`, `summary_text`,
    `wire_fields`) directly on `_Detail` subclasses rather than repeating
    external `match self.detail:` switchboards—adding a new event variant
    should touch one self-contained dataclass.
  - Never add trivial pass-through coercers (`def _coerce_bool(v): return bool(v)`);
    pass stdlib callables (`bool`) directly to `BeforeValidator`.
  - Refactoring/simplification passes must actually shrink or flatten the code;
    never stack a new abstraction layer without deleting the old one beneath.
- **Clean package re-exports & consistent boundary naming**:
  - Subpackage `__init__.py` files (`ghark/models/__init__.py`,
    `ghark/gh/__init__.py`) consist solely of `from .<mod> import *` re-exports
    while each submodule controls its own public surface via `__all__`. Never
    define classes or logic in `__init__.py`, and keep `ghark/__init__.py`
    strictly empty (`C1`).
  - Name wire-boundary parsers consistently by source (`gql_parse_*`,
    `rest_parse_*` mirroring `gh/gql.py`'s `gql_*` builders) and export only
    symbols with real callers (plus explicit parity constants like
    `TIMELINE_TYPENAMES`).
- **Proven libraries over handrolling (within C1's layer boundary)**:
  - In **Layers 2–4**, use `graphql-query` for outbound GraphQL, `pydantic` for
    GitHub response models, `.state.json` persistence, and MCP tool
    input/output schemas, and `typer` for the Track 4 CLI—never handroll JSON
    Schema dicts or defensive raw-dict scraping helpers.
  - Keep **Layers 0–1** (`models/`, `session.py`, `wake.py`, `hooks.py`)
    strictly stdlib-only to protect hook cold-start latency (`C1`/`C7`), and do
    not pull in heavyweight libraries where plain Python is clearer (no
    `bashlex`, `tenacity`, `pydantic-settings`, or private `FastMCP._mcp_server`
    hacks).
- **Single source of truth for shared primitives**: Atomic file writes
  (`write_text_atomic`), reviewer normalization (`normalize_reviewers`),
  tolerant enum coercion (`coerce_enum`), ISO UTC parsing and formatting
  (`parse_utc_iso`, `format_utc_iso`), GitHub host resolution
  (`resolve_github_host`), canonical `PullRequestRef.sort_key`, and
  agent-signature predicates each live in one place—no duplicated variants
  across modules. Small module-local adapters (such as private Pydantic
  validation-error formatters in `store.py` and `server.py`, or `gh/client.py`
  reading its own User-Agent version via `importlib.metadata`) stay local so
  modules do not take cross-layer or sibling dependencies for trivial helpers.

---

## Implementation Roadmap (`1 → 2 → 3 → 3.5 → 4`)

### Track 1: Rich `pending_events` and Domain Cleanups *(Completed)*

**Goal**: Make every wake immediately actionable in a single `pending_events`
call—eliminating the extra `gh api` / `gh pr view` / `gh pr checks` round-trips
Claude currently runs after waking—while closing two small leftovers from the
recent bug-fix pass.

**Changes**:
1. **Rich `ReviewComment` & `TimelineEntry` fields (`models.py`, `github.py`)**:
   - Preserve `path`, `line` (falling back to `original_line`), bounded
     `diff_hunk` (e.g., last 20 lines / 2,000 chars), `in_reply_to_id`, and
     `html_url` on `ReviewComment`, plus `comment_id` and `review_id`.
   - Preserve `review_state` and `url` on `PullRequestReview` / `IssueComment`
     timeline entries where available.
   - Fetch failing check details on demand via a dedicated GraphQL
     `statusCheckRollup.contexts(last: 100)` query (`CheckRun`: `name`,
     `conclusion`, `detailsUrl`; `StatusContext`: `context`, `state`,
     `targetUrl`) only when a PR's rollup enters `FAILURE`/`ERROR` (keeping
     `_PULL_REQUEST_FIELDS` lean and `PullRequestSnapshot` free of write-only
     `failed_checks` state; carry `failed_checks` on `PollResult`).
2. **Compact push vs. rich pull (`models.py`)**:
   - Store canonical structured fields (`body` separate from display `summary`,
     `review_state` separate from `body`) and compute display summaries only at
     output edges (`ActivityEvent.summary` / `ChannelMessage.content`).
   - Expand `ActivityEvent.as_dict()` (returned by `pending_events`) with
     bounded full `body` (capped at 8,000 chars with a truncation note) and
     optional typed context fields (`comment_id`, `in_reply_to_id`, `path`,
     `line`, `diff_hunk`, `comment_url`, `review_state`, `failed_checks`).
3. **Domain & hook simplification (`models.py`, `github.py`, `hooks.py`)**:
   - Reconcile transient `UNKNOWN` states in one pure
     `PullRequestSnapshot.reconcile_with(previous)` shared by `changes_from()`
     and `after_poll()` (preserving `mergeable`/`merge_state` independently and
     preserving `checks` only on the same `head_oid`).
   - Share `has_agent_signature()` and `contains_agent_signature()` from
     `models.py` in `hooks.py`; strip/extract quoted heredoc bodies before
     `shlex` tokenization and preserve `(flag, key, value)` in `_api_bodies` /
     `_graphql_bodies`.
   - Use uniform null-safe projection helpers in `github.py` so nullable
     GraphQL fields or `null` list entries never wedge cursors.

**Constraints exercised**: C1, C2, C5, C6, C7, C8.

**Done when**: `pending_events` returns full comment body + file/line/hunk +
`comment_id` + failing check names/URLs while `ChannelMessage` stays compact;
`UNKNOWN` mergeability round-trips emit zero spurious events; all tests pass.

---

### Track 2: Zero-Waste Polling and Rate-Limit Resilience *(Completed)*

**Goal**: Slash idle GitHub API consumption across single- and multi-session
workloads, eliminate rate-limit hammering, and tighten waiter efficiency.

**Changes**:
1. **Zero-quota idle REST polling (`models.py`, `github.py`)**:
   - Include `updatedAt` in `_PULL_REQUEST_FIELDS` and `fullDatabaseId` on
     `PullRequestReview`/`IssueComment` in `_ACTIVITY_QUERY`; track
     `updated_at` on `WatchState` and keep a bounded REST ETag cache on
     `GitHubClient` (transport layer, keeping `WatchState` transport-agnostic).
   - Skip the REST `/pulls/{n}/comments` call when `updatedAt` has not advanced
     (and is at least one second older than the server clock, with no new
     timeline entries), and send `If-None-Match` when fetching REST comments so
     `304 Not Modified` costs 0 rate-limit points.
2. **Aliased GraphQL batching (`github.py`, `watcher.py`)**:
   - Batch first-page `_ACTIVITY_QUERY` polls across all active watches in a
     single aliased GraphQL request (`pr0`, `pr1`, ...), falling back to
     per-PR queries only for pagination (`hasNextPage`) or isolating partial
     GraphQL errors so one bad PR never fails the batch.
   - Scope the `batch_window` follow-up poll in `watcher.py` to only the PRs
     that had activity in the first pass, and switch `watcher.py` from
     `asyncio.sleep` to `anyio.sleep`.
3. **Rate-limit & error backoff (`github.py`, `watcher.py`)**:
   - Parse `Retry-After`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset` on
     `403`/`429` (and apply bounded jittered exponential backoff on transient
     `5xx`/network failures) instead of retrying blindly every 30s.
4. **Waiter fallback caching (`wake.py`)**:
   - Cache the resolved `CLAUDE_PID` fallback lease in `wait()`, checking
     `_leased(cached)` directly on subsequent 2s ticks and re-globbing
     `*.alive` only if that lease drops.

**Constraints exercised**: C1, C2, C4, C7, C8.

**Done when**: An idle poll of N PRs makes 1 GraphQL call and 0 billable REST
calls; `429`/`403` rate-limit headers delay subsequent polls appropriately;
batch-window follow-ups poll only active PRs; all tests pass.

---

### Track 3: Commit-on-Drain Persistence, Worktrees, and JSON Wake Flag *(Completed)*

**Goal**: Eliminate offline review loss across sleep/restarts, make git
worktrees work out of the box, and move `.pending` to a versioned JSON protocol.

**Changes**:
1. **Per-session state store (`store.py`, `server.py`, `wake.py`)**:
   - Add `ghark/store.py` (Layer 2, uses `pydantic` for schema validation and
     imports `models.py` only internally) to serialize/deserialize
     `SessionState`'s watches and `reviewers` to
     `<state_dir>/<session>.state.json` (`"version": 1`) using atomic replace.
   - Implement **commit-on-drain**: maintain a dedicated `_committed` watch map
     inside `SessionState` updated only on `subscribe` (adds the new PR),
     `unsubscribe` (removes that PR), and `flush_pending` (commits all live
     watches)—so saving on `subscribe`/`unsubscribe` never prematurely commits
     another PR's unread cursor or terminal deletion.
   - On startup, load `<session>.state.json` if present (replaying any activity
     that occurred while offline), and fall back to / union with git discovery
     when no state file exists.
   - Add `.state.json` to `sweep_state()`'s 30-day cleanup in `wake.py`.
2. **Worktree-aware discovery (`config.py`, `discovery.py`)**:
   - When `PWD` is inside a git worktree (or a separate checkout of the same
     repo), prefer `PWD`'s branch over `CLAUDE_PROJECT_DIR`'s main checkout so
     `.claude/worktrees/*` sessions discover their own PR.
3. **Versioned JSON `.pending` flag (`wake.py`)**:
   - Replace the ad-hoc line format in `<session>.pending` with versioned JSON
     (`{"version": 1, "lease_pid": ..., "triggers": {...}}`), recording the
     server's PID in both `.alive` and `.pending`.
   - `wait()` trusts `.pending` only when its `lease_pid` matches the live
     locked `.alive` file, closing the last theoretical stale-flag race and
     making arbitrary Track 4 wake triggers trivial to carry cleanly.

**Constraints exercised**: C1, C2, C3, C4, C6, C7, C8.

**Done when**: Restarting a session after offline review comments replays and
wakes on those comments; worktree sessions auto-discover their own branch;
`.pending` is versioned JSON verified against the live lease; corrupt/old state
files degrade cleanly without crashing.

---

### Track 3.5: Typed Boundaries, Module Splits, and Craft Alignment *(Completed)*

**Goal**: Take the principles established in `gh/gql.py` and `C9` to their
logical conclusion across the entire codebase *before* Track 4 expands the
event model, GraphQL queries, MCP tools, and CLI surface—eliminating handrolled
wire scraping, sparse event bags, double-modeling, parameter-threading soup,
deep nesting, and inverted module layouts.

**Shipped changes**:

1. **Polymorphic typed event payloads & shared domain primitives (`models.py`, `session.py`, `config.py`, `discovery.py`, `store.py`)**:
   - Replaced `ActivityEvent`'s 17-field sparse bag, `TimelineEntry`, and
     `SnapshotChange` pre-formatted prose with closed frozen `_Detail`
     subclasses (`CommitDetail`, `CommentDetail`, `ReviewDetail`,
     `ThreadCommentDetail`, `ChecksDetail`, `MergeabilityDetail`,
     `LifecycleDetail`) and `ReviewState(StrEnum)`, with polymorphic
     `bounded()`, `is_actionable()`, `summary_text()`, and `wire_fields()`
     methods directly on the detail types (eliminating external `match`
     switchboards).
   - Collapsed redundant mirror concepts: `ReviewComment` into
     `ThreadCommentDetail` and `Baseline` into `WatchState` (`WatchState.initial`).
   - Centralized `normalize_reviewers()`, `coerce_enum()`, `parse_utc_iso()`,
     and canonical `PullRequestRef.sort_key` in `models.py`.

2. **Clean `ghark/gh/` package & top-level `ghark/git.py` (`git.py`, `gh/{__init__,gql,schema,client}.py`, `config.py`, `discovery.py`, `store.py`, `watcher.py`, `server.py`)**:
   - Extracted local `git` / `gh` subprocess helpers and `github_token()` into
     top-level `ghark/git.py` (stdlib + `anyio` only), decoupling `config.py`
     and `discovery.py` from `gh.*`.
   - Made `ghark/gh/__init__.py` pure `from .client import *`, `from .gql import *`,
     `from .schema import *` re-exports controlled by each submodule's `__all__`.
   - Built `ghark/gh/schema.py` with frozen Pydantic v2 wire models using
     `AliasPath` and per-node fault isolation (`_parse_items`), named
     consistently (`gql_parse_*`, `rest_parse_*`) and parity-tested against
     `gh/gql.py` (`TIMELINE_TYPENAMES`, `CHECK_CONTEXT_TYPENAMES`).
   - Flattened `ghark/gh/client.py` with `_GraphqlResponse`, `_CommentPage`,
     unified `_run_chunk`, decomposed `_finish_observation()`, and
     `package_version()` sourced from `importlib.metadata`.

3. **`SessionService` + Pydantic MCP tool schemas + top-down layout (`server.py`)**:
   - Extracted cohesive `SessionService` owning session subscriptions,
     persistence, discovery, wake-flag clearing, and tool dispatch—eliminating
     6-arg helper threading and dual `persister` branches.
   - Replaced handrolled `TOOLS` JSON-Schema dicts with Pydantic input models
     over low-level `Server` (preserving public
     `experimental_capabilities={"claude/channel": {}}`) and reordered
     `server.py` top-down (`main` → `serve` → `create_server` → `SessionService`).

4. **Craft & top-down alignment across remaining modules (`watcher.py`, `store.py`, `wake.py`, `hooks.py`, `discovery.py`)**:
   - `watcher.py`: Top-down layout (`PullRequestPoller` + extracted pure
     `BackoffPolicy`), monoidal `_PollOutcome.merge()`, and typed `_PollClient(Protocol)`.
   - `store.py` & `wake.py`: Top-down layouts, single Layer 1
     `write_text_atomic()`, shared `format_validation_error()`, and flattened
     lease/sweep helpers.
   - `hooks.py` & `discovery.py`: Top-down layouts and frozen `_Heredoc`,
     `_HeredocSpec`, `_ApiField`, and `_ApiRequest` dataclasses replacing raw
     2-/4-tuples.

**Constraints exercised**: C1, C2, C4, C7, C8, C9.

---

### Track 4: Expanded Wake Triggers and Setup Ergonomics *(Completed)*

**Goal**: Turn `ghark` into a configurable PR autopilot (waking on CI failures
and merge conflicts by default, with opt-in triggers for other workflows) and
remove manual JSON setup friction.

**Changes**:
1. **Trigger model & configuration (`models.py`, `gh/gql.py`, `gh/schema.py`, `config.py`, `session.py`, `watcher.py`, `wake.py`)**:
   - Introduce `WakeTrigger(StrEnum)` and configurable defaults via
     `GHARK_WAKE_ON` (supporting explicit lists or delta modifiers like
     `+approved,-conflict`) plus optional per-PR `wake_on` and `reviewers`
     arguments on `subscribe` (typed via Pydantic tool args).
   - Generalize `wake.raise_flag()` and `wake.wake_message()` to be data-driven
     over `Mapping[WakeTrigger, Sequence[PullRequestRef]]` rather than hardcoding
     per-trigger keyword arguments and `if` branches.
   - Add new timeline event fragments in `gh/gql.py` paired 1-to-1 with
     response models in `gh/schema.py` and typed `ActivityDetail` variants in
     `models.py`.

   | Tier | Triggers | Default | Notes / Guardrails |
   |---|---|---|---|
   | **Core & autonomous action** | `review`, `merged`, `closed`, `ci_failure`, `conflict` | **ON** | `ci_failure` & `conflict` wake at most once per `head_oid` transition; `SERVER_INSTRUCTIONS` tells Claude to stop and report if CI looks unrelated/flaky or fails repeatedly. |
   | **Workflow opt-in** | `approved`, `ci_success`, `behind`, `reopened`, `review_requested`, `ready_for_review`, `labeled`, `comment_edited` | **OFF** | Opt-in via `GHARK_WAKE_ON` or `subscribe(pr, wake_on=...)`. |
   | **External commenters** | *(never a blind wake trigger)* | **OFF** | Opt into bot/teammate reviews explicitly by adding logins to `GHARK_REVIEWERS` or per-PR `reviewers`. |

2. **Multi-agent signature marker (`models.py`, `hooks.py`, `server.py`)**:
   - Recognize an optional invisible HTML marker (`<!-- ghark:agent -->`)
     alongside `CLAUDE_SIGNATURE` in the shared `has_agent_signature()` helper
     so Codex and other agents can reply without self-wake loops.
3. **Setup, diagnostics, and inspection (`cli.py`, `server.py`, `git.py`)**:
   - Build `cli.py` with `typer` (defaulting to `serve` for backwards
     compatibility):
     - `ghark setup`: Idempotently installs/updates `ghark`'s Claude Code hooks
       in `~/.claude/settings.json` (or `--project`) via shared
       `write_text_atomic()` using direct console-script paths rather than
       `uv run` to eliminate per-call `uv` overhead and venv lock contention.
     - `ghark doctor`: Uses `git.py` and state inspection to check GitHub
       host, token resolution, and API connectivity, `gh` availability, hook
       wiring, state dir permissions, and active leases.
   - Optional `poll_now` / `status` MCP tools on `SessionService` (trigger an
     immediate poll and inspect `BackoffPolicy` / rate-limit / watch state;
     useful for Codex and debugging).
   - Optional `GHARK_HOST` / `GH_HOST` support for GitHub Enterprise Server
     when configured (defaulting to `github.com` / `api.github.com`).

**Constraints exercised**: C1, C3, C4, C5, C6, C7, C8, C9.

**Done when**: `ci_failure` and `conflict` wake once per broken `head_oid` with
full diagnostic context; opt-in triggers work via `GHARK_WAKE_ON` and
`subscribe`; `ghark setup` is idempotent and `ghark doctor` reports actionable
health checks; `DESIGN.md` and `README.md` reflect all shipped features.
