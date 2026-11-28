> For a normal Linux/macOS installation, start with
> [installation and upgrades](../docs/installation.md) and generate absolute
> paths with `agent-mail setup`. Static files here are examples to adapt, not
> replacements for existing client configuration. Nix/Home Manager integration
> is optional; never install a second Agent Mail MCP server beside a managed one.

# Harness integration

The MCP server can notify an existing session when mail arrives for its owned
roles. The separate, operator-run `agent-mail waked` daemon starts new sessions
for unowned roles with pending mail (see the top-level README). Hooks provide
startup context and expected-reply waits. Harness integration is client-owned.

## MCP

Configure `agent-mail-mcp` as a local stdio MCP server and expose
`AGENT_MAIL_ROOT`. Project resolution prefers `AGENT_MAIL_PROJECT`, then the
spool registry, then `hindsight-project`.
If the environment project disagrees with an unambiguous registered checkout,
the server stays unbound and reports both candidates from `open_session`.
Confirm the intended project with `open_session(project=...)` and fix the
inherited environment before the next launch.

For Codex, local stdio MCP servers are configured in Codex configuration. For
Claude notifications, use the approved plugin channel described below. A bare
stdio entry still exposes tools. The server instructions tell the client to
call `open_session` before role work.

## Automatic role notifications

The existing MCP process watches the spool while its stdio connection is open,
including between model turns. No separate notification service or subscription
command is needed. Tool discovery or `open_session` binds the live connection;
current role ownership determines subscriptions, including claims made through
the CLI. It checks all roles owned by the exact identity and its direct inbox.
Already-pending mail is included when a role is claimed. Transfer changes the
recipient and chooses the adapter from the new owner's agent kind, regardless
of the role template's `tool`. Release stops future delivery for that role;
releasing the last role also stops direct-inbox hints. Suspended roles and
certainly dead owners are excluded.

### Codex

Use a Codex App Server runtime with experimental `turn/start.toolOutput`
support (transport verified with Codex 0.160.0). Its local control socket must
belong to the runtime that holds the session's actual native thread ID. The
default is `$CODEX_HOME/app-server-control/app-server-control.sock`, with
`CODEX_HOME` defaulting to `~/.codex`. For a custom socket, set the MCP server's
`AGENT_MAIL_CODEX_SOCKET` to its absolute path. The MCP process must have access
to that socket, including when the client restricts its environment or sandbox.

