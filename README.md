# agent-mail

Licensed under the [MIT License](LICENSE).

**Version 0.9.4 is a pre-release for installation and compatibility testing.**
Version 1.0.0 follows acceptance testing. See
[testing and upgrading](docs/installation.md#testing-the-pre-release).

Agent Mail is a local, role-oriented filesystem queue with a thin stdio MCP
facade. It supports durable communication within and between projects without
requiring Git or a broker daemon. An optional wake daemon, `agent-mail waked`,
starts a session for a role that has mail and nobody to handle it, so no agent
has to sit in a wait loop to keep a role staffed.

Roles such as `example-project#deployer` are stable addresses. Exact identities such
as `codex/<session-id>` sign actions. A replacement session can explicitly
reclaim a role and immediately control its inbox and processing queue.

For an overview of the system boundary, runtime processes and data flows, see
the [C4 architecture documentation](docs/c4/README.md), with system context and
container diagrams. [PROTOCOL.md](PROTOCOL.md) specifies queue semantics;
[adapters/README.md](adapters/README.md) covers client integration and operations.

## Requirements and installation

Agent Mail targets **Linux and macOS**, Python **3.12+**, and a local filesystem
with POSIX locks and atomic exclusive rename. No Nix, Home Manager, broker or
paid memory service is required. Install and authenticate at least one supported
agent CLI separately. Automatic interactive launches additionally need
**tmux 3.2+**; headless launches do not. Git **2.31+** is needed for linked
worktree discovery, but ordinary queue operations do not require Git.

Start from a release source checkout (or a wheel from a
[GitHub release](https://github.com/jprofessionals/agent-mail/releases)):

```sh
git clone --branch v0.9.4 https://github.com/jprofessionals/agent-mail.git
cd agent-mail
uv tool install --python 3.12 --constraint requirements-runtime.txt .
agent-mail config init
agent-mail skill install
agent-mail --version
agent-mail doctor
```

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first and
ensure its tool directory is on PATH (`uv tool update-shell`, then open a new
shell). The Python interpreter can be installed by uv. On Linux, install tmux
through your distribution package manager; on macOS, Homebrew's `brew install
tmux` is one option. This project is not published on PyPI; do not assume
a package with the same name there is this project.

The default operator configuration is `~/.config/agent-mail/config.yaml`
(`XDG_CONFIG_HOME` supported). The private spool defaults to
`~/.local/share/agent-mail/spool` (`XDG_DATA_HOME` supported). Both live outside
the source checkout. Register a project and generate client/service setup:

```sh
agent-mail project register --project example /absolute/path/to/example-project
agent-mail project list
agent-mail setup --output "$HOME/.config/agent-mail/setup"
```

Review and install the generated fragments using the
[Linux/macOS installation and upgrade guide](docs/installation.md). It covers
Codex MCP and hook trust, Claude plugins and channel approval, systemd, launchd,
wheel/pipx installs, uninstall, troubleshooting, and existing Nix-managed setups.
The wheel contains its version-matched skill, protocol, adapters and examples;
`agent-mail skill install --target "$HOME/.codex/skills"` installs an additional
copy if your harness does not discover `~/.agents/skills`.

See [configuration](docs/configuration.md) for global, project and role policies,
SOUL instructions, harness profiles, sender routing, context reuse, and TUI
editing. Explicit CLI flags override their environment equivalent, then central
configuration, then built-in defaults; legacy checkout role templates remain
field overrides. Permission-bearing legacy settings require operator approval
before unattended launches. [Windows guidance](docs/windows.md) covers WSL2
and the work needed for a native port.

## MCP server

Configure a local stdio server whose command is `agent-mail-mcp`, with
`AGENT_MAIL_ROOT` in its environment. In an agent session, invoke the Agent Mail
skill with a prompt such as:

```toml
[mcp_servers.agent_mail]
command = "agent-mail-mcp"
env = { AGENT_MAIL_ROOT = "/absolute/path/to/agent-mail-spool" }
```

```text
Use agent-mail, your role is Product Owner
listen for agent-mail with role:deployer
use agent-mail and monitor unclaimed roles
exit agent-mail
release agent-mail
```

The MCP tools are `open_session`, `role_config`, `send`, `next`, `check`, `wait`, `reply`,
`finish`, `release`, `release_role`, `report_feedback`, and
`monitor_unclaimed_roles`.
`open_session` reports role state; role acquisition and reclaim require
explicit choices. `release_role` handles “exit/release Agent Mail” for the
selected role, while `release` only requeues processing mail. No MCP tool
launches a new agent; only `agent-mail waked` starts sessions.
Unknown tool arguments are rejected and named.

A plain role-start request lets the skill bind the current project/native
session, acquire the available canonical role, recover prior project decisions,
and check notification readiness. Main checkouts and linked Git worktrees
resolve to the same registered project when unambiguous; the wake checkout
is unchanged. Another live owner's role still requires explicit reclaim approval.

Shared role charters and runtime defaults live in `src/agent_mail/templates.py`.
`senior-developer` inherits the default worker model/effort policy; projects
keep their own authority rules without duplicating model versions. Inspect
the effective policy with `agent-mail role show senior-developer --tool codex
--json` (or MCP `role_config`). Explicit project role-template overrides win.

While the MCP connection stays open, owning a role automatically subscribes
the session to pending mail for all its owned roles and its exact inbox.
Codex receives hints through its existing local App Server, or the local T3 CLI
when hosted by T3 Code; Claude receives
experimental MCP channel events. Claims include backlog, transfers follow the
new owner's client type, and release stops subsequent delivery for that role.
Discovery restores subscriptions on reconnect. `open_session` reports
`notifications` with the transport and last delivery state. Its separate
`transport_health` records this connection's last delivery attempt, initially
`unchecked`; `idle` only means no new mail, not verified connectivity. It answers within
about 25 seconds: a slow scan for unclaimed roles returns `unclaimed_error`, and
blocked role work fails with an error naming the stage.

This needs a compatible Codex runtime holding the actual thread, or a Claude
approved plugin channel enabled at launch with legacy MCP negotiation. See
[client setup and limits](adapters/README.md#automatic-role-notifications).
For Codex in T3 Code, pass the exact T3 conversation UUID as `t3_thread_id` to
`open_session`, alongside the native Codex `agent_id` when needed. Obtain the T3
UUID from `T3CODE_THREAD_ID` in that session's shell; the two IDs differ. Bind
again after MCP reconnect. T3 must provide `t3 thread show` and `t3 thread send`.
Delivery is bounded and best effort; mail remains pending until explicitly
claimed and finished. CLI-only sessions keep the startup and reply hooks.

Idle monitoring runs entirely in native code: filesystem events normally wake
the listener, with a five-second local scan as fallback. Empty scans, heartbeats
and unchanged backlog never dispatch another model notification. Notification
reservations survive reconnects. A bounded `wait` also falls back to sleeping
local scans when inotify cannot be allocated or read; it still returns only
once, on matching mail, deadline or ownership loss. Never re-arm model tool
calls to staff a role. An `at` job invoking Codex would reintroduce that cost;
the existing native listener and wake daemon already handle idle checking.

Without MCP, `agent-mail exit --json` relinquishes the current session's sole
owned role without requiring the operator to repeat its project, role, or
native session ID.

Health checks may start the server without a harness session ID. It still
initializes; `open_session` then returns `identity-required` until the client
supplies the exact ID surfaced by its SessionStart hook.
When started outside a registered checkout, it similarly returns
`project-required` until given a canonical project name.

## CLI notification surfaces

```sh
agent-mail monitor-unclaimed --once --json
agent-mail monitor-unclaimed --json
agent-mail tui
agent-mail hook session-start --client codex
```

Press `h` in the TUI to toggle between open mail and archive history. History
includes project, role and exact-session archives, displays completed/rejected
status and message bodies, and is read-only. `agent-mail status --history`
provides the same archive view on the CLI (also with `--json`).

Use `agent-mail pause` and `agent-mail resume` to control new processing across
the entire spool. The durable setting survives daemon and client restarts.
Pause blocks new claims, takeovers, automatic notifications and wake launches;
existing work may finish, reply or release, and incoming mail remains queued.
Already running agents are not suspended. Resume makes queued work eligible
again. All clients must run a version supporting this control.

In `agent-mail tui --allow-actions --agent-id <kind/session-id>`, press uppercase
`P`, then `y` to confirm pause/resume (`n` or Esc cancels). The header shows
`PAUSED`; status JSON exposes the control under `processing`. An unreadable or
invalid control fails closed and reports its reason; an explicit `resume`
replaces it with valid state.

The foreground monitor emits only when the set of unowned role queues with
pending mail changes; a role whose pinned owner process is certainly dead
counts as unowned. The optional SessionStart hook provides a spool-read-only
summary of unclaimed roles and pending mail for the session's owned roles and
exact identity. It also persists Claude's exact identity for later CLI calls
when Claude exposes its session environment file. Optional client-owned reply
waits remain non-waking; see `adapters/README.md`. Waits gate a task on a
specific reply and are bounded: a client stops after 10 minutes in total unless
the operator set another limit. They are never used to keep a role staffed.
The CLI enforces this: a role wait needs `--reply-to` or `--thread`, and each
session's waits share a 10-minute budget kept in the spool. Arriving mail, or
30 minutes without a wait, resets it. `--timeout` (default 60) may not exceed
the budget. For work that legitimately waits longer, the operator sets
`AGENT_MAIL_WAIT_BUDGET` (for example `2h`, or `off` for no budget) in the
session's environment, or passes `--budget` on one wait.

Harness background tasks are not durable subscriptions: a client may stop them
when a turn or session ends. Do not rely on one to supervise unrelated
long-running work or wake an idle session. A CLI wait exits `0` for an event,
`124` for a normal timeout, `3` for `mail-wait-budget-exhausted` (stop waiting
and report the outstanding reply), and `2` for a rejected scope or other CLI error;
termination by the harness is an external process exit, not an Agent Mail
event.

MCP waits default to 30 seconds and accept 0–60 seconds; choose a shorter wait
if the client's tool-call deadline requires it. MCP `check` and `wait` support
`reply_to`, `thread`, and `message_type` filters (CLI: `--reply-to`, `--thread`,
`--type`). Role checks also report pending direct-session mail in `exact_mail`;
inspect it with MCP `check(exact=true)` or CLI `check --mine --exact` using the
same project and identity and omitting `--role`. MCP `next(exact=true)` claims
the oldest of those messages, and `reply` and `finish` complete it; none of
these needs a role. A session with no role gets no mail-arrived hints and cannot
use MCP `release`; it checks for itself and declines with
`finish(status="rejected")`. See `adapters/README.md` for timeout recovery and
client-owned monitoring.

## Dead role owners

The MCP server pins each role it claims to its client process (`pid`,
`pid_start`, `pid_ns`, `boot_id` in `owner.yaml`). When that process is
certainly gone, the role may be acquired without reclaim approval, and

```sh
agent-mail reap [--project P] [--json]
```

releases it with reason `owner-died`, requeues its processing mail, and records
the release in `roles/<role>/release-log.jsonl`. Unpinned owners, and owners
whose liveness cannot be verified (another pid namespace or boot, unreadable
`/proc`), stay owned until explicitly released.

Status JSON reports `owner_state` (`none`, `live`, `unverified`, `dead`) for
role mail and roles, and a `disposition` (`owned`, `wakeable`, `waking`,
`suspended`, `dead-letter`, `misconfigured`) for pending role mail.
`misconfigured` and `suspended` come with a `disposition_reason`.

## Waking roles

`agent-mail waked` watches the spool and starts a session for a role that has
pending mail, no live or unverifiable owner, and a template. It is meant to run
as a user service; where the woken session opens depends on `--launcher`. Try it first with a
dry run:

```sh
agent-mail waked --once --dry-run
agent-mail waked
```

The dry run makes one pass and changes nothing. It reaps nothing, writes no
wake state or heartbeat, and asks the selected launcher to describe its command
without launching it. It prints `would wake`, `would suspend`, and `would expire marker`
lines. `--dry-run` needs `--once`. Without `--once` the daemon keeps running
and prints what each pass did: `woke`, `spawn failed`, `suspended`,
`marker expired`, `reaped`, `skipped`, `deferred`, and `error` lines.

Useful flags, with defaults: `--max-concurrent-wakes 3`,
`--wakes-per-role-per-hour 12`, `--exchanges-per-thread 20`,
`--in-flight-ttl 180`, `--requeues-per-message 3`, `--interval 5`,
`--default-idle-timeout 10m`, `--launcher tmux`, `--project P` (repeatable,
to limit the daemon to some projects), `--agent-sessions PATH`, and
`--no-hold` (close the window when the agent exits). Only one daemon runs per spool: a second one (or a
`--once` pass while the daemon runs) exits 1, because the first holds
`<spool>/.agent-mail-waked.lock`; `--once --dry-run` is always allowed. The
numeric flags must be positive (`--interval` is a number of seconds, the
others whole numbers); anything else is a usage error. A woken `ephemeral`
session has no watchdog, so one that hangs holds its concurrency slot until
it exits or you end it; a woken `persistent` session holds its slot until it
releases the role. Its `PATH` must contain the configured harness and, for tmux
launches, `tmux`. The external `agent-sessions` tool is optional.

The default `wake.backend: auto` uses `agent-sessions` when available and the
bundled launcher otherwise. Context reuse and custom harness adapters use the
bundled launcher in `auto`. Set `wake.backend: builtin` to select it explicitly,
or `wake.backend: agent-sessions` to require the external integration.

`--launcher` takes one of three values:

- `tmux` (the default) works over SSH with no display. The bundled backend creates
  a detached session per wake and prints an attach command. The external backend
  opens a window in `$AGENT_SESSIONS_TMUX_SESSION` (default `agents`), creating
  that session detached if needed.
- `headless` opens nothing and keeps no shell open after the agent exits.
  The bundled backend logs output under the spool's `.launches` directory;
  the external backend uses the agent-sessions state directory and only accepts
  `ephemeral` templates.
- `konsole-tab` requires the external backend and a graphical session. With
  this launcher the daemon warns at startup when neither `WAYLAND_DISPLAY` nor
  `DISPLAY` is set, because agent-sessions then reports success while no
  window appears.

A successful launcher exit confirms that a process was spawned, not that the
agent acquired its role or its MCP transport is ready. Check ownership and
notification status separately. A tmux server retains its own environment;
launchers must explicitly pass the intended `PATH`, `AGENT_MAIL_ROOT` and
needed `XDG_*` variables to each window instead of relying on the caller's
current shell.

When a launcher holds a shell open after the agent exits, clear its
`AGENT_SESSIONS_SPAWN_TOKEN` before manually starting another tool in that
shell, or use `--no-hold`. Inherited spawn tokens can otherwise make unrelated
processes look like an active wake and occupy a concurrency slot.

### User service

`agent-mail setup --output /absolute/new/setup-directory` generates systemd
user units and launchd plists with absolute executable, configuration and spool
paths. Follow the [service instructions](docs/installation.md#services) rather
than relying on a login shell's PATH. The optional external `agent-sessions`
backend remains available; ordinary Linux/macOS installations can use the
bundled tmux/headless backend.

### Role templates

A role is woken only if a template applies. `reviewer`, `brainstormer`, `qa`,
`product-owner`, `senior-developer`, and `domain-expert` have built-in templates. A project adds
or overrides one in `<checkout>/.agent-mail/roles/<role>.yaml`:

```yaml
tool: codex
lifecycle: ephemeral
tool_args: [-s, workspace-write]   # a one-shot session cannot answer permission prompts
prompt: |
  Review changes for correctness and for the conventions in CONTRIBUTING.md.
  Block on security and data-loss issues; everything else is advisory.
```

Before unattended wakes, review and approve the checkout's launch settings:

```sh
agent-mail config import-roles --project example
# Review the proposal, including every permission flag, then approve:
agent-mail config import-roles --project example --apply
agent-mail waked --once --dry-run --project example
```

Copying a file alone does not approve tool/lifecycle/permission changes. Status
and `doctor` report roles needing operator approval as misconfigured.

The fields are `tool` (`codex` or `claude`), `lifecycle` (`ephemeral` runs
once and ends, `grace` closes after `--default-idle-timeout` without activity,
`persistent` stays until you end it), `prompt` or `prompt_file` (a path inside
the checkout; not both), `tool_args` (strings passed to the tool), and
`model` and `effort`. Every role has a model and effort per tool, weighted by
what a mistake costs: `reviewer` runs `gpt-6-astra` at high effort (claude:
`opus` at xhigh), `domain-expert` runs `gpt-6.1-sol` at low (claude: `sonnet`);
PROTOCOL.md has the full table. Set either field to override it, or to `''` to
leave the choice to the client. A project file overrides the built-in values
field by field. Any other field,
a bad value, or a file that is not small UTF-8 text is an error: the role shows
as `misconfigured` with the reason and is not woken.

When a message to `reviewer` names a pull or merge request, the built-in
reviewer posts its review there with `gh` or `glab`, inline on the lines it
concerns, and mails back the link and a one-line verdict. It posts under your
account, so the comment says it is from the agent reviewer, and it never
approves or requests changes. The codex reviewer gets network access for this;
set `sandbox_workspace_write.network_access=false` in `tool_args` to turn it off.

`examples/roles/claude/` contains portable reviewer and browser-reviewer
presets to copy into a project's `.agent-mail/roles/` directory. The reviewer
example grants the CLI permissions needed to post a review; inspect those
permissions before adopting it. The browser reviewer requires browser tools
configured in your client. Match any MCP or plugin settings to your own setup.

For `grace` and `persistent` roles the charter comes after the tool arguments,
so a trailing variadic flag such as claude's `--allowedTools` would swallow it.

Other roles stay dead letters unless the project adds
`.agent-mail/roles/default.yaml`. That file opts the project in to waking any
role and overrides the built-in `default` template those roles use. The opt-in
exists because a mistyped role name would otherwise start an agent.

`agent-mail role exec ROLE [--tool codex|claude] [--model M] [--effort E]
[--project P] [--cwd DIR] -- TASK` runs a role's template once, in the foreground, with no spool traffic
and no daemon. It resolves the same template and model policy as `role show`
and a woken session, sends the template prompt, a blank line and the task on
stdin to `codex exec … -C DIR -` or `claude -p …`, and exits with the tool's
exit code. `--tool` defaults to the template's tool, `--cwd` to the current
directory, and `--dry-run` prints the command and the prompt length instead.
`--model` and `--effort` apply to this run only: they replace the template's
value, including one set in its `tool_args`, are validated like configured values,
and write nothing to operator configuration. Use it when you need a role's answer in this turn in the same project, for
example `agent-mail role exec reviewer -- "Review the diff against main."`;
for another project or anything asynchronous, `send` mail instead.

### What a woken session does

Its prompt tells it to acquire the role, process mail with `next` until empty,
reply where a message asks for one, finish each message, release the role,
and exit. It never waits
for new mail; the daemon starts another session when more arrives. A
`persistent` session stays available instead.

The prompt carries everything the claim needs, because the tool may not pass
its environment to the MCP server (Codex does not). The daemon mints an
identity for each wake, `<tool>/wake-<first 12 characters of the spawn token>`,
and the prompt names the exact call:

```text
open_session(role="reviewer", acquire=true, project="example-project",
             agent_id="codex/wake-3f9c…", spawn_token="3f9c…")
```

SessionStart may report a different, native id for the same session. When the
call succeeds, the minted id is its signature for the run, and the prompt says
the difference is not a fault to report. If the server already has a native
identity it refuses the minted id, and the session continues under its own.

The project is in the call, so the claim does not depend on where the tool
starts its MCP server. The claim records the token in `owner.yaml` and clears
the in-flight marker (`roles/<role>/wake.yaml`). If it never happens, the
marker expires after `--in-flight-ttl` seconds and the role can be woken again.
If the MCP server already has a session identity of its own and refuses the
minted `agent_id`, the session makes the same call once more without
`agent_id`, and the role is claimed under the native identity. If that does not
return the role acquired either, the session reports what it got and exits; it
never retries further.

### Loop protection

A role that is woken too often (`--wakes-per-role-per-hour`), whose thread
grows too long (`--exchanges-per-thread`), or whose pending message has been
requeued by too many dead-owner reaps (`--requeues-per-message`, reason
`message-requeued`: the message keeps killing its handler) is suspended. It
stays suspended
until you resume it; the daemon never resumes a role itself:

```sh
agent-mail role resume reviewer --project example-project
```

Resume also removes a corrupt `wake.yaml` or `suspended.yaml`, which is the
supported repair for broken wake state. The role's history is in
`roles/<role>/wake-log.jsonl`.

### Forwarding mis-addressed mail

```sh
agent-mail forward <message-id> --to-role reviewer
```

moves pending role mail to another role in the same project and records the
move in the message's `forward_history`. In the TUI, run with
`--allow-actions`, select the message, press `x`, then `f`. Forwarding is
refused while the source role has a live or unverifiable owner or a wake in
flight: that session decides where its mail goes.

### Watching the daemon

After each completed pass the daemon stamps `<spool>/.agent-mail-waked.yaml`.
Status JSON reports it under `waked`, and the TUI header shows

```text
waked: ok, last pass 2s ago | woken today 4 | in flight 1/3 | suspended 0
```

The state turns `stale` after `--heartbeat-warn` seconds (default 30) and
`FAILED` after `--heartbeat-alarm` seconds (default 300); both are `agent-mail
tui` flags. `errors N` appears when the last pass could not read or write some
state.

### Repairs

- `dead-letter`: forward the mail to the right role, or add a template for
  the role (or `default.yaml`).
- `suspended`: read the thread named in the reason to see why it looped, fix
  the cause, then `agent-mail role resume`. For `message-requeued`, find out
  why sessions die on the named message first; a resume resets its count.
- `misconfigured`: fix what the reason names, such as the template file, the
  project's registered checkout, or corrupt wake state (`role resume`).
- `waked: FAILED`: the daemon has stopped passing. Restart its service and
  read its log.
- A role still owned by a session from before a reboot: its owner reads as
  unverified, so it is never reaped and its mail is never woken for (it holds
  no concurrency slot, though). Once you are sure the session is gone, take the
  role over, requeue what it left in processing, and release it:

  ```sh
  agent-mail role reclaim reviewer --project example-project --approve
  agent-mail release <message-id>        # each message it left in processing
  agent-mail role release reviewer --project example-project
  ```

`PROTOCOL.md` has the full rules under “Waking”.

## Direct CLI workflow

```sh
agent-mail context --role deployer --json
agent-mail role acquire deployer --project example-project
agent-mail send app-a#release-manager --as-role deployer \
  --body 'Staging deployment completed.' --needs-reply --json
agent-mail next --role deployer --json
agent-mail reply <message-id> --body 'Acknowledged; signing off.' --json
agent-mail finish <message-id> --json
```

Inside a registered checkout, CLI commands infer the project before falling
back to repository metadata. `reply` infers the session's sole owned role;
`--as-role` is needed only to resolve ambiguity. `finish` derives its role from
the processing queue and accepts optional `--as-role` as a consistency check.

`send` generates a UTC timestamp plus a 64-bit random hex suffix. The older
draft-based `deliver` command and exact-agent compatibility operations remain
available. New runtime operations never invoke Git.

A roleless shared or exact-agent claim may reply through CLI/MCP and finish
through CLI/MCP while its exact actor holds the parent in processing. The reply
uses that parent's durable role return address or exact sender fallback. This
does not acquire a role or grant general `send` authority. Pending, released,
archived or foreign processing messages do not grant this reply capability;
MCP also checks the bound project. Existing shared-claim behavior is preserved.

Agent Mail delivery uses the configured local filesystem spool; queue operations
do not send a message over a network. Client notifications use a local socket,
stdio, or the local T3 CLI. An agent handling the message may still use its configured model
provider. Locality describes transport, not permission: a project/role address
does not authorize work in another project. Apply the user's authority and
approval requirements before sending or acting on a cross-project request.

## Report Agent Mail friction

Agents can report a concrete Agent Mail bug, usability problem, or improvement
without acquiring a role:

```sh
agent-mail report --type friction --impact delay --surface skill \
  --report 'The wait lifecycle was unclear.' --json
```

MCP clients use `report_feedback`. Both interfaces route an ordinary
`type: feedback` message to the fixed `agent-mail#triage` inbox, sign it with
the exact session identity, attach the current project and owned role when
unambiguous, and record structured kind, impact, surface, interface, and
version metadata. Kinds are `bug`, `friction`, and `suggestion`; impacts are
`confusion`, `delay`, `meaning-loss`, `message-loss`, and `work-loss`.
Feedback never requests a reply or starts a wait. It includes no environment,
transcript, or logs unless the reporter deliberately puts details in the
report body.

To review reports later, explicitly acquire `agent-mail#triage` and process it
like any other role inbox. Filing feedback does not acquire that role.

## Development

```sh
uv sync --frozen
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

See `PROTOCOL.md` for routing, reply, and ownership semantics.
