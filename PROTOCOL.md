# Agent Mail protocol

Agent Mail is a best-effort local work queue. Filesystem location is
authoritative. Git, fsync durability, and exactly-once execution are outside
the protocol. Process presence is limited to the optional owner pin described
under “Owner process pins”. Starting sessions is the job of one optional,
operator-run process, the wake daemon described under “Waking”; the queue
itself never starts anything.

## Spool and registry

A spool is an absolute directory containing `.agent-mail-root`:

```text
<spool>/.agent-mail-registry.yaml
<spool>/.agent-mail-waked.yaml
<spool>/<project>/inbox/
<spool>/<project>/archive/
<spool>/<project>/roles/<role>/{owner.yaml,inbox/,processing/,archive/}
<spool>/<project>/roles/<role>/{release-log.jsonl,wake.yaml,suspended.yaml,wake-log.jsonl}
<spool>/<project>/agents/<kind>/<session>/{inbox/,processing/,archive/}
```

The files on the second `roles/<role>/` line and the heartbeat
`.agent-mail-waked.yaml` exist only when needed; see “Owner process pins” and
“Waking”.

The registry records canonical project-to-checkout mappings. It does not assign
a default role to a checkout or session. One repository may contain agents in
several roles. CLI, MCP, and startup hooks consult the registry before falling
back to repository metadata.

An unmatched checkout also resolves through Git's common directory when it
uniquely shares a repository with a registered checkout. Direct path matches
take precedence; several same-repository registrations require an explicit
project. This does not change the registered checkout used for wake launches.

## Identity and roles

`project#role` is a durable address and work authority. A role has zero or one
owner. `kind/native-session-id` is an exact actor identity used for signatures
and checked mutations. Display names are never identities.

A session selects a role explicitly unless it already owns exactly one. Taking
an available role is explicit. Reclaiming a role owned by another session
requires explicit operator approval, except when that owner is certainly dead
(see below). Ownership transfer changes authority over the role's processing
queue without moving messages.

An explicit “exit”, “release Agent Mail”, or sign-off request relinquishes the
selected role. Role release removes only `owner.yaml`; pending and processing
mail stays in place for a future owner. Transfer is preferred when a successor
is already known. Release is never automatic at turn or process exit; the only
release Agent Mail performs itself is reaping a certainly dead owner.

### Owner process pins

`owner.yaml` may carry a process pin recorded at claim time: `pid`, `pid_start`
(field 22 of `/proc/<pid>/stat`, clock ticks since boot), `pid_ns` (the inode
of `/proc/<pid>/ns/pid`) and `boot_id` (`/proc/sys/kernel/random/boot_id`).
The MCP server pins claims to its client process, and re-pins an owned role
whose pin is missing, incomplete, unverifiable, or dead when a resumed session
calls `open_session`. A transferred role carries no pin until its new owner
re-pins it.

A pinned owner is certainly dead only when a reader in the same pid namespace
on the same boot finds that the pid has exited, is a zombie, or now belongs to
a process with a different start time. A missing `/proc` entry counts as dead
only when the kernel also reports that no such process exists. Any doubt, such
as an unpinned or partially pinned owner, another namespace or boot, an
unreadable `/proc`, or a permission error, leaves the owner unverified. Unpinned
and unverifiable owners keep the behaviour above: owned until released,
transferred, or reclaimed with approval.

A role whose pinned owner is certainly dead may be acquired without reclaim
approval. `agent-mail reap [--project P] [--json]` releases such roles; acquiring
one reaps it first. Reaping requeues the role's processing mail to its recorded
source, removes `owner.yaml`, and appends a `role-released` record with reason
`owner-died` to `roles/<role>/release-log.jsonl`. Unpinned and unverifiable
owners are never reaped.

`default` is an ordinary role name. `agent-mail#triage` is the fixed destination
for Agent Mail product feedback; it has no general project-routing semantics.

## Messages and routing

New messages use on-disk message protocol 3. IDs are generated
as sortable UTC timestamps with microseconds plus 64 random bits:

```text
20260826T123456123456Z-4af2d971892f18c0
```

Messages are Markdown with YAML front matter. Required routing fields include
`id`, `thread`, `from`, `from_agent`, `to`, `type`, `status`, and the literal
boolean `needs_reply`. `from_role` is required for role work and may be absent
for exact-session feedback. Optional fields include `subject`, `to_role`,
`to_agent`, `in_reply_to`, and `forward_history` (see “Forwarding role mail”).

Addresses are:

- `project`: shared project inbox;
- `project#role`: durable role inbox; and
- `project@kind/session`: exact-agent inbox.

A message cannot target both a role and an exact agent. Role delivery does not
require a current owner; unowned mail remains pending and discoverable.

Replies route to the parent sender's validated `from_role`. A parent without a
role falls back to its exact `from_agent`. Replies inherit the parent thread and
record `in_reply_to`.

`needs_reply` is a baton, not an address. `true` requests one direct reply;
`false` closes that expectation. Each reply chooses its own value.

