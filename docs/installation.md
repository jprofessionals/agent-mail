# Install, configure and upgrade

## Requirements

- Linux or macOS; Python **3.12+** (uv can provision it). The
  GitHub Actions workflow runs Python
  3.12/3.13 checks on Ubuntu and macOS, plus Python 3.13 in Alpine.
  Linux supports glibc distributions; Alpine/musl needs compiler and
  Python headers when a dependency has no wheel. Install `build-base`,
  `linux-headers` and `python3-dev` in that case. macOS requires Command Line Tools if a source
  dependency must compile. Dependencies are locked in `uv.lock` and exported
  with hashes to `requirements-runtime.txt`.
- A **local POSIX filesystem** with working locks and atomic no-replace rename.
  Linux uses renameat2 (including a kernel syscall fallback on x86_64/aarch64
  musl); macOS uses renamex_np. NFS/SMB/cloud-sync spools are not
  supported. Config and spool belong to your OS user, outside source checkouts.
- An installed, authenticated **Codex or Claude Code CLI**, or a custom harness
  with an explicitly configured adapter/MCP/native identity integration.
  Agent Mail does not install a harness or supply model credentials.
- **tmux 3.2+** for interactive automatic launches; no tmux requirement for
  headless use. No external `agent-sessions` tool is needed. Git **2.31+** is
  optional except for linked-worktree project discovery.
- A terminal for the optional TUI. No Nix/Home Manager or Hindsight dependency.

The existing client integration was exercised with Codex **0.160.0+** and
Claude Code **2.1.281+**. These are integration baselines, not a promise that
all older/future clients implement hooks, channels or App Server notifications.
Inspect `open_session.notifications` for the actual transport status. Polling
queue operations remain usable when a notification integration is unavailable.

## Install from source or wheel

