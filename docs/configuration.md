# Configuration

## One operator-owned file

`agent-mail config path` prints the location. Resolution is
`AGENT_MAIL_CONFIG` (absolute path), then
`$XDG_CONFIG_HOME/agent-mail/config.yaml`, then
`~/.config/agent-mail/config.yaml`. An explicitly selected missing file is an
error. A missing default file preserves existing environment-only setups.
`agent-mail config init` creates schema 1 configuration and a private marked
spool. Configuration is separate from the schema 1 project registry; registering
a checkout again does not erase policy.

The file must belong to you, must not be writable by group/others, must not be
a symlink, and must live outside checkouts and spools. New files are mode 0600;
new config/spool directories are 0700. Keep the spool on local storage, outside
Git and cloud-synced folders. The config is an operator trust boundary, not a
security sandbox against arbitrary code running as your own OS user.

```sh
agent-mail config edit
agent-mail config validate
agent-mail config set roles.reviewer.auto_launch false
agent-mail config set projects.example.roles.reviewer.effort high
agent-mail config unset projects.example.roles.reviewer.effort
agent-mail config show --explain --project example --role reviewer
```

Values use YAML syntax; quote lists/maps and strings containing shell syntax.
For names containing dots, use JSON Pointer:
`agent-mail config set /projects/example.app/roles/reviewer/context fresh`.
Edits validate before atomic replacement and serialize with a file lock. A bad
edit leaves the old file intact and retains the draft path. Set `VISUAL` or
`EDITOR` (argument list, no shell expansion). In `agent-mail tui --allow-actions`,
press **c** to open the same editor; the normal read-only TUI cannot edit config.

Valid policy changes apply on the next daemon pass. A pass sees one consistent
snapshot. Invalid reloads block new launches, report the error in output and
heartbeat, and retain the previous valid snapshot in memory. They never clear
pause flags, role suspensions or wake counters. Fix the file to resume normal
planning. Changing the spool path requires a restart of clients and waked;
regenerate service/client files for new executable, config or spool paths.

## Schema and mixed-version clients

The central file's required integer `schema: 1` versions the configuration
format, independently of the Agent Mail application version and the spool's
message/registry formats. It stays at 1 for additions that are safe for older
readers to ignore. A change to existing meanings, required behavior, or security
restrictions requires a new schema version. Unsupported versions are rejected
with an upgrade instruction; readers never guess or automatically migrate them.

Readers tolerate unrecognized fields at the top level and inside global,
project, role, harness, wake and profile settings. They warn with field paths
(without field values), preserve the data, and omit it from effective policy.
Repeated reads of the same file/field set normally warn once per process;
this cache is bounded. If a sender-routing list contains an unfamiliar rule
field, routing from that list is disabled and the role's configured tool is
used; a later fallback cannot catch senders from an unfamiliar earlier rule.
Recognized fields still undergo validation, including inside disabled rules.
A rule missing the required tool or harness/role condition still makes the
file invalid. A profile containing only unfamiliar fields cannot approve a
routing target; an explicitly empty profile retains its existing meaning.
Listing a role in central configuration still opts it into the built-in role
template, even if its settings contain only unfamiliar fields.
Unknown harness references and invalid project/role identifiers are errors,
not optional extension fields.

`config show` includes preserved fields; `config show --explain` reports only
settings understood by this client. `config set/unset`, the editor and the TUI
editor preserve unknown data when changing other settings. YAML formatting and
comments may be rewritten, as before. `config set` and the editor (including
the TUI editor) reject newly introduced unknown field paths to catch typos;
existing fields from a newer client are retained, including when sender rules
are reordered. Failed editor validation preserves the draft and leaves the
configuration unchanged. Renaming a project or role containing unknown fields
introduces new field paths and requires editing the file directly with an
external editor, followed by `config validate`. Legacy checkout role YAML is also
tolerant of unfamiliar fields, with warnings; it remains versionless.

**Upgrade readers before expanding a shared file.** Releases before this
compatibility change reject unknown fields. Upgrade and restart every CLI/MCP
client and wake daemon that reads the shared configuration before adding future
settings. New fields have no effect in readers that do not implement them;
do not rely on such fields for a permission restriction while older readers
are still in use. Back up the file before upgrades or edits.

## Precedence and defaults