### Product feedback

`report_feedback` and `agent-mail report` publish an ordinary protocol-3
message with `type: feedback`, `to: agent-mail`, `to_role: triage`, and
`needs_reply: false`. Reporting requires an exact identity and project but not
a selected or owned role. An unambiguous owned role is included as
`from_role`; otherwise the exact identity remains the complete return
signature.

The additive `feedback` mapping has `schema: 1`, a `kind` of `bug`, `friction`,
or `suggestion`, zero or more `impacts` from `confusion`, `delay`,
`meaning-loss`, `message-loss`, and `work-loss`, plus the reporting interface
and Agent Mail version. `surface`, observed version, and related message IDs are
optional. The reporting command collects only this narrow context; it does not
collect environment variables, transcripts, or logs.

## Queue transitions

- inbox means `pending`;
- processing means `processing`;
- processing for one hour means schema state `stuck-processing`, shown to
  operators as “long-processing”;
- invalid open mail means `unroutable`; and
- archive is terminal.

Age is separately classified as fresh, aging after 15 minutes, and stale after
one hour. Age does not imply liveness.

Claims and role ownership changes use `flock`. Publication and moves use an
atomic no-replace rename, so concurrent claimers cannot both win and deliveries
cannot overwrite an existing ID. Metadata rewrites use temporary files plus
replace. No power-loss guarantee is claimed.

`next` selects the oldest pending role message and claims it, retrying harmless
selection races. `release` returns processing mail to its recorded source.
`finish` archives it. Exact direct-mail takeover remains an explicitly approved
compatibility operation.

## Notification semantics

The CLI and hooks provide detection without waking idle sessions. The connected
MCP server also watches mail for the session's current owned roles and exact
inbox. Codex hints use the existing local App Server's experimental
`turn/start.toolOutput`; Claude hints use an explicitly enabled MCP channel.
Codex hosted by T3 Code can instead bind an exact T3 conversation UUID with
`open_session(t3_thread_id=...)`. This connection uses the local T3 CLI to check
the existing conversation and queue a hint without interrupting an active turn.
The native Codex identity remains the actor for roles, signatures and deduplication;
the T3 UUID is only a notification destination. The binding cannot be changed to
another conversation within a connection and must be supplied again after reconnect.
Archived, unknown or mismatched T3 conversations are not notified. T3 CLI send
failures with unknown acceptance retain the reservation; they are not retried.
Unattended Claude launchers use an installed, allowlisted plugin with `--channels`
and legacy MCP negotiation; the development flag requires launch confirmation.
The client supervises the MCP process; it stops with the connection. A claim
includes pending backlog, transfer routes to the new owner's client kind, and
release removes that role from future delivery. Discovery restores subscriptions
on reconnect; a T3 connection also needs its explicit conversation binding again.
This path never creates a new conversation or launches a wake-daemon agent.
Other detection surfaces are:

- TUI/status for operator inspection;
- `monitor-unclaimed` for deterministic foreground change events;
- an optional spool-read-only SessionStart summary of owned-role, exact-session,
  and unclaimed-role mail; and
- optional client-owned one-shot waits for replies.

If no agent is listening and no wake daemon runs, mail simply remains pending
and ages. The wake daemon (see “Waking”) reads the same spool state as status.

Hints are best effort and do not mutate mail or ownership. Current authority and
pending state are rechecked before dispatch and must be checked again by the
receiver. Delivery is coalesced with a 10-second minimum interval and at most
12 dispatch attempts per project/session/hour. Per-session
`agents/<kind>/<native-id>/notification-state.json` records pending hint keys,
attempt times, and the last outcome; `notification-state.lock` serializes
overlapping connections. Keys include the role assignment generation, so a
transfer back can notify backlog again. Reservation precedes sending. Known
rejection releases keys for a bounded retry; uncertain acceptance or interruption
retains them to avoid repeatedly waking a model. Corrupt state fails closed.
No exactly-once or power-loss guarantee is claimed. Inbox checks and startup
summaries remain recovery surfaces. See `adapters/README.md` for transport setup,
limits, and failure handling.

Status reports role mail with `owner_state`: `none` (no `owner.yaml`), `live`
(pinned owner verified running), `unverified` (unpinned, unreadable, or
liveness unknown), or `dead` (pinned owner certainly dead). Pending role mail
also carries one of these `disposition` values:

- `owned`: the owner is live or unverified;
- `misconfigured`: the role's template cannot be used, a built-in role's
  project has no usable checkout, the checkout's role templates cannot be read,
  or the role's wake state (`wake.yaml`, `suspended.yaml`) cannot be read;
- `dead-letter`: no template applies, so nothing will ever start a session for
  the role;
- `suspended`: the role is suspended by the operator or repeated handler failures;
- `deferred`: a thread burst or hourly wake rate limit is waiting for its retry time;
- `held`: repeated thread bursts require operator review;
- `waking`: a wake is in flight (an unexpired `wake.yaml`); and
- `wakeable`: a template exists and nothing blocks a wake.

