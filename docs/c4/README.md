# Agent Mail architecture

## Overview

Agent Mail routes work requests and replies between local agent sessions, within
and across projects. A durable address such as `example-project#reviewer` names
a role; `codex/<native-session-id>` identifies its current actor. Mail can wait
for a future owner without keeping an agent running.

This model is for contributors and operators who need to understand the system
boundary, runtime responsibilities and operational dependencies. It describes
the current implementation at **C4 Level 1 (System Context)** and **C4 Level 2
(Container)**. In C4, a container is a runnable application or data store; it
does not imply Docker. Component and code diagrams are outside this overview.

## How to read this model

Read the system context first to see who participates, then the container view
to see where work and state flow. The system boundary contains Agent Mail's
applications and spool. External systems have their own ownership and
lifecycle. The operator directs policy; this is a human role,
not an authenticated access tier. Session identities can come from client
hooks, explicit caller declarations or daemon-generated launch IDs.

The diagrams show supported relationships, including optional integrations.
They do not require every process or client to be running. An arrow describes
an interaction or state access, rather than a network connection by default.

| Visual | Meaning |
| --- | --- |
| Slate box | Agent Mail as a whole in the system context |
| Blue box | Agent Mail application container |
| Brown person or box | Operator or an interface intended for operator actions; no separate authentication tier |
| Purple box | Agent runtimes and session identity binding |
| Light grey box | External session launcher |
| Dark red cylinder | Filesystem spool holding sensitive data and trusted registry configuration |
| Labelled outline | Agent Mail system boundary; no OS sandbox or tenant isolation |
| Dashed arrow | Directed interaction or state access; dashing does not distinguish optional, asynchronous or network traffic |

Open the linked SVGs at full size to read labels comfortably.

## Level 1: System context

[![Agent Mail system context](rendered/structurizr-SystemContext.svg)](rendered/structurizr-SystemContext.svg)

[Open the system context at full size](rendered/structurizr-SystemContext.svg).

The **operator** configures projects and roles, supervises processing, and
decides what agents may do. **Agent runtimes** execute tasks and exchange mail
through Agent Mail. This external system groups Codex, Claude Code and other
local clients; their models, tools and permission controls remain outside
Agent Mail.

Agent Mail can start eligible roles directly through tmux or detached headless
processes. **agent-sessions** remains an optional external launcher for existing
integrations. Queue operations and interaction with existing agents work
without a launcher or wake daemon.

## Level 2: Containers

[![Agent Mail containers](rendered/structurizr-Containers.svg)](rendered/structurizr-Containers.svg)

[Open the container view at full size](rendered/structurizr-Containers.svg).

All application containers ship in the same Python package. They share queue
and policy code in-process and access the spool directly. There is no central
queue server between them and the filesystem.

| Container | Responsibility and lifetime |
| --- | --- |
| CLI and hooks | `agent-mail` commands perform setup, role and queue operations, status and monitoring. Client-owned startup and reply hooks use this interface. Most commands are short-lived; waits and monitors are bounded or client-controlled. `role exec` can run a tool directly for a one-shot task. |
| Terminal UI | `agent-mail tui` is a separate foreground process for browsing queues, archives, ownership and daemon health. It is read-only by default; explicitly enabled actions mutate state through the same shared operations. |
| MCP server | Each client starts its own `agent-mail-mcp` process and calls tools using JSON-RPC over stdio. The process binds a project and session identity, checks ownership, and hosts the notification listener. It does not launch sessions. |
| Wake daemon | An optional operator-run `agent-mail waked` process scans the spool, reaps certainly dead owners, enforces wake limits, and starts eligible sessions directly or through optional `agent-sessions`. A lock permits one daemon per spool. |
| Operator configuration | Central validated YAML outside checkouts and spools provides global/project/role settings. CLI and TUI edit it; clients and waked resolve the same layered policies. Invalid reloads stop new launches. |
| Private spool | The shared local filesystem store holds Markdown messages with YAML front matter, ownership and registry records, processing controls, notification reservations and wake bookkeeping. The store requires ownership by the current OS user and rejects group/world write access; operators must also keep contents private and outside source checkouts. |