| Setting | Highest precedence → lowest |
| --- | --- |
| Config path | `AGENT_MAIL_CONFIG` → `XDG_CONFIG_HOME` → HOME default |
| Spool | CLI `--root` → `AGENT_MAIL_ROOT` → central `spool` |
| Wake options | explicit `waked` flags → central `wake` → built-ins below |
| Role policy | explicit `role exec --model`/`--effort` for those two fields → explicit `role exec --tool` / MCP `role_config(tool=...)` → matched sender tool selection → legacy checkout role fields → project role (flat, then selected profile) → project defaults (flat, then selected profile) → global role (flat, then selected profile) → global defaults (flat, then selected profile) → built-in role |
| Project checkout | central `projects.<name>.checkout` → spool registry |

There are no environment overrides for model, effort or wake caps. The legacy
`AGENT_SESSIONS_DEFAULT_IDLE_TIMEOUT` is excluded from launch inheritance;
`wake.default_idle_timeout` / `--default-idle-timeout` is authoritative.
MCP role_config defaults to the calling harness when native identity is known;
it describes that harness's charter without changing the running model.

Default wake policy: backend `auto` (existing `agent-sessions` if on PATH,
otherwise bundled launcher), launcher `tmux`, max concurrent wakes **3**, wakes
per role/hour **12** (temporary launch deferral), exchanges/thread **20** per
**1800 seconds**, repeated bursts **3** per **86400 seconds**, in-flight TTL **180s**, requeues
per message **3**, polling interval **5s**, grace idle timeout **10m**. Configuration polling intervals are limited to
**0.1–86400 seconds**; positive integer caps and TTL are limited to **1000000**
to reject runaway settings. Set
`wake.backend: builtin` for a predictable installation independent of an
optional external launcher. Context reuse and custom adapters always use the
bundled launcher in auto mode; explicitly selecting `agent-sessions` rejects
those capabilities rather than silently ignoring them.

Existing built-in role charters, models, effort and permission flags are
preserved. Reviewer defaults use GPT-6 Astra/high or Claude opus/xhigh; other
roles retain the defaults in `agent-mail role show ROLE --json`. Set both model
and effort when selecting a different model: a model-only override retains the
role's effort. Empty model/effort strings delegate the choice to the client.
Model names must be valid for your installed harness/account; Agent Mail does
not provision models. Built-in reviewer Codex arguments enable network access
for posting reviews. No new global permission flags are added.

`auto_launch` defaults to **true** for eligible templates, `context` to
**fresh**, lifecycle to **ephemeral**. An arbitrary role still needs a named
central role, a checkout template or an explicit legacy default template;
misspelled untemplated roles remain dead letters. Disabling auto-launch leaves
mail pending and does not prevent manually acquiring the role. Case-only project
and role name differences are rejected for macOS filesystem portability.

## Global, project and role example

```yaml
schema: 1
spool: /home/alex/.local/share/agent-mail/spool # use your own absolute path
wake:
  backend: builtin
  launcher: tmux
  max_concurrent_wakes: 3
  exchanges_per_thread: 20
  thread_window_seconds: 1800
  thread_burst_limit: 3
  thread_burst_window_seconds: 86400
defaults:
  context: fresh
roles:
  reviewer:
    tool: claude
    lifecycle: ephemeral
    profiles:
      claude:
        model: opus
        effort: high
      codex:
        model: gpt-6.1-sol
        effort: high
    sender_rules:
      - harness: claude
        role: publisher
        tool: codex
projects:
  example:
    checkout: /home/alex/code/example
    instructions: [SOUL.md]
    defaults:
      effort: medium
    roles:
      reviewer:
        auto_launch: true
        context: fresh
      helper:
        auto_launch: false
        tool: codex
        prompt: Answer project questions using its durable documentation.
```