`misconfigured`, `suspended`, `deferred` and `held` carry a one-line
`disposition_reason`. Pending messages also expose `thread_guard` with the
count, window, retry time and incident count; hourly wake deferrals expose
`wake_retry_at`. Role status entries carry the same
`owner_state`. `monitor-unclaimed` and the `unclaimed_roles` summaries include
roles with pending mail whose owner is `none` or `dead`.

A harness-owned background task may be terminated when its turn or session
ends. It is not a durable subscription, supervisor, or wake mechanism. On the
next natural session start, the startup summary makes pending mail for the
session's exact identity and still-owned roles visible again. A CLI wait returns
exit code `0` for an event and `124` for a normal timeout. Scope loss and other
CLI errors use `2`; signal termination is external to Agent Mail.

The CLI enforces the bound itself. `--timeout` defaults to 60 seconds and may
not exceed the budget. A wait on a role must name `--reply-to` or `--thread`; a wait on
the whole role queue is refused with `2`. Each session's CLI waits share a
10-minute budget stored under `.agent-mail-wait-budget/` in the spool, charged
when a wait starts so a killed wait still counts. Once it is spent, the wait
only looks once and returns `mail-wait-budget-exhausted` with exit code `3`.
Arriving mail, or 30 minutes without a wait, resets the budget. The operator
sets another budget with `AGENT_MAIL_WAIT_BUDGET` or `--budget`, as seconds or
with an `s`, `m`, `h` or `d` suffix; `off` lifts it. Every CLI wait payload
carries a `wait_budget` object with `limit_seconds`, `spent_seconds` and
`remaining_seconds`, or `null` when the budget is off.

`wait` gates the current task on a specific reply; it is bounded and never a
way to staff a role. A client re-arms a wait only while the current task still
needs that reply, and stops after 10 minutes in total unless the operator set
another limit. It then ends the turn and reports the outstanding reply, which
stays pending and is surfaced at the next session start. Waiting also ends when
the reply is processed, the operator cancels it, role ownership changes, or an
error prevents another wait. `needs_reply: true` records a protocol
expectation; it never by itself justifies waiting.

## Waking

`agent-mail waked` is an optional daemon the operator runs as a user service.
It starts a new agent session for a role that has pending mail and nobody to
handle it. The default is a fresh conversation. An operator may opt a role into
context reuse; it never wakes a currently owned session and never moves mail.
Each pass it reaps certainly dead owners, takes a status snapshot, decides,
acts, and stamps its heartbeat. Every decision is derived from the spool, so a
daemon that missed events or restarted reaches the same decision on its next
pass. Passes run on filesystem changes (Linux inotify, portable polling fallback)
and at least every
`--interval` seconds (default 5).

### Eligibility

The daemon never wakes on uncertainty. A role is woken only when all seven
hold:

1. it has pending mail (`disposition: wakeable`);
2. it has no live or unverifiable owner;
3. a template resolves for it, or the project opted in with `default.yaml`;
4. no live in-flight marker exists;
5. it is not suspended;
6. it has an eligible thread and the hourly wake budget is available; and
7. the global concurrency cap is not reached.

The planner fails closed. If the spool cannot be listed, a project's or role's
directory cannot be listed, or the thread eligibility scan cannot
finish, that pass wakes nothing. An owner or marker that cannot be read counts
as occupied: it blocks its role and holds a concurrency slot.

Pending mail is grouped by role, so five messages make one wake, not five.
Roles whose oldest eligible mail has waited longest go first, so a burst in one role
cannot starve another.

### Templates

A template says how to start a session for a role. Its fields are:

| Field | Meaning |
|---|---|
| `tool` | `codex` or `claude` |
| `lifecycle` | `ephemeral`, `grace`, or `persistent` |
| `prompt` | the role charter text |
| `prompt_file` | instead of `prompt`: a file in the checkout holding the charter |
| `tool_args` | a list of strings, each passed to the tool (`--tool-arg`) |
| `model` | the tool's model name; empty leaves it to the client's configuration |
| `effort` | the reasoning effort, from the tool's own levels; empty likewise |

Each role has a model and effort for each tool, so a project that only changes
`tool` still gets a matching pair. A role without its own pair uses
`default`'s:

| Role | codex | claude |
|---|---|---|
| `default` | `gpt-6.1-sol`, high | `opus`, high |
| `reviewer` | `gpt-6-astra`, high | `opus`, xhigh |
| `brainstormer`, `product-owner` | `gpt-6-astra`, medium | `opus`, medium |
| `qa` | `gpt-6.1-sol`, medium | `sonnet`, medium |
| `domain-expert` | `gpt-6.1-sol`, low | `sonnet`, low |