The MCP-to-runtime notification arrow has two concrete implementations: Codex
receives hints through its existing local App Server using JSON-RPC over a
Unix-domain WebSocket; Claude receives experimental MCP channel notifications
over its client connection. These paths require compatible, configured
clients. Other clients can use supported mail operations without receiving
automatic hints. Codex queues a hint on an active turn or starts a model turn
in an idle, already loaded session; this does not launch a new agent process.
Claude turn behavior depends on the client channel implementation. See [client setup](../../adapters/README.md#automatic-role-notifications).

The CLI's direct execution path, omitted from the diagram for readability,
is separate from waking: `role exec` starts
the selected tool in the foreground with a role template and task, without
creating queue traffic. Normal mail delivery only writes queue state.

## Architecture summary

**Work exchange.** A session explicitly takes an available role, then sends
work to a project, role or exact session. The recipient claims pending mail
into processing, optionally replies using the parent's stored return route,
and finishes into the archive. Releasing a message requeues it; releasing a
role relinquishes ownership while leaving mail available for a successor.
Filesystem location determines queue state. See the
[protocol](../../PROTOCOL.md) for transition and ownership rules.

**Active and absent recipients.** A client-owned MCP listener observes spool
changes and sends bounded, best-effort hints to eligible current owners. Hints
carry addresses and message IDs; recipients still check ownership and claim
mail explicitly. Notification reservations survive reconnects. If a role has
eligible pending mail and no live owner, the optional wake daemon can request
a new session. Native watchers and periodic fallback scans observe idle queues
without model calls, but delivering a hint can start a model turn in an existing
Codex session. Notification dispatches are rate limited; they are not free of
model usage.

**Concurrency and recovery.** Shared operations use filesystem locks and
atomic publication/moves to coordinate processes. The protocol is a
best-effort local queue: it does not promise power-loss durability or
exactly-once task execution. Process pins distinguish certainly dead owners
from unverified owners; uncertainty does not authorize automatic takeover.

**Operator control and process lifetime.** A durable spool-wide pause stops
new claims, notifications and wake launches while allowing current work to
reply, finish or release. Running agents are not suspended. The daemon must
have a separate service lifetime from agent clients and their MCP children.
Restarting it neither reconnects clients nor reloads their imported code;
upgraded clients reconnect to load a new MCP version. Launcher isolation and
restart checks are an integration requirement, described in
[connection recovery](../../adapters/README.md#service-restarts-and-connection-recovery).

## Security and trust boundaries

The model boundary identifies Agent Mail's responsibilities; it is not an OS
security sandbox. Access is governed by local filesystem permissions, client
configuration and the operator's policies. Role ownership checks coordinate
actors but do not authenticate mutually untrusted users who can write the
same spool. Session IDs identify actions; they are not credentials or proof of
identity provenance. MCP callers may declare an ID, client hooks can provide a
native ID, and daemon launches can use minted IDs.

The spool contains potentially sensitive message bodies, checkout paths and
operational records. Keep it private and outside source checkouts. `config init` creates new spools with mode 0700. Existing spools must be owned
by the current user and not writable by other users; `doctor` warns about read
access. Individual legacy files may remain readable, so inspect existing
permissions. The configuration file must also be owned by the current user,
not writable by others, and outside checkouts/spools. `AGENT_MAIL_FORBIDDEN_ROOTS`
is an additional exact-path guard used by tests, not a subtree exclusion policy. Project
subdirectories provide routing namespaces, not tenant isolation. Message
content is task data; receiving a request does not grant permission to act
across a project's authority boundary.

CLI/TUI paths intended for the operator can alter processing and ownership.
Agent Mail does not authenticate an operator separately from an agent with
access to those commands and the same spool. Client tool permissions and local
access policy must restrict these actions.

The project registry and central project configuration select launch checkouts.
Operator-owned central policy approves unattended harnesses, lifecycles and
permission arguments. Checkout templates can supply charters and bounded
instruction files, but unattended launches refuse tool/lifecycle/permission
changes absent matching central approval. Manual direct execution preserves
legacy checkout overrides. Review imported role policy before approving it.
Models, effort and argument syntax are selected together per harness; project
instructions are task context, not a new authority boundary. Fresh context is
the default; explicit reuse is bound to the same project, role, harness and
canonical checkout and still requires a new ownership token.

Agent Mail's modeled interfaces are local files, stdio, local process
execution and a Unix socket; this implementation exposes no public HTTP
service. A client may contact model providers or other tools independently,
which is outside this system's boundary.

## Evidence and assumptions

**Confirmed** means visible in the current repository. All material elements
and relationships in the diagrams are confirmed; the table identifies the
main evidence rather than every supporting module.

| Architectural fact | Evidence |
| --- | --- |
| Separate CLI, TUI, MCP and daemon entry paths; shared Python distribution | [pyproject.toml](../../pyproject.toml), [entry.py](../../src/agent_mail/entry.py), [cli.py](../../src/agent_mail/cli.py) |
| Per-client stdio MCP process and in-process notification listener | [mcp_server.py](../../src/agent_mail/mcp_server.py), [session_notifications.py](../../src/agent_mail/session_notifications.py) |
| Codex Unix socket delivery and Claude MCP channel events | [codex_app_server.py](../../src/agent_mail/codex_app_server.py), [session_notifications.py](../../src/agent_mail/session_notifications.py) |
| Spool layout, ownership, queue transitions and best-effort guarantees | [PROTOCOL.md](../../PROTOCOL.md), [store.py](../../src/agent_mail/store.py), [services.py](../../src/agent_mail/services.py) |
| Project-to-checkout routing and explicit/native identity binding | [registry.py](../../src/agent_mail/registry.py), [identity.py](../../src/agent_mail/identity.py), [mcp_server.py](../../src/agent_mail/mcp_server.py) |
| Wake eligibility, loop controls and external launch contract | [waked.py](../../src/agent_mail/waked.py), [wake.py](../../src/agent_mail/wake.py), [launcher.py](../../src/agent_mail/launcher.py) |
| Central layered policy, bounded checkout instructions and client launch arguments | [config.py](../../src/agent_mail/config.py), [templates.py](../../src/agent_mail/templates.py), [launcher.py](../../src/agent_mail/launcher.py), [direct.py](../../src/agent_mail/direct.py) |
| Direct role execution, TUI actions and persistent processing control | [direct.py](../../src/agent_mail/direct.py), [tui.py](../../src/agent_mail/tui.py), [processing.py](../../src/agent_mail/processing.py) |

**Modeling choices:** CLI/hooks and the TUI are shown separately because they
have different interaction patterns and lifetimes, despite sharing an entry
point and package. Agent runtimes are one external black box; the description
above distinguishes their notification transports. Operating-system services,
project checkouts and model providers are not expanded into deployment or
component views.

**Unknown or deployment-specific:** the operator's filesystem access policy,
backup/encryption arrangements, installed client versions, and concrete
launcher process isolation are not established by this repository alone.
The diagrams show integration contracts, not certification of a particular
machine's configuration. No additional inferred runtime dependency is modeled.

## Maintenance

[src/workspace.dsl](src/workspace.dsl) is the canonical Structurizr DSL entry
point. Edit responsibilities and relationships in [src/model.dsl](src/model.dsl),
view membership/layout in [src/views.dsl](src/views.dsl), and appearance in
[src/styles.dsl](src/styles.dsl). The Container view includes
[src/container-layout.puml](src/container-layout.puml) to select PlantUML's
bundled ELK layout engine; it defines no elements or relationships. Keep the
two levels consistent and update the evidence when behavior changes.

Render from the repository root with GNU Make and Docker or rootless Podman:

```sh
make -C docs/c4 render
# From any directory, given the path to this Makefile:
make -f docs/c4/Makefile render
# If Docker is unavailable:
make -C docs/c4 render DOCKER=podman
```

The Makefile exports DSL to PlantUML and renders SVG in a fresh temporary
directory. Failed export or rendering leaves existing diagrams untouched.
After success it copies the new SVGs into `rendered/` and removes obsolete
`structurizr-*.svg` outputs for deleted or renamed views.

The Makefile pins multiplatform manifest digests for `structurizr/structurizr`
and `plantuml/plantuml`, pulling them if absent; offline rendering requires
cached images. The checked-in pins were verified with rootless Podman on Linux
amd64 (Structurizr 2026.04.19; PlantUML 1.2026.3). Other platforms and Docker
implementations still need their own verification. `STRUCTURIZR_IMG` and `PLANTUML_IMG` allow explicit
overrides. To upgrade, pull the chosen image versions, inspect their registry
manifest digests (not only local image IDs), update the pins, render twice and
compare SVG hashes. Inspect both diagrams and commit the pins and regenerated
SVGs together. Record tested platforms and renderer versions here.
These are documentation tools, not Agent Mail runtime dependencies.
Exporter settings are documented in the
[Structurizr PlantUML export reference](https://docs.structurizr.com/export/plantuml);
the layout directive is documented in the
[PlantUML ELK reference](https://plantuml.com/elk).

Commit the DSL, this explanation and both generated `rendered/*.svg` files
together. Inspect the diagrams after rendering for readable labels, crossing
arrows and correct abstraction levels. Do not edit SVGs directly. Temporary
PlantUML files and Java caches stay in the temporary staging directory,
which the EXIT trap removes on success or failure. `make -C docs/c4 clean`
removes generated outputs so they can be rebuilt.
