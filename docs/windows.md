# Windows

The supported installation path for Windows users is **WSL2**, using a Linux
distribution. Install Python/uv, Agent Mail, tmux and the agent CLIs **inside
WSL**, then follow [installation.md](installation.md). Keep checkout, config and
spool in the WSL Linux filesystem (for example `~/code` and `~/.local/share`),
not `/mnt/c`, a Windows network share or a synchronized folder. The clients and
wake daemon must share the same Linux environment and native identities.
Use a WSL terminal; run waked in the foreground or enable WSL's systemd support
and use the generated user services. The Linux test matrix applies; a real
WSL2 smoke run is still required before claiming that environment verified.

Native Windows entry points exit immediately with WSL2 guidance. A native port
is feasible but requires a deliberate platform layer and Windows CI, rather
than changing path separators:

- Replace fcntl directory/file locks with a tested cross-process Windows lock;
  retain serialization, exclusive claims and explicit reclaim approval.
- Implement atomic no-replace moves and durable replacement on NTFS, accounting
  for open-file sharing rules, crashes and antivirus interference.
- Add process identity pins using PID plus creation time and boot identity;
  access-denied must remain UNKNOWN, never proof that an owner died.
- Use portable filesystem notifications/polling, replace select-on-pipes and
  POSIX signal/process-tree assumptions, and test cancellation under Proactor.
- Adapt stdio MCP process launch (POSIX exec replacement is unavailable), Codex
  notification transport/named pipes and Claude environment-file persistence.
- Add a Windows Terminal/ConPTY launcher or headless worker with Job Objects,
  explicit argument quoting, controlled environment and safe lifecycle handling.
- Use Windows config/data directories, ACL checks and native service/task
  installation; preserve private config/spool and uninstall ownership checks.
- Run the concurrency, crash recovery, MCP, hooks, context and real client suite
  on Windows before advertising native support.

The role/configuration schema can remain shared. A first native release could
support headless launches while terminal and notification integrations mature.