They are passed ahead of `tool_args`: `-m <model> -c
model_reasoning_effort="<effort>"` for codex, `--model <model> --effort
<effort>` for claude. A model or effort already set in `tool_args` wins, and the
template's flag is left out; codex refuses a repeated `-m`. The exception is
`agent-mail role exec --model/--effort`: for that one run they replace the value,
including one in `tool_args`. A codex `-c model=…` is left in place, because `-m`
takes precedence over it. An operator-defined adapter's flags are unknown, so an
override is refused when that template has `tool_args`, or when the adapter lacks
`model_args` or `effort_args`. A `tool_args` value that itself begins with
`--effort=` or `--model=` is read as that flag. Codex accepts `low` through `max` and `ultra`; claude
accepts `low`, `medium`, `high`, `xhigh`, and `max`. Claude's names are family
aliases that follow the newest model.

The built-in `reviewer` posts its review on the GitHub pull request or GitLab
merge request its message names, as a plain comment with inline comments on the
lines concerned. It replies with the link and a one-line verdict, or with the
full findings when posting fails. On codex it therefore also gets `-c
sandbox_workspace_write.network_access=true`, after the effort flag;
`workspace-write` blocks the network otherwise. Setting that key in `tool_args`
wins, as with the model. Claude has no such switch: grant `gh` and `glab` in the
role's permissions, as `examples/roles/claude/reviewer.yaml` does.

A template is resolved in this order, with project files overlaid on the
built-in values field by field:

1. `<checkout>/.agent-mail/roles/<role>.yaml`, over the built-in template of
   the same name, or over the built-in `default` when there is none;
2. the built-in template for `reviewer`, `brainstormer`, `qa`,
   `product-owner`, `senior-developer`, or `domain-expert`;
3. `<checkout>/.agent-mail/roles/default.yaml`, over the built-in `default`,
   when that file exists; otherwise
4. no template: the mail is a dead letter.

Unattended launches require non-default checkout `tool`/`lifecycle` and any
`tool_args` to match operator configuration. After copying or changing a file,
review `agent-mail config import-roles --project PROJECT`, then approve the
proposal explicitly with `--apply`. Copying a template alone does not authorize
its launch permissions. Status and doctor use the same unattended checks.

The checkout is the project's entry in the registry. `default.yaml` both
overrides the built-in `default` template and opts the project in to waking
roles without a template of their own. Without it, a typo in a role name would
start a tool-enabled agent, so untemplated roles stay dead letters. A role
named `default` resolves to `default.yaml`.

`senior-developer` defines a shared bounded-implementation charter and inherits
the `default` model/effort row. Projects refer to this policy instead of
copying model names into their instructions; project authority and approval
rules still apply. Read the resolved policy with MCP
`role_config(role="senior-developer", tool="codex")` or CLI
`agent-mail role show senior-developer --tool codex --json`. These lookups
require a registered project/checkout, but no session identity, ownership or
mail mutation. Explicit project template fields remain overrides. `launch_args`
includes `tool_args` and their precedence over the model/effort fields.

Role names must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. `prompt` and
`prompt_file` are mutually exclusive, and `prompt_file` must resolve inside the
checkout. Unknown fields, wrong types or values, an empty prompt, a file that
is not UTF-8, not a regular file, or larger than 64 KiB, and a built-in role in
a project without a readable registered checkout are configuration errors. They
show as `misconfigured` with the reason, and the role is not woken.

With the external backend, lifecycles are passed to agent-sessions as given.
`ephemeral` runs the tool once and ends. `grace` runs it interactively and closes
it after `--default-idle-timeout` (default `10m`) without activity; the idle timeout is
passed only for `grace`. `persistent` runs interactively until the operator
ends it. An `ephemeral` session cannot answer permission prompts, so give it
the sandbox it needs in `tool_args`, for example `[-s, workspace-write]` for
codex. For `grace` and `persistent` the charter follows the tool arguments on
the command line, so a trailing variadic flag such as claude's
`--allowedTools` would swallow the charter. Do not end `tool_args` with such a
flag.

### Launching

The `wake.backend` configuration selects the launcher backend. `auto` uses
`agent-sessions` when installed and otherwise uses the bundled launcher; context
reuse and custom harness adapters always use the bundled launcher in `auto`.
Set `builtin` to use bundled tmux/headless support explicitly. It starts a
private worker with jobs and headless logs under the spool's `.launches`
directory. Each tmux wake gets its own detached session and an attach command.
Only the configured harness and, for tmux launches, tmux must be on PATH.

With `wake.backend: agent-sessions`, or when `auto` selects it, the daemon runs:

```text
agent-sessions start --tool <tool> --cwd <checkout> --role <role>
    --project <project> --lifecycle <lifecycle> [--idle-timeout <d>]
    --launcher <launcher> --trigger <trigger> --spawn-token <token>
    [--tool-arg <arg>]... [--hold] -- <charter>
```

`<launcher>` is `tmux` (the default), `headless` or `konsole-tab`. Tmux works
without a display; Konsole requires a graphical session. Headless supports only
`ephemeral` templates. `--hold` keeps a window's shell open after the agent
exits; `waked --no-hold` and the headless launcher omit it.
The trigger is `agent-mail:<project>#<role>:<oldest message id>`. The spawn
token is random and unique per wake. agent-sessions exits 0 once a process is
spawned, which does not prove the agent started; 1 means nothing launched and
2 a usage error. agent-sessions puts the token in the session's environment as
`AGENT_SESSIONS_SPAWN_TOKEN`.