Only known fields are accepted. Profiles apply at their own layer: that layer's flat fields, then its selected
profile, then the next more specific layer. A global profile cannot override a
project role's flat value. Explain uses the same resolution and reports each
field's source. An empty target profile (`claude: {}`) intentionally approves
sender routing to that harness using its built-in defaults; set model, effort
and arguments explicitly when those defaults are unsuitable. Lists replace the previous layer (project-level `instructions` are
prepended to the effective role's `instructions`). A harness switch drops the
old harness's flat model, effort and arguments, then selects the new profile.
Flat model, effort and arguments belong to the tool effective at their layer,
including a tool inherited from an earlier layer. Prefer explicit `profiles`
when mixing harnesses across layers.
Sender routing requires an explicit operator-approved target profile. Model,
effort and arguments switch together. Explicit manual tool selection can use
built-in defaults when no profile exists.

Rules are evaluated in order against the **oldest pending message**, so mixed
senders still produce one launch. Fields are `harness`, `role`, optional
`project`, and required `tool`; harness or role is required. Unknown sender
kinds do not route. Cross-project senders do not route unless the rule explicitly
names their project. Sender identity is self-asserted, so approve every target
profile as equally acceptable for the receiving role. Message bodies cannot
choose a harness, model, arguments or environment. Existing per-role/thread
limits apply across harness variants. Dry-run output and wake events identify
the selected harness, trigger and matched sender-rule index. Dry-run checks the
selected harness and tmux prerequisites without creating launch jobs.

## Project instructions and context

Create SOUL.md in the registered checkout and explicitly list it under
`projects.<name>.instructions`. Relative files must stay inside the checkout,
be regular UTF-8 files and contain no symlink components. Individual and
combined instruction/charter content is bounded to **64 KiB**. Global or role
`instructions` can add further relative files. Canonical paths are included
once; `role_config.soul_source` lists the resolved instruction files. Bootstrap order is the Agent
Mail ownership/task-data contract, project instructions, then role charter.
The same composition is used by automatic launches, `role exec` and
`role_config`. Files are read from the **registered checkout's current branch**,
which may differ from the worktree sending mail. Files are not automatically
created or overwritten. SOUL content never overrides the user's instructions.

`context: reuse` is opt-in. It can reuse only a native session recorded following
an acknowledged daemon launch for the same project, role, harness and canonical
checkout. Manual claims and synthetic wake IDs do not create reusable contexts.
Absent or unrelated records start fresh; corrupt records block the launch.
Every wake gets a new token and charter. Historical conversation data persists
when reused, so prefer fresh context for independent reviews or unrelated work.
`role resume` clears a suspension; it is distinct from context reuse.

## Other harnesses

Codex and Claude have built-in command adapters. Other installed CLIs can be
configured with argument vectors; consult that CLI's help for its actual flags.
This illustrative adapter shows the contract, not a claim that every harness
accepts these options:

```yaml
harnesses:
  my-agent:
    command: [/absolute/path/to/my-agent]
    model_args: [--model, '{model}']
    effort_args: [--effort, '{effort}']
    headless_args: [run]
    resume_args: [--resume, '{session_id}']
    prompt_mode: argument # or stdin
roles:
  helper:
    tool: my-agent
    model: chosen-model
    effort: medium
    context: fresh
    prompt: Handle the assigned project task.
```

OpenCode, Muse, Gemini or another harness needs its actual executable/flags,
Agent Mail MCP configuration, and native session identity propagation. A custom
adapter alone does not provide those client integrations. For stdin mode the
worker writes the charter to stdin; argument mode appends one literal prompt
argument. Commands are never interpreted as shell scripts. Only `{model}`,
`{effort}` and `{session_id}` placeholders in their respective arrays are
expanded. A custom harness needs resume_args to opt into reuse.

Wake children receive a documented environment allowlist (home/PATH, locale,
XDG, Agent Mail routing, common harness credentials/config and desktop/SSH
transport). Native identity variables are removed. Add extra variable **names**
with role/project/default `environment: [MY_PROVIDER_API_KEY]`; values are read
from the daemon, never stored in configuration or logs. For example:

```yaml
roles:
  publisher:
    environment: [GH_TOKEN, GITLAB_TOKEN, LOCALE_ARCHIVE, LOCALE_ARCHIVE_2_27]
```

This applies to both the bundled and `agent-sessions` backends. Environment
entries must be valid variable names, never assignments. `PATH` is already
inherited and entries cannot change its value; operators must configure the
daemon/service PATH. Dynamic loader variables such as `LD_PRELOAD` are excluded
unless the operator explicitly lists their names. Include the exact locale
archive names used by your environment; Nix glibc may use versioned
`LOCALE_ARCHIVE_*` names. Doctor reports declared names and inherited names it
would withhold from its own environment, once for the default allowlist and
separately for roles declaring extra names; run it in the daemon's environment
when diagnosing a service. Waked logs declared names alongside routing decisions,
never values. Unrelated variables
are not inherited. Private launch jobs contain the needed environment and are
deleted when the worker starts; protect spool backups as sensitive data.

## Upgrading legacy role files

Checkout `.agent-mail/roles/ROLE.yaml` and `default.yaml` remain supported.
Their supported legacy fields are unchanged. Before unattended use, any
non-default tool/lifecycle and any tool_args must match operator configuration:

```sh
agent-mail config import-roles --project example
# Review the proposed settings and remove any permission grants you do not want.
agent-mail config import-roles --project example --apply
agent-mail waked --once --dry-run --project example
```

The first command only prints a proposal. `--apply` is the operator's explicit
approval and imports the current files under project roles/defaults without
changing checkout files. It can override existing values at that layer; inspect
before applying. Existing prompt text and launch arguments are preserved. New
policy knobs belong in the central file so old clients continue understanding
legacy checkout files. Back up config before imports or upgrades.