Install uv using its [official instructions](https://docs.astral.sh/uv/getting-started/installation/).
On Debian/Ubuntu use `sudo apt install tmux git`; Fedora `sudo dnf install tmux
git`; Arch `sudo pacman -S tmux git`; macOS with Homebrew `brew install tmux git`.
Choose the command for your machine; none is run by Agent Mail.

From a release checkout of the public repository:

```sh
git clone --branch v0.9.4 https://github.com/jprofessionals/agent-mail.git
cd agent-mail
uv tool install --python 3.12 --constraint requirements-runtime.txt .
uv tool update-shell
# Open a new shell if the tool directory was not already on PATH.
agent-mail config init
agent-mail skill install
agent-mail --version
agent-mail doctor
```

For a wheel downloaded from a
[GitHub release](https://github.com/jprofessionals/agent-mail/releases), extract
the bundled constraints, then install the wheel:

```sh
python3 -m zipfile -e /absolute/path/agent_mail-VERSION-py3-none-any.whl /tmp/agent-mail-wheel
uv tool install --python 3.12 \
  --constraint /tmp/agent-mail-wheel/agent_mail/assets/requirements-runtime.txt \
  /absolute/path/agent_mail-VERSION-py3-none-any.whl
agent-mail config init
agent-mail skill install
```

Replace VERSION and paths with the actual release. Agent Mail is not published
on PyPI. A pipx alternative is `pipx install --python python3.12
/absolute/path/to/agent_mail-VERSION-py3-none-any.whl`. This resolves compatible
dependency ranges; use the uv command above for the pinned dependency set. Do not install into the system Python with sudo.

`config init --spool /absolute/private/spool` selects another spool. Existing
nonempty unmarked directories are refused. New spools are 0700 with an
`agent-mail-v2` marker; old v1/v2 spools remain readable. Unknown future formats
are refused. Never put `.agent-mail-root` in the implementation checkout.

Install additional skill copies with `agent-mail skill install --target
"$HOME/.codex/skills"` or `--target "$HOME/.claude/skills"`. The version-matched
copy includes its protocol and adapters, so a wheel installation needs no
persistent clone. Updates replace only files the install manifest owns; local
modifications and unmanaged directories are refused. Preserve your edits
explicitly before updating. The source `skills/agent-mail/install.sh` remains
available for development symlinks, with `--list` and `--uninstall`. That
development script requires Bash (on Alpine, `apk add bash`); the packaged
`agent-mail skill install` command does not.

Register each project checkout once; its canonical name is printed:

```sh
agent-mail project register --project example /absolute/path/to/example
agent-mail project list
agent-mail config show --explain --project example --role reviewer
```

## Client setup

Generate reviewable files in a stable **new or empty** directory. Generation
writes no client config, service, managed settings or startup files:

```sh
agent-mail setup --output "$HOME/.config/agent-mail/setup"
```

The generated files contain absolute executable, config and spool paths. Keep
this directory available: the local Claude marketplace and optional tmux
service configuration refer to it. Regenerate into another directory after
moving installation/config/spool paths and review the changes before copying.
Never install a portable integration alongside an existing Nix/Home Manager
Agent Mail integration; choose one source of configuration. The skill installer
refuses symlinks/unmanaged directories. Setup fragments are merged manually,
so existing managed files and allowlists are never overwritten.

### Codex

Merge `codex.toml` into `~/.codex/config.toml` (or `$CODEX_HOME/config.toml`),
keeping exactly one `[mcp_servers.agent_mail]` entry. It points to the absolute
`agent-mail-mcp` executable and passes config/spool plus native identity/socket
variables. Grant the client sandbox write access to the separate spool where
required, for example in its `sandbox_workspace_write.writable_roots` list.
Keep your other roots and sandbox settings; do not turn off approvals to make
mail work.

Merge `codex-hooks.json` into the client's hooks file using the format supported
by your installed Codex. Hooks are executable commands: inspect their absolute
paths and explicitly approve/trust them through Codex's hook trust mechanism.
Do not fabricate trust hashes. SessionStart supplies native identity/context;
PostToolUse waits for specifically requested replies. Restart Codex after
configuration changes. Existing App Server notifications use the client's own
control socket; no new socket daemon is installed. If the client does not
expose it, `open_session.notifications` says unavailable and why.

### Codex hosted by T3 Code

Agent Mail can deliver notifications through T3's local CLI instead of the
standalone Codex socket. T3 must provide `t3 thread show` and `t3 thread send`.
After installing the release, reconnect the Agent Mail MCP server in each
existing Codex client, or restart that client so it starts a new MCP process.
Restarting only `waked` does not update an already-running MCP server.

In the T3 session's shell, read `echo $T3CODE_THREAD_ID`. Then call the MCP tool:

```text
open_session(agent_id="codex/<native SessionStart ID>", t3_thread_id="<T3CODE_THREAD_ID>")
```

Keep the two IDs separate. Repeat the binding after MCP reconnect, and select
the role already owned by that native identity. Binding does not acquire a role.
Verify `diagnostics.server_version` is `0.9.4` and
`notifications.transport` is `t3-cli`. `transport_health.state` begins
`unchecked`; a real incoming hint changes it to `accepted` after T3 accepts
delivery. See [the adapter guide](../adapters/README.md#codex-hosted-by-t3-code)
for executable discovery and failure diagnostics.

### Claude Code

Validate and add the generated local plugin marketplace:

```sh
claude plugin validate "$HOME/.config/agent-mail/setup/claude-marketplace/plugins/agent-mail" --strict
claude plugin marketplace add "$HOME/.config/agent-mail/setup/claude-marketplace"
claude plugin install agent-mail@agent-mail-local --scope user
```

The plugin contains the skill, MCP server and SessionStart/PostToolUse hooks.
The MCP entry passes `MCP_PROTOCOL_NEGOTIATION=legacy` for Claude's v2 channel
transport. Use one plugin integration; remove/disable a duplicate standalone
Agent Mail MCP entry or older plugin through the configuration source that
owns it.

Where organizational channel policy applies, have its administrator merge
`claude-managed-settings.fragment.json` into the managed policy, preserving
all existing `allowedChannelPlugins` entries. It enables channels and adds
`agent-mail@agent-mail-local`; generated local files do not grant policy
approval. Review hook trust/permission prompts and permit access to the spool
under the client's normal filesystem policy. Start Claude with:

```sh
claude --channels plugin:agent-mail@agent-mail-local
```

Channel availability depends on Claude version/account and organization policy.
See [Claude's channel documentation](https://code.claude.com/docs/en/channels).
Do not bypass organization policy with a development flag. If unavailable,
MCP/CLI checks still work; automatic hints will report unavailable. A native
session ID is persisted by the SessionStart hook for later CLI use.

In either client, open the intended project, invoke the skill and explicitly
choose a role. `open_session` must report the intended project/role and actual
notification status. For a fresh install, test durable send/check/next/reply/
finish with a disposable role and project before enabling automatic launches.
Never reclaim another live role merely to test installation.

## Services

The daemon is optional. Start with a read-only pass:

```sh
agent-mail waked --once --dry-run
```

It prints the chosen policy and command but writes no wake state or job files.
For a first real test, use a disposable project/role with a harmless task,
`wake.backend: builtin`, and run `agent-mail waked --once --project example`.
Confirm the session claims only that role, handles the task and exits/releases
according to its lifecycle. Tmux output gives the exact attach command.

On Linux with systemd:

```sh
mkdir -p "$HOME/.config/systemd/user"
cp "$HOME/.config/agent-mail/setup/agent-mail-waked.service" "$HOME/.config/systemd/user/"
cp "$HOME/.config/agent-mail/setup/agent-mail-tmux.service" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now agent-mail-tmux.service agent-mail-waked.service
journalctl --user -u agent-mail-waked -f
```

The tmux unit is generated only when tmux is installed. It owns a separate
`tmux -L agent-mail` server, so restarting waked leaves interactive agents
running. Attach with `tmux -L agent-mail ls` and `tmux -L agent-mail attach -t
SESSION`. Never stop that tmux service during an ordinary waked upgrade while
its agents are running. Headless workers survive daemon restarts via the wake
unit's `KillMode=process`; their retained cgroup ends when the workers exit.

On macOS:

```sh
mkdir -p "$HOME/Library/LaunchAgents"
cp "$HOME/.config/agent-mail/setup/com.agent-mail.tmux.plist" "$HOME/Library/LaunchAgents/"
cp "$HOME/.config/agent-mail/setup/com.agent-mail.waked.plist" "$HOME/Library/LaunchAgents/"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.agent-mail.tmux.plist"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.agent-mail.waked.plist"
launchctl print "gui/$(id -u)/com.agent-mail.waked"
```

Bootstrap the optional tmux unit first. launchd output/error paths point to the
stable generated setup directory. The wake plist abandons child process groups
on daemon exit; the separate tmux service owns interactive agents. For headless
use without tmux, only the wake unit/plist is generated and needed. Without
systemd/launchd, run `agent-mail waked` in a terminal with the same PATH/config.

Do not run a second daemon against the same spool: the instance lock refuses
it. Generated service PATH captures the setup shell's PATH. Ensure it includes
your harness and auth/config environment; only approved environment names are
passed to children. Private launch jobs/logs live under spool `.launches`.

## Upgrade an existing installation

Read the [upgrade compatibility notes](release-notes.md) first.

1. Back up the private spool and central configuration, preserving permissions.
   Check that the spool belongs to you and run `chmod 700 /absolute/spool` before
   invoking the new version. Older setup under `umask 002` could create mode
   0775, which is now refused. Do not change ownership of an unfamiliar spool.
   Pause processing (`agent-mail pause`) before replacing a running installation.
   Allow active work to finish; do not kill agents holding processing mail.
2. Stop **only waked** (`systemctl --user stop agent-mail-waked`, or
   `launchctl bootout gui/$(id -u)/com.agent-mail.waked`). Leave tmux running.
3. From the new trusted release checkout, run
   `uv tool install --force --python 3.12 --constraint requirements-runtime.txt .`.
   For wheels use the matching wheel and constraints as above with `--force`.
   `uv tool install` does not apply uv.lock by itself; the constraint file fixes
   runtime versions. For development use `uv sync --locked`.
4. Run `agent-mail skill install` for each installed copy. For a local Claude
   plugin, regenerate into a new setup directory, validate it, update the local
   marketplace source and run `claude plugin update agent-mail@agent-mail-local`.
   Merge changed service/client fragments and preserve existing settings.
5. Review extra environment dependencies. Woken processes now inherit an
   allowlist with both backends; explicitly declare names such as `GH_TOKEN`,
   `GITLAB_TOKEN` or `LOCALE_ARCHIVE` in the appropriate role's `environment`
   policy when needed. See the example in [configuration.md](configuration.md).
   If legacy checkout role files set tool/lifecycle/permission flags, review
   `agent-mail config import-roles --project example` and explicitly approve with
   `--apply` as described in [configuration.md](configuration.md). This preserves
   their effective arguments while moving unattended approval to operator config.
6. Restart MCP clients so they load the new server/skill/hooks; restart waked
   after updating its unit/plist. No destructive spool migration is performed.
   Old v1/v2 marker, registry and role-file schemas remain supported. Avoid
   running mixed versions while changing policy; old processes do not understand
   new central settings. `agent-mail doctor` reports CLI/harness versions and
   warns if the heartbeat identifies another daemon version.
7. Run `doctor`, `project list`, `config validate`, and `waked --once --dry-run`.
   The paused dry run reports pause; after reviewing, `agent-mail resume`, then
   run a disposable real wake and verify role ownership/reply/release. Resume
   global processing separately from any suspended role. Do not clear role
   suspensions merely because you upgraded. When upgrading from before 0.9.1, explicitly
   run `agent-mail thread migrate-legacy` to retire only the old lifetime-thread
   and hourly-wake suspensions. It preserves manual and handler-crash holds,
   including their crash/requeue budgets.

A rollback restores the previous executable/skill/client files and backed-up
configuration after stopping the new daemon. Configuration is not embedded in
registry entries and re-registration preserves unrelated settings. Version
1.0.0 follows acceptance testing. Package release numbering is independent of
the queue/registry and message protocol formats.

## Doctor and troubleshooting

`agent-mail doctor --json` returns individual platform, Python, Git, config,
spool/atomic rename, backend, tmux and harness/version checks. Errors exit
nonzero; an unused absent harness is a warning. It does not read credentials or
message bodies, authenticate models, approve client hooks/channels, or prove a
notification was delivered. Verify those from the actual client's
`open_session.notifications` response and a disposable message.

Typical output begins `ok: platform`, `ok: python`, `ok: configuration`,
`ok: spool`; a missing selected harness reports `error: harness:...`.
If an explicitly set config file is missing, correct AGENT_MAIL_CONFIG or run
config init. If a spool is writable by others, inspect its contents/ownership
and use `chmod 700 /absolute/spool` before starting. If a queued role is
misconfigured, use `role show`, `config show --explain`, and the error in waked
output. Keep socket paths short on macOS (104-byte Unix socket limit).
See [adapter diagnostics](../adapters/README.md) for live-client notification
failure, connection recovery and hook problems.

## Uninstall

Stop/disable waked; stop its tmux service only after all its agents have exited.
Remove only the units/plists you installed, then reload systemd or bootout the
launchd jobs. Use Claude's `plugin uninstall agent-mail@agent-mail-local` and
remove its local marketplace when no plugin still needs it. Manually remove
only the Agent Mail blocks/hooks you merged into Codex. Never overwrite a
managed client file.

```sh
agent-mail skill uninstall
# Repeat --target for any additional copied skills.
uv tool uninstall agent-mail
```

Skill uninstall refuses locally modified owned files and preserves unrelated
notes. For development symlinks run the same checkout's `install.sh --uninstall`;
it removes only links pointing to that checkout. Config, setup files, logs and
spool are preserved. Archive/delete them separately only after deciding whether
their durable mail/history is still needed.

## Verify an installation

From the matching release checkout, run the installed environment's Python
against `tools/verify_install.py`. It uses a temporary HOME, configuration,
checkout and spool, initializes real stdio MCP, observes listen events, checks
that dry runs leave the spool unchanged, and completes a headless wake with a
deterministic harness. It contacts no model provider and touches no live mail.
Run the source regression suite with `uv run --frozen pytest --basetemp
/tmp/agent-mail-tests`; the short directory avoids macOS Unix-socket limits.
The CI jobs perform both checks.

## Testing the pre-release

Use the 0.9.4 release checkout or its wheel; this version is not on PyPI.
Check `agent-mail --version` in each environment so processes from an older
installation are not mistaken for the pre-release.

### Test independently of an existing installation

From the 0.9.4 checkout:

```sh
uv sync --locked
uv run --locked pytest
uv build --wheel
uv venv /tmp/agent-mail-094-installed
uv pip install --python /tmp/agent-mail-094-installed/bin/python \
  --constraint requirements-runtime.txt dist/agent_mail-0.9.4-py3-none-any.whl
/tmp/agent-mail-094-installed/bin/agent-mail --version
/tmp/agent-mail-094-installed/bin/python tools/verify_install.py
```

Choose an unused virtual-environment path. The installed-wheel check creates
its own private HOME, configuration, checkout and spool. It verifies packaged
skills/setup files, MCP initialize/acquire/send, listening, an immutable dry
run, and a real headless wake/finish/release using a deterministic test harness.
It does not contact a model or use your existing configuration/spool. Passing
this check does not establish that real model authentication or client
notifications work on your machine.

For an interactive trial without changing your default installation, create
private directories outside the source checkout and use the same environment
for the CLI, MCP client and wake daemon:

```sh
export AGENT_MAIL_CONFIG="$HOME/.config/agent-mail-094/config.yaml"
export AGENT_MAIL_ROOT="$HOME/.local/share/agent-mail-094/spool"
/tmp/agent-mail-094-installed/bin/agent-mail config init --spool "$AGENT_MAIL_ROOT"
/tmp/agent-mail-094-installed/bin/agent-mail setup \
  --output "$HOME/.config/agent-mail-094/setup"
```

Inspect the generated fragments before adding them to a disposable client
profile. Avoid duplicate MCP entries or wake services in your normal client.

### Replace an existing installation

Follow the complete upgrade sequence above: back up the private spool/config,
pause processing, let active work finish, and stop waked. Then, from this
checkout:

```sh
uv tool install --force --python 3.12 --constraint requirements-runtime.txt .
agent-mail --version  # agent-mail 0.9.4
agent-mail config validate
agent-mail doctor
```

Keep the existing spool and configuration. Do not initialize another spool or
re-import already approved role settings merely because release numbering
changed. Preserve your existing service integration and its explicit options.
If skills are development symlinks to an older checkout, update those links
explicitly to this checkout; the packaged skill installer refuses unmanaged
symlinks. Restart/reconnect existing MCP clients so they load 0.9.4. Stopping
waked alone does not replace the code in clients that are already running.

Start the existing wake service, check its status/logs, and explicitly resume
processing when ready. Global pause and per-role suspensions are independent;
do not clear existing suspensions as part of the upgrade.

### Acceptance checks before 1.0.0

- On Linux and macOS, verify a clean install, `config validate`, `doctor`,
  packaged skills/client setup and restart persistence.
- Register a disposable project and verify global, project and role overrides,
  project SOUL instructions, harness/model/effort and sender-aware routing.
- With an authenticated real harness, send one task to an unowned enabled role;
  verify automatic launch, ownership acquisition, reply, finish and role release.
- Verify fresh context by default and explicitly enabled context reuse; check
  delivery notifications in each supported client using `open_session.notifications`.
- Verify pause/resume, daemon restart, pending-mail preservation and an upgrade
  using a backed-up existing spool. Resolve unrelated stale registry entries
  separately when `doctor` identifies them.

After acceptance, the package and lockfile versions are bumped together to
1.0.0, the checks and the installed-wheel lifecycle test are rerun, and the
release is tagged `v1.0.0`.