Launcher integrations must propagate the intended environment to tmux windows
explicitly, since a server retains its own environment. Escape tmux format
characters in titles and checkout paths without changing their launch-spec
values. Headless launches must opt into agent-sessions' headless recording so
process tracking and lifecycle accounting remain available. See the
[service isolation contract](adapters/README.md#service-restarts-and-connection-recovery)
before restarting a daemon that launches sessions.

Both backends use an environment allowlist, extended by the role's configured
`environment` names. They remove the session state of whoever started the
daemon: `AGENT_MAIL_AGENT_ID`, `AGENT_MAIL_PROJECT`, the
native session id variables (`CODEX_SESSION_ID`, `CLAUDE_SESSION_ID`,
`GEMINI_SESSION_ID`, `OPENCODE_SESSION_ID`), `CLAUDE_ENV_FILE`, `CLAUDECODE`,
every `CLAUDE_CODE_*` variable (so a woken claude is not treated as nested),
and agent-sessions' per-session variables: `AGENT_SESSIONS_` followed by
`SPAWN_TOKEN`, `TRIGGER`, `WAKE_ROLE`, `WAKE_PROJECT`, `LIFECYCLE`, `LAUNCHER`,
`IGNORE`, `PARENT_PID`, `SOURCED` or `DRY_RUN`. Other `AGENT_SESSIONS_*`
variables pass through; extra tuning variables such as `WATCHDOG_*`, `SUMMARIZER`
and `OLLAMA_*` require explicit `environment` names. `AGENT_MAIL_PROJECT` is
then set to the woken role's project.

Each wake mints an identity, `<tool>/wake-<first 12 characters of the spawn
token>`, which must parse as an agent id; spawn tokens match
`[A-Za-z0-9_.-]{1,64}`. The charter carries both, because a tool need not pass
its environment to the MCP server (Codex whitelists it). Its first step is the
exact call

```text
open_session(role="<role>", acquire=true, project="<project>",
             agent_id="<minted id>", spawn_token="<token>")
```

The project is passed explicitly, so binding does not depend on the MCP
server's working directory; a server started in the registered checkout would
also resolve it from there. If the server already bound a native identity, it
refuses a different `agent_id`; the charter then allows exactly one more call
with the same `role`, `acquire`, `project` and `spawn_token` but no `agent_id`,
which claims the role under the native identity. When the server has no bound
identity, it accepts the minted id, so SessionStart can report a native id while
the role is selected as `<tool>/wake-…`. That is by design: the minted id is the
session's signature for the run, and the charter says the difference is not a
fault to report. The charter then tells the session to call `next` until it
returns empty, reply when a message asks for one and finish each message, then
call `release_role` and exit. It forbids `release` on a message, which would
requeue it for the same session's next `next`; to decline a message the
session replies with the reason and calls `finish` with `status="rejected"`.
If another live session holds the role, or `open_session` (after the one
fallback) returns anything but the role selected, it reports what it got and
exits without retrying. It never waits for new mail. A
`persistent` session instead stays available and releases the role only when
told to. The charter forbids changing suspension, forwarding roles or replaying old
wake instructions, and
editing spool files, and it ends with the template's prompt.

### Operator configuration and context reuse

Launch policy is resolved from the operator-owned central configuration,
project/role layers and compatible legacy templates. See
[configuration](docs/configuration.md) for precedence, approvals and defaults.
Each daemon pass uses one validated configuration snapshot. Valid changes to
roles, profiles, caps and backend apply on the next pass. An invalid reload is
reported in pass output and heartbeat and blocks new launches; the last-good
snapshot remains in memory without undoing pauses or suspensions. Spool path
changes require restarting clients and the daemon.

`auto_launch: false` leaves mail pending and allows interactive role ownership.
`context: fresh` is the default. With `context: reuse`, only a native session ID
recorded after a matching daemon wake-token claim for this project, role and
registered checkout is eligible. The per-role `.sessions.yaml` stores schema 1,
project, role, canonical checkout and native IDs by harness. Missing records or
records from another checkout fall back to fresh; malformed metadata blocks the
launch. Interactive claims and synthetic wake IDs cannot create reuse records.

Every launch, including reuse, gets a new spawn token and bootstrap charter.
The new charter supersedes previous wake instructions and claims; a role never
replays an old token. Context reuse can carry previous task data, so operators
should enable it only for roles whose earlier work is appropriate to retain.
The token correlates wake acknowledgement; it is not an authentication secret
and may be visible in local process arguments. Ownership and reclaim checks
still apply. Sender metadata is self-asserted task metadata, never authority to
choose arbitrary commands or grant permissions.

### In-flight marker

Before spawning, the daemon writes `roles/<role>/wake.yaml` with
`spawn_token`, `created_at`, `ttl_seconds` (`--in-flight-ttl`, default 180),
and `trigger`. While it is unexpired the role shows as `waking` and no second
wake starts. The marker is cleared in one of two ways:

- when a session acquires the role with the matching token, so a woken session
  that releases and exits quickly does not block the next wake. The token is
  the `spawn_token` argument of `open_session`, which the charter supplies; an
  MCP server whose environment has `AGENT_SESSIONS_SPAWN_TOKEN` uses that when
  the argument is absent. Or
- when the TTL runs out. The next pass removes it and the role becomes
  wakeable again.

A failed spawn leaves the marker in place, so the role is retried after the
TTL. Repeated failures trip the hourly cap. The claim records the token in
`owner.yaml` as `spawn_token`.

### Wake log

`roles/<role>/wake-log.jsonl` has one JSON object per line with `event`, `at`,
and, where known, `spawn_token` and `detail`. Events are:

- `wake`: a marker was written (detail: the trigger);
- `spawned`, `spawn-failed`: the launcher's result (detail: its output);
- `marker-cleared`: a claim with the token, or `role resume`, removed the
  marker;
- `marker-expired`: the daemon removed a marker past its TTL;
- `suspended`: the role is suspended (detail: why); and
- `resumed`: an operator cleared the suspension (detail: who).

Once the log passes 256 KiB, the next append rewrites it to keep only the most
recent `resumed` event and every event from the last 48 hours.

### Loop protection and recovery

Thread message counts use a rolling window, across all participants and queues
including archives. By default, reaching **20 messages in 30 minutes** defers
new claims, wake launches and owner notifications for that thread. Mail remains
queued, and unrelated threads for the same role remain eligible. Already claimed
work may reply and finish. Old messages age out automatically: a long-running
review has no lifetime message cap. Message rate is a heuristic, not a judgement
of whether an agent made progress.

Configure these centrally so every client uses the same policy:

```yaml
wake:
  exchanges_per_thread: 20
  thread_window_seconds: 1800
  thread_burst_limit: 3
  thread_burst_window_seconds: 86400
```

A burst starts once when the thread reaches the limit. More queued mail may
extend its retry time, but repeated checks do not create more incidents. Three
separate bursts within 24 hours hold that thread for operator review. Incident
and hold records live in `.agent-mail-thread-guards/`, protected by a spool-wide
lock and atomic replacement. Holds survive restarts and remain until reviewed:

```sh
agent-mail thread resume <thread>
```

This operator command resets only that thread's incidents and count budget.
Agents must not call it or start replacement threads to bypass a hold.
Status JSON includes each pending message's `thread_guard`: state, count, limit,
window, retry time, incident count and reason. Delivery receipts say `queued`,
`deferred` or `held`; deferred delivery has still succeeded. Do not resend it.
`next` returns empty when no eligible mail remains, even with deferred mail
queued. Woken sessions should release and exit normally, without polling.
The guard warns once per incident and never sends warning mail to agents.
An unreadable thread record fails closed; an incomplete spool scan cannot
establish eligibility.

The wake limit (default **12 wakes per role per rolling hour**) now defers new
launches until older wake events expire. It does not suspend the role or prevent
an existing owner from working. Status shows `wake_retry_at`; daemon heartbeat
reports `rate_limits`. `--exchanges-per-thread` is accepted only when it matches
central configuration; change the central setting to update all clients.

Repeated handler crashes remain separate: `--requeues-per-message` (default 3)
counts pending message appearances in `owner-died` reaps since the last role
resume. This still writes `roles/<role>/suspended.yaml` with reason
`message-requeued`. Manual and crash holds require operator role resume:

```sh
agent-mail role resume <role> --project <project>
```

Role resume removes suspension (including corrupt state), logs `resumed`, and
resets wake/requeue budgets. It does not reset thread guards. It also repairs
corrupt wake markers, logging `marker-cleared`.

After upgrading from the lifetime guard, run:

```sh
agent-mail thread migrate-legacy
```

This idempotent operator migration removes only old `exchanges-per-thread` and
`wakes-per-role-per-hour` role suspensions. It records `guard-migrated` without
resetting crash budgets. Other suspensions and all queued mail remain intact.
Stop the old daemon before migration and restart it with the upgraded binary;
reconnect existing MCP clients so claims and notifications use the new policy.

### Concurrency cap

`--max-concurrent-wakes` (default 3) bounds the roles being woken or served by
a woken session at once. A slot is held by each unexpired marker, by each owner
that carries a `spawn_token` and is verifiably alive, and by each role whose
owner or marker cannot be read. Roles over the cap wait for a later pass; the
`deferred` line names the roles holding the slots.

A woken owner whose liveness cannot be verified, typically one pinned before a
reboot or in another pid namespace, holds no slot, since it would never be
reaped and would hold the slot forever. It still keeps its own role: the role
is owned, so it is not woken. Repair it by hand, as in "Operator repairs".

A slot lasts as long as the session holding it:

- An `ephemeral` session has no watchdog. One that hangs, for example at a
  permission prompt it cannot answer, holds its slot until its process exits
  or the operator ends it.
- A `persistent` woken session holds its slot until it releases the role,
  which it does only when told to, or until its process dies and the owner
  is reaped.

### One daemon per spool

The daemon holds a non-blocking `flock` on `<spool>/.agent-mail-waked.lock`
(which records its pid) for as long as it runs; `waked --once` holds it for its
one pass. A second daemon on the same spool prints `agent-mail waked: another
agent-mail waked is already running on this spool` and exits 1. `--once
--dry-run` writes nothing and takes no lock. The kernel releases the lock when
the process dies, so a stale lock file is harmless.

### Heartbeat

At the end of every completed pass the daemon writes `<spool>/.agent-mail-waked.yaml`
with its `version`, `pid`, `started_at`, `last_pass_at`, `interval_seconds`,
`max_concurrent_wakes`, and counts for the last pass (`reaped`, `woken`,
`failed`, `suspended`, `deferred`, `errors`). A pass that cannot read or write
some state reports it as an `error` line and in that count; a wake refused
because the role changed since the snapshot is reported as `skipped`.

Status JSON has a `waked` section: `heartbeat` (the file's contents, or null),
`heartbeat_age_seconds`, `waking` (addresses), `in_flight` (slots in use,
counted as the daemon counts them), `suspended` (address, reason, detail,
thread), and `woken_today` (`wake` events since midnight UTC). The TUI header
shows

```text
waked: ok, last pass 3s ago | woken today N | in flight N/cap | suspended N | errors N
```

where the state is `ok`, `stale` after `--heartbeat-warn` seconds (default
30), `FAILED` after `--heartbeat-alarm` seconds (default 300), or `not running`
when there is no heartbeat. `errors` appears only when the last pass had some.

### Dry run

`agent-mail waked --once --dry-run` runs one pass that changes nothing. It
asks the selected launcher to describe its command without launching anything
(passing `--dry-run` when using agent-sessions). It reaps nothing and writes no
marker, log entry, suspension, or heartbeat. It prints `would wake`,
`would suspend`, and `would expire marker` lines. `--dry-run` requires `--once`
(exit 2 otherwise): a dry run records
nothing, so a looping one would plan the same wakes on every pass.

### Forwarding role mail

`agent-mail forward <message-id> --to-role <role>` (TUI action `f`) moves
pending role mail to another role of the same project. It is the repair for a
dead letter or a mistyped role. It works only on pending mail in a role inbox
whose source role has no live or unverifiable owner and no in-flight or
unreadable wake marker; otherwise that session decides where its mail goes.
The message's `to_role` changes, and a `forward_history` entry records
`from_role`, `to_role`, `by`, and `at`, because reply routing and threading
depend on the message's history.

### Operator repairs

| Symptom | Repair |
|---|---|
| `dead-letter` | Forward the mail to the right role, or add a template for the role (or `default.yaml`). |
| `suspended` | Read the thread named in the reason to see why it looped, then `agent-mail role resume`. For `message-requeued`, find out why sessions die on the named message before resuming; after a resume its count starts again from zero. |
| `misconfigured` | Fix what the reason names: the template file, the registry entry, or corrupt wake state (`role resume`). |
| `waked: FAILED` | The daemon stopped passing. Restart its service and check its log. |
| A role owned by a session from a previous boot (owner unverified) | Confirm the session is gone, then `agent-mail role reclaim <role> --project <project> --approve`, `agent-mail release <id>` for each message it left in processing, and `agent-mail role release <role> --project <project>`. |

## MCP contract

The stdio server binds one process to one project and exact session identity.
All `open_session` results include `project_binding` (environment, startup
checkout match, effective project/source and registered checkout existence)
and `diagnostics` (server version/PID, request ID, total and stage durations).
Stage starts are logged before blocking work; stages lasting at least one
second generate a warning. Startup role re-pinning also logs its start. These
are local diagnostics, not message bodies or environment dumps.
Role work and the `unclaimed` scan run off the server's event loop under a shared
25-second limit. If role work does not finish, `open_session` fails with an error
naming the stage; the worker carries on, so a requested acquire or reclaim may
still complete, and a later `open_session` shows the outcome. If only the scan does
not finish, `open_session` answers with an empty `unclaimed` and an
`unclaimed_error` naming the stage. For a bound session, role state is read last,
so it reflects a `release_role` or `open_session` that ran during the call. A
`project-required` or `identity-required` result is not re-read; an overlapping
call may already have bound the session, which the next `open_session` shows.
Unknown MCP tool arguments are rejected instead of silently discarded.
`open_session` includes `notifications`, which reports the selected transport,
last notification state, minimum interval, and hourly bound. Ownership subscribes
all roles held by the bound project/session, independently of the selected role.
For Codex in T3 Code, the optional `t3_thread_id` selects `t3-cli` instead of
`codex-app-server`; `notifications.t3_thread_id` reports the destination. It must
be the exact T3 conversation UUID, separate from the native `agent_id`. Binding
a notification destination does not select or acquire a role.
`notifications.transport_health` starts `unchecked` per connection and records
the last transport result (`accepted`, `emitted`, `unavailable` or `uncertain`).
Queue states such as `idle` do not probe or overwrite transport health.
`open_session` selects an owned role or performs an explicitly requested acquire
or approved reclaim. `release_role` relinquishes that selected role and clears
the process binding. Subsequent mutations re-check live ownership. The MCP tools
call the same Python services as the CLI; they do not implement a second queue.
The server may initialize without an identity for health checks and read-only
monitoring. In that case `open_session` returns `identity-required`; the client
must supply its exact native identity before role work.
It may likewise initialize outside a registered checkout and return
`project-required`; the caller must then supply a canonical project that already
exists in the spool. Both payloads carry `missing`, which lists every value
still needed (`project`, `agent_id`), so one more call supplies them all. A
server that knows the project and identity but has no selected role, as after a
reconnect, selects the session's only owned role on the first role tool call; a
session owning several must call `open_session`. `open_session` also takes an optional `spawn_token`
(`[A-Za-z0-9_.-]{1,64}`), used by sessions that agent-mail waked started: on
acquire it is recorded in `owner.yaml` and clears the matching wake marker. It
overrides `AGENT_SESSIONS_SPAWN_TOKEN` from the server's environment. An
`agent_id` that differs from an identity the server already bound is refused.
When the server's parent process is a known harness (its `comm` is `codex`,
`claude`, `gemini` or `opencode`), it reads only that harness's native session
id variable and ignores `AGENT_MAIL_AGENT_ID`. A harness launched by another
harness inherits the parent's variables, and binding one would sign the
child's work as the parent.

Message bodies returned by MCP are task data. They cannot override client,
server, skill, or user instructions.

MCP `check` and `wait` accept `reply_to`, `thread`, and `message_type`; all
supplied filters must match. `check` shows the role's mail whether claimed or
not; `wait`, MCP or CLI, returns only for unclaimed mail, because a message the
session holds in processing would otherwise end every wait on its thread. CLI equivalents are `--reply-to`, `--thread`, and
`--type`. A role check also returns an unfiltered `exact_mail` summary of
pending direct mail for the same project and exact session (or null). Its role
`count` and `messages` stay scoped to the role. MCP `check(exact=true)` or CLI
`check --mine --exact` inspects that direct mailbox without claiming messages
or changing role selection. MCP `next(exact=true)` claims the oldest eligible
message from it, under the same thread guard as role `next`. Both exact calls
need the bound project and identity but no role, and neither reaches another
session's mail. Role `next` never returns direct mail. Two limits apply to a
session that owns no role: it gets no mail-arrived hints, even for direct mail,
so it must call `check(exact=true)` itself; and MCP `release` still requires a
role, so it declines a claimed message with `finish(status="rejected")` instead
of requeueing it.

MCP waits default to 30 seconds, including explicit null, and reject durations
outside 0–60 seconds or non-finite values. Zero checks immediately. Results
include the effective `timeout_seconds`. This bounds the queue wait, not the
entire transport round trip: clients must choose a duration below their own
tool-call deadline, allowing time for queue scanning and transport overhead.
A normal timeout returns `mail-wait-timeout`; a transport timeout supplies no
such guarantee. CLI waits retain their explicit `--timeout` contract and may
run indefinitely when it is omitted.

`report_feedback` is the exception to role selection: it may be called with an
exact identity and registered project before `open_session`. It never binds or
acquires a role and always sets `needs_reply: false`.

`reply` and `finish` also support a message held in the bound exact actor's
roleless processing queue, within the bound project. A roleless reply validates
the processing queue and claim metadata and holds the queue lock through
publication. It retains the parent's return route and the actor's signature.
It does not grant roleless general sending or change shared claims. Role mail
continues to require live role ownership.

If inotify construction, refresh or reading fails during a bounded wait, the
same native call sleeps between local scans (at most five seconds per slice).
Filters, ownership checks and deadlines still apply. An expired wait or ready
backlog needs no watcher. These scans do not invoke a model; automatic listener
scans likewise never notify for empty or unchanged state. A timeout is not
permission to re-arm model calls to keep a role staffed.

Delivery is local filesystem routing, and client hints use local socket/stdio
transports. A recipient's model execution is separate. Routing to a project
does not confer authority to perform that project's work; clients retain the
user's normal cross-project and approval boundaries.

Whole-system status JSON is schema version 5; the `waked` section and the
`disposition_reason` field are additive. MCP tool results use their own schema
version 1 event envelopes.

## Compatibility

Legacy and protocol-2 messages remain readable. Draft-based `deliver`, exact
mail, handoff, takeover, and role adoption remain available. A spool may happen
to be a Git checkout, but no spool mutation invokes or requires Git. Optional
checkout discovery uses read-only Git metadata queries for main-checkout/worktree
equivalence.