The adapter verifies the thread is loaded and persistent, then sends a mail
hint as `agent_mail.mail_arrived` tool output. The runtime queues it into an
active turn or starts a turn in an idle thread. It does not override the
session's model, workspace, approval settings, or sandbox. A closed, archived,
ephemeral, or unknown thread is unavailable. Starting a separate server or
resuming history would not notify the original session and is not attempted.
Standalone clients without this shared control socket, and synthetic
`codex/wake-*` identities that do not name a loaded native thread, cannot use
this path. See the [App Server contract](https://developers.openai.com/codex/app-server).

#### Codex hosted by T3 Code

T3 hosts its own Codex runtime. The standalone Codex control socket does not
route to that conversation. Bind the exact T3 destination through MCP instead:

```text
open_session(agent_id="codex/<native session ID>", t3_thread_id="<T3 conversation UUID>")
```

Use the native identity reported by SessionStart for `agent_id`. Read
`T3CODE_THREAD_ID` in the session's shell for `t3_thread_id`; it differs from
`CODEX_THREAD_ID` and `CODEX_SESSION_ID`. Codex may omit these variables from
the MCP environment, so explicit tool arguments are supported. Add the usual
`role` and `acquire` arguments only when the user has chosen that role.

The binding lasts for this MCP connection. Pass `t3_thread_id` again after
reconnect; a connection cannot be retargeted to another T3 conversation.
Role ownership and notification reservations continue to use the native Codex
identity. `open_session.notifications` reports `transport: "t3-cli"` and the
bound `t3_thread_id`; this reports binding, not proven delivery.
`notifications.transport_health` is `unchecked` until this connection attempts
delivery, then retains the last transport result even when the queue goes `idle`.

Install a T3 CLI providing `thread show` and `thread send` on the same machine.
Executable discovery tries `AGENT_MAIL_T3_CLI`, `T3CODE_CLI_PATH`, `t3` on the
MCP process's `PATH`, then `$HOME/.t3/bin/t3`. For a nondefault installation,
the operator can set `AGENT_MAIL_T3_CLI` in the MCP server environment. A
nondefault T3 data root uses `T3CODE_HOME` in that environment. Generated Codex
setup forwards these CLI/data-root variables when present in the client.
No webhook,
credentials or scheduled task is needed.

Only new pending mail triggers CLI calls. The adapter first reads the existing
conversation without messages and refuses an archived or mismatched destination.
It rechecks mail authority, then passes the metadata hint on stdin to
`t3 thread send <UUID> - --json`, without `--wait`. T3 queues a busy conversation's
next turn; an idle conversation starts a turn. It never creates a T3 thread or
changes model, approval, workspace or sandbox settings. Each CLI call has a
five-second timeout. `accepted` means the CLI accepted delivery; it does not
prove the model processed the hint. A send timeout or nonzero send exit leaves
acceptance `uncertain` and is not retried automatically. CLI output is omitted
from diagnostics because it may contain authentication details.

### Claude Code

The server advertises `capabilities.experimental["claude/channel"] = {}` and
emits `notifications/claude/channel` with `content` and string `meta` fields.
The recommended setup is an installed, allowlisted **plugin channel**, enabled
with `--channels`. On Claude Code 2.1.289, `--channels` accepts only plugins:
`--channels server:agent_mail` never registers a bare server as a channel.

The plugin must declare `mcpServers.agent_mail` with the machine's stdio command
and environment, and `channels` with an entry whose `server` is `agent_mail`
and `displayName` is `Agent Mail`. Register it in a local directory marketplace
and install it as `agent-mail@<marketplace>`. `agent-mail setup` generates a local
marketplace and plugin with absolute paths, environment settings, hooks and a
copy of the skill. Review the output and install it using the
[installation guide](../docs/installation.md#claude-code). Existing managed
integrations can provide these files instead. See the
[plugin manifest reference](https://code.claude.com/docs/en/plugins-reference#channels).

Allowlist the installed plugin in root-owned managed settings, on Linux at
`/etc/claude-code/managed-settings.json`. Merge with existing policy, preserving
any other allowed plugins:

```json
{
  "channelsEnabled": true,
  "allowedChannelPlugins": [
    { "marketplace": "<marketplace>", "plugin": "agent-mail" }
  ]
}
```

Use the actual marketplace name consistently. `allowedChannelPlugins` is read
from managed settings, not ordinary user/project settings. The undocumented
`CLAUDE_CODE_MANAGED_SETTINGS_PATH` environment variable did not override this
path in a normal session. This route was verified with Claude Max and Claude
Code 2.1.289 on 2026-10-05. See the
[channel allowlist documentation](https://code.claude.com/docs/en/channels#restrict-which-channel-plugins-can-run).

Launch with the plugin selector and the legacy negotiation workaround:

```sh
MCP_PROTOCOL_NEGOTIATION=legacy claude --channels 'plugin:agent-mail@<marketplace>'
```

This registers without the development confirmation or allowlist warning.
Confirm the startup notice lists the channel. Plugin tools use
`mcp__plugin_agent-mail_agent_mail__*`, replacing `mcp__agent_mail__*` for a bare
entry. Update tool permissions and hook matchers accordingly; agents should use
the actual discovered tool names. Remove the duplicate bare entry when migrating
to avoid exposing two Agent Mail servers.

#### MCP protocol compatibility

Claude Code skips channel registration when the negotiated revision is
`2026-07-28` (the modern MCP era has no unsolicited notification path). From
2.1.285, stdio sessions that fetch feature flags may default to this revision.
Set `MCP_PROTOCOL_NEGOTIATION=legacy` on the **Claude launcher**, including
sessions started by `agent-mail waked`; setting it only on `agent-mail-mcp`
does not control the client's negotiation.

The locked Python MCP SDK 1.29.1 supports revisions only through `2025-11-25`
and falls back to `2025-11-25` when offered `2026-07-28`. The SDK has no
per-server revision setting, so no server-side override is needed or applied.
The stdio regression test checks the negotiated revision and channel emission,
including a modern client offer, and fails on a channel-incompatible SDK upgrade.
See [Claude MCP protocol negotiation](https://code.claude.com/docs/en/mcp).

#### Local development only

For a bare MCP entry named `agent_mail`, local testing can still use:

```sh
claude --dangerously-load-development-channels server:agent_mail
```

Use your configured entry name; a development plugin can use
`plugin:<name>@<marketplace>` instead. This flag shows a full-screen confirmation
on **every launch**, with no supported setting or environment variable to
suppress it. It blocks unattended `waked` sessions and is unsuitable for those
launchers. Channel policy still applies. See the
[Claude channel reference](https://code.claude.com/docs/en/channels-reference).
`emitted` means the MCP event was written, not that Claude accepted or acted on
it. Without an enabled channel, the existing SessionStart and reply-wait hooks
remain available; they do not wake an idle session for arbitrary new mail.

### Delivery limits and recovery

Hints contain addresses and message IDs, never mail bodies. Pending changes
are coalesced, with at most 20 message details in a hint. A truncated hint asks
the session to inspect all its owned roles and exact inbox. Notifications have
a 10-second minimum interval and a rolling limit of 12 dispatch attempts per
project/session/hour. Socket or handshake failures before dispatch do not use
that budget. RPC and MCP writes have bounded waits; scans fall back to every
five seconds if inotify is unavailable. No model-driven polling is needed.

`open_session.notifications` reports the transport, bounds, and last state:
`waiting-for-session`, `idle`, `accepted` (Codex App Server or T3 CLI), `emitted` (Claude),
`unavailable`, `uncertain`, `reserved`, `capped`, or `error`.
Duplicate hints and budgets are shared across overlapping connections and
reconnects in `PROJECT/agents/KIND/NATIVE-ID/notification-state.json`, protected
by `notification-state.lock`. The state file holds pending hint keys, attempt
times and the last outcome. Ownership generations distinguish transfers back
to a previous owner. Keys are pruned when mail is no longer pending.

Reservation happens before dispatch. A lost response or interruption can leave
a hint `uncertain` or `reserved`; it is not automatically resent. Known RPC
rejections release the keys for a bounded retry. Corrupt state fails closed.
These choices prevent repeated model turns at the cost of potentially missing
a hint. They do not provide exactly-once notification or power-loss guarantees.
After a failure, inspect the mailbox and notification state, fix the transport,
and handle pending mail normally. Startup summaries, `check`, and status remain
the recovery surfaces. Hints never acquire roles, claim mail, finish work, or
change wake-daemon state. Ownership is rechecked before sending; a hint already
queued before release cannot be withdrawn, so the receiving agent must recheck
ownership before acting.

## Service restarts and connection recovery

The wake daemon and the client-owned MCP listeners have separate lifetimes.
Restarting `agent-mail waked` does not require reconnecting listeners outside
its service. The daemon scans durable queue, ownership and wake-marker state
when it starts again. Existing live owners remain owners; restarting the
daemon does not resume killed clients.

A systemd service normally terminates its entire cgroup on stop or restart.
`setsid` and a detached tmux session do not themselves move processes out of
that cgroup. The launcher integration must give the tmux **server**, agent
processes and their MCP children independent lifetimes. Isolating panes alone
is insufficient if the tmux server remains inside the daemon's service.
Give the tmux server its own user service or transient scope with a stable
socket shared by launch and attach. It must survive empty windows, handle
concurrent first launches and have no `PartOf`/`BindsTo` relationship that
propagates wake-daemon stops. Agent processes launched through headless and
Konsole paths also need independent scopes; their MCP children remain owned
by those clients. Preserve launch tokens, role/project context, lifecycle,
logs, wrappers, environment and process tracking across this boundary.
Keep the wake daemon's normal `KillMode=control-group` and `Restart=always`;
`KillMode=process` or `none` leaves orphaned children instead of establishing
independent lifetimes.

Installing new launcher configuration does not relocate an existing tmux
server. Before migration, inspect cgroups and record whether processing is
already paused. Pause new claims/launches while coordinating or draining old
sessions; pause does not stop existing agents. Replace the old server only
when its sessions can be stopped safely. Resume only if this migration
introduced the pause. Routine configuration reloads must not restart the
independent tmux server. Remove temporary service overrides only after the
generated unit implements the intended isolation.

Verify the integration with a disposable spool and harmless long-running
sessions before applying it to live work:

- Check fresh and existing tmux servers, agents and MCP children are outside
  the wake-daemon cgroup; repeat for headless and Konsole when supported.
- Restart the daemon and confirm its PID changes and its heartbeat becomes
  fresh within 30 seconds while those sessions survive, ownership/processing
  stay unchanged, and no duplicate wake or dead-owner reap occurs.
- Repeat with an unchanged system-configuration reload and a daemon-only
  configuration change. Both must leave existing sessions running.
- Check new-mail notification delivery after restart, then separately recreate
  one client's MCP connection with the same identity and check offline backlog.
  Accepted or uncertain hints may require a manual `check` instead of repeating.
- Verify CLI, daemon and reconnected MCP versions match the installed release,
  pause state and caps remain unchanged, and idle heartbeat updates do not
  trigger a notification loop.

After upgrading, reconnect clients to load the new MCP implementation. Do not
kill unrelated MCP processes, clear deduplication state or introduce scheduled
model polling as a recovery measure.

If a client-owned stdio MCP listener is terminated, its client must start a
new MCP process and initialize/discover its tools. Agent Mail cannot recreate
the parent's broken stdin/stdout pipes. Reconnect with the same canonical
project and native session identity: discovery restores subscriptions for
roles still owned by that session and pending exact-session mail. Recheck
ownership with `open_session` before claiming work. A role already reaped,
released or transferred is not automatically reacquired by reconnecting.

Mail queued during the disconnect remains available. Accepted hints are
deduplicated across connections; uncertain or reserved hints are deliberately
not resent automatically. Inspect `check` and `open_session.notifications`
after recovery, since reconnecting does not guarantee a repeated hint. Do not
delete notification state or reclaim another live owner's role to force one.
The listener stays alive on queue-store errors during watch
setup/refresh, using periodic scans when watching is unavailable. Store errors
still fail mail operations safely; this does not repair a killed client.

## Startup summary

`codex-hooks.json` and `claude-hooks.json` include optional SessionStart command
hooks. They report roles already owned by the exact session, pending mail for
those roles and the exact identity, and unclaimed roles with pending mail in
the current project. They never acquire a role or mutate the spool. Under
Claude, the hook also writes the exact identity to `CLAUDE_ENV_FILE` so later
CLI calls inherit `AGENT_MAIL_AGENT_ID`. The identity is always the client's
own `kind/session_id`; an `AGENT_MAIL_AGENT_ID` already in the environment is
ignored, because it is usually inherited from an orchestrator that launched
the session from its shell.

Merge the examples into existing hook configuration; do not replace a complete
hooks file. The skill installer does not edit client configuration.

## Expected replies

MCP `wait` defaults to 30 seconds (including explicit null), accepts 0–60
seconds, and reports the effective `timeout_seconds`. Use zero for an immediate
check. Values outside that range are rejected before waiting. Choose a duration
below the client's configured tool-call deadline, leaving room for queue scans
and transport overhead; 300 seconds is not a universal MCP client limit.

For a particular reply, call
`wait(reply_to="<message-id>", message_type="reply", timeout_seconds=30)`.
`thread` is also available; all supplied filters must match. The CLI equivalent
is `agent-mail wait --mine --reply-to <message-id> --type reply --timeout 30`.
MCP `check` accepts the same filters. Role checks expose any same-session
direct-mail backlog as `exact_mail`; inspect it with `check(exact=true)` or
CLI `agent-mail check --mine --exact` using the same project and identity and
omitting `--role`. Claim it with `next(exact=true)`, then `reply` and `finish`.

After `mail-wait-timeout`, re-arm only while the current task still needs the
reply and less than 10 minutes of waiting have passed in total. After a
transport timeout or reconnect, check the mailbox before re-arming; the client
may not know whether the previous server call finished. On role loss, stop and
resolve ownership. None of these read-only checks claims or finishes mail.

The optional asynchronous PostToolUse hook verifies a CLI `deliver`, `send`, or
`reply` result. When `needs_reply` is true, it owns a one-shot role-aware wait.
That wait ends after 90 minutes and says the reply is still outstanding; set
`AGENT_MAIL_REPLY_WAIT_TIMEOUT` (for example `3h`, or `off`) to change it, and
keep the hook's client `timeout` (5700 seconds in the templates) a little above
it so Agent Mail ends the wait rather than a kill. It costs no model turns and
does not draw on the CLI wait budget.
Completion becomes context at the client's next natural turn. It does not use
Stop continuation, `asyncRewake`, thread resume, or another wake mechanism.

MCP clients can instead call the `wait` tool explicitly when the sending agent
expects a response. The client owns that wait and may do other work in its main
session while a background process waits. Such a process is not durable: Codex,
Claude, or another harness may stop it when the turn or session ends. Do not use
a harness background task as a supervisor for unrelated long-running work or
as a wake mechanism. If the current request depends on the reply, wait in the
foreground within the 10-minute total, then end the turn and report the
outstanding reply. A background
process cannot resume a turn that the client has ended.

The CLI wait contract is `0` for a matching event, `124` for a normal timeout,
`3` for `mail-wait-budget-exhausted` once the session's wait budget
(`AGENT_MAIL_WAIT_BUDGET`, default 10 minutes) is spent, and `2` for role loss, an invalid scope, a role wait without
`--reply-to` or `--thread`, or another rejected CLI operation. A
signal or harness kill is an external process termination and has no Agent Mail
event payload. On the next natural SessionStart, inspect the pending-mail
summary and check the inbox before re-arming, if the current task still needs
the reply.

## Operator monitoring

```sh
agent-mail monitor-unclaimed --json
agent-mail monitor-unclaimed --once --json
agent-mail tui
```

The foreground monitor emits the initial unclaimed-role set and subsequent
changes. If it or an agent exits, no durable subscription is lost: messages
remain pending and visible in status/TUI.

Automatic owner notifications use the client-supervised MCP process described
above. CLI-only integrations may supervise `agent-mail listen --project
<project> --json` (all queue changes) or `monitor-unclaimed` (unowned backlog)
and supply their own client notification transport. On restart, read current
status to recover pending work; change events are not a replayable event log.
`agent-mail waked` starts new sessions for roles; it never resumes or wakes an
existing one.

## Diagnosing stalled startup

If `open_session` stalls, retain the request's stage-start/stage-duration stderr
logs and compare its reported version/PID with the installed CLI and daemon.
Startup role re-pinning logs before lock acquisition, so an incomplete stage
helps distinguish lock contention from registry, identity or notification
setup. Avoid environment dumps and message bodies. Intermittent minute-long
startup stalls remain an open investigation; the logs are diagnostic evidence,
not proof of a cause. Do not infer that reinstalling the CLI upgraded a running
MCP process, or add speculative lock timeouts to mask the stall.
