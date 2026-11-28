# Version 0.9.4: first open-source release

Released 2026-11-28. This is the first open-source release of Agent Mail,
under the MIT license, at https://github.com/jprofessionals/agent-mail. The
repository was published fresh, without its earlier history. Documentation
now describes installation from the public repository and its GitHub releases.

There are no functional changes. Queue, protocol and configuration formats
are unchanged from 0.9.3; upgrade with the usual
[upgrade sequence](installation.md#upgrade-an-existing-installation).

# Version 0.9.3: Codex sessions hosted by T3 Code

`open_session` accepts `t3_thread_id`, the exact T3 conversation UUID, separately
from the native Codex `agent_id`. This selects local T3 CLI notifications instead
of the standalone Codex App Server socket. Bind again after MCP reconnect.
T3 must provide `thread show` and `thread send`; the default installation at
`~/.t3/bin/t3` is found even when the MCP process has a restricted `PATH`.

The adapter checks the existing conversation, rechecks mail authority, and queues
metadata on stdin without interrupting an active turn. It preserves role gating,
coalescing, reconnect deduplication and delivery limits. Uncertain sends are not
repeated. No webhook, scheduled task or wake-daemon configuration is needed.

Notification results now separate queue state from `transport_health`.
Health starts `unchecked` on each MCP connection; `idle` does not imply that
the transport has been tested. The last delivery result remains visible.

# Version 0.9.2: direct mail for MCP sessions, faster open_session, TUI leak fix

MCP sessions can now complete their own direct mail. `next(exact=true)` claims
the oldest message addressed to the exact session, and `reply` and `finish` work
on it as before. It and `check(exact=true)` no longer need a selected role. Role
`next` still never returns direct mail, and another session's direct mail still
requires an approved takeover. A session with no role still gets no mail-arrived
hints and cannot use MCP `release`; it checks for itself and declines with
`finish(status="rejected")`.

`agent-mail tui` no longer grows without bound while left running. Every refresh
built new rows, and urwid's canvas cache kept the old ones alive.

The first `open_session` is faster and answers within about 25 seconds. Message
headers parse through libyaml when it is available, about nine times faster on a
large spool, falling back to the pure-Python safe loader for anything libyaml
refuses. Role work and scans no longer block the MCP server's event loop. A slow
scan returns `unclaimed_error`; blocked role work fails with an error naming the
stage, and a later `open_session` shows whether it completed.

Woken sessions are now told that their wake id differing from the id SessionStart
reported is expected, so they stop reporting it as an identity fault. Identity
binding is unchanged.

`agent-mail role exec` takes `--model` and `--effort` for one run. They replace
the template's values and write nothing to operator configuration.

Wake launches change too: a flag mentioned inside another `tool_args` value, such
as prompt text containing `--effort`, no longer counts as setting it, so that
template now gets its configured effort.

# Version 0.9.1: recoverable thread loop protection

The 20-message guard now counts a rolling 30-minute window and defers only the
busy thread. Other work continues, queued mail is retained, and recovery is
automatic. Three separate bursts in 24 hours require operator thread review.
Claims, wake launches and owner notifications share the central policy;
already claimed work may finish. Delivery/status JSON exposes count and retry
time. Hourly wake limits now recover automatically too; repeated handler crashes
and manual role holds still require operator intervention.

After backing up and stopping the old daemon, run
`agent-mail thread migrate-legacy` to clear only obsolete rate-cap suspensions.
Restart waked and reconnect MCP clients. See [loop protection](../PROTOCOL.md#loop-protection-and-recovery)
for configuration and operator controls.

# Version 0.9.0: first pre-release

The version sequence starts at **0.9.0** and the project uses the MIT
license. Version 1.0.0 is planned after installation and runtime acceptance
testing. Nothing has been published to PyPI.

On-disk message protocol 3 and other schema versions are independent of the
package version. Legacy empty spool markers remain supported alongside v1/v2
markers; no spool migration is required.

See [pre-release testing](installation.md#testing-the-pre-release) for
a clean installation check and an upgrade over an existing installation.

## Compatibility notes

- Spools must belong to their operator and cannot be group/world writable.
  Older installations created under `umask 002` may be 0775. Verify ownership,
  back up, and run `chmod 700 /absolute/spool` before starting the new binaries.
- Woken processes receive an environment allowlist, including when using
  `agent-sessions`. Previously inherited `GH_TOKEN`, `GITLAB_TOKEN`,
  `LOCALE_ARCHIVE`, versioned `LOCALE_ARCHIVE_*` names used by Nix glibc, and
  other extra variables now need explicit `environment`
  names in operator configuration. Values remain in the daemon environment;
  they are never put in configuration or diagnostic output.
- Checkout launch permissions require explicit operator approval using
  `config import-roles` followed by a reviewed `--apply`. Status and doctor
  identify unapproved roles. Interactive ownership remains available.
- Newly generated services use executables from the running Python environment
  and omit Nix profile entries from PATH. Review their printed paths and PATH
  for your installed, authenticated harnesses before installing services.

Follow the complete [upgrade sequence](installation.md#upgrade-an-existing-installation), including
refreshing skills/plugins and restarting MCP clients and waked.
