operator = person "Operator" "Configures roles, directs work and controls processing." "Admin"

agents = softwareSystem "Agent runtimes" "Codex, Claude Code and other local clients. Execute tasks under client permissions; bind session identities." "External,Identity"

launcher = softwareSystem "agent-sessions" "Optional launcher. Starts role sessions in registered checkouts." "External"

mail = softwareSystem "Agent Mail" "Routes work and replies between project roles and exact sessions; retains pending work until explicitly handled." {
    daemon = container "Wake daemon (optional)" "Reaps dead owners; launches via trusted registry and role configuration within wake limits." "Python / agent-mail waked"
    mcp = container "MCP server" "Client-owned mail tools and best-effort hints; can trigger an existing session turn." "Python / MCP SDK / agent-mail-mcp"
    cli = container "CLI and hooks" "Queue and role commands, setup, status and client lifecycle hooks." "Python 3.12+ / agent-mail"
    tui = container "Terminal UI" "Queue and health browser, central configuration editor and explicitly enabled operator actions." "Python / urwid / agent-mail tui" "Admin"
    config = container "Operator configuration" "Global, project and role launch policy; separate from checkouts and queue state." "Local filesystem / validated YAML" "Database,Admin"
    spool = container "Private spool" "Messages, ownership, trusted checkout registry and processing state; private access required." "Local filesystem / Markdown, YAML and JSON" "Database,Queue,SensitiveData"
}

// Context relationships describe intent, without runtime or transport details.
operator -> mail "Configures and oversees role work"
agents -> mail "Exchange work requests and replies"
mail -> agents "Prompt current owners to handle mail"
mail -> agents "Start an eligible unowned role"
mail -> launcher "Optionally delegate session creation"
launcher -> agents "Start role sessions"

// Container relationships describe the concrete local runtime paths.
operator -> mail.cli "Manage work" "Terminal commands"
operator -> mail.tui "Inspect queues" "Terminal interaction"
agents -> mail.cli "Commands and hooks" "Local subprocess / JSON"
agents -> mail.mcp "Call mail tools" "MCP / JSON-RPC over stdio"
mail.mcp -> agents "Deliver hints (may start turn)" "Codex: Unix socket; Claude: MCP channel"
directRun = mail.cli -> agents "Run a one-shot role (optional)" "Local subprocess / stdin"
mail.cli -> mail.spool "Mail and configuration" "Local filesystem"
mail.tui -> mail.spool "Status and enabled actions" "Local filesystem"
mail.mcp -> mail.spool "Mail and notification state" "Local filesystem"
mail.daemon -> mail.spool "Queues and wake state" "Local filesystem"
mail.daemon -> agents "Launch eligible role directly" "tmux or detached subprocess"
mail.daemon -> launcher "Optionally delegate launch" "agent-sessions start / subprocess"
mail.cli -> mail.config "Read and update policy" "Local filesystem"
mail.tui -> mail.config "Read and edit policy" "Local filesystem"
mail.mcp -> mail.config "Read effective role policy" "Local filesystem"
mail.daemon -> mail.config "Reload launch policy" "Local filesystem"
