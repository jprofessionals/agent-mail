from __future__ import annotations

from collections.abc import Mapping

from agent_mail.models import AgentId

NATIVE_ID_VARIABLES = {
    "codex": "CODEX_SESSION_ID",
    "claude": "CLAUDE_SESSION_ID",
    "gemini": "GEMINI_SESSION_ID",
    "opencode": "OPENCODE_SESSION_ID",
}


class IdentityError(RuntimeError):
    pass


def resolve_identity(environment: Mapping[str, str], *, harness: str | None = None) -> AgentId:
    explicit = environment.get("AGENT_MAIL_AGENT_ID")
    if explicit:
        return AgentId.parse(explicit)
    if harness:
        variable = NATIVE_ID_VARIABLES.get(harness)
        if variable is None:
            raise IdentityError(f"unsupported harness {harness!r}; set AGENT_MAIL_AGENT_ID")
        native_id = environment.get(variable)
        if not native_id:
            raise IdentityError(f"{variable} is required for {harness} identity")
        return AgentId.parse(f"{harness}/{native_id}")
    candidates = [
        AgentId.parse(f"{kind}/{environment[variable]}")
        for kind, variable in NATIVE_ID_VARIABLES.items()
        if environment.get(variable)
    ]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        raise IdentityError("multiple harness identities found; set AGENT_MAIL_AGENT_ID")
    raise IdentityError("set AGENT_MAIL_AGENT_ID or expose a supported harness session ID")
