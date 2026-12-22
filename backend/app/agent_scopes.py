"""What an agent's token lets it do: scopes over the MCP tools (docs/agent-sign-in.md).

Every tool belongs to one scope. The MCP tokens from the environment map onto them: the read token
holds the two read scopes (the read-only tools), the write token and the API token hold all of them.
A token Ops Signals issued to a registered agent holds the scopes it was granted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

FINDINGS_READ = "findings:read"
CASES_READ = "cases:read"
ASK = "ask"
CASES_WRITE = "cases:write"

# In the order agents see them in the OAuth metadata.
SCOPES: tuple[str, ...] = (FINDINGS_READ, CASES_READ, ASK, CASES_WRITE)
READ_SCOPES = frozenset({FINDINGS_READ, CASES_READ})

SCOPE_DESCRIPTIONS = {
    FINDINGS_READ: "Read services, their metrics, findings and analysis runs.",
    CASES_READ: "Read cases, similar past cases and memory status.",
    ASK: "Ask questions answered from findings, cases and docs (may use the configured AI).",
    CASES_WRITE: "Open cases from findings and write the investigation, root cause and resolution.",
}

TOOL_SCOPES: dict[str, str] = {
    "health": FINDINGS_READ,
    "operational_status": FINDINGS_READ,
    "services": FINDINGS_READ,
    "service_metrics": FINDINGS_READ,
    "findings": FINDINGS_READ,
    "finding": FINDINGS_READ,
    "analysis_runs": FINDINGS_READ,
    "analysis_run": FINDINGS_READ,
    "cases": CASES_READ,
    "case": CASES_READ,
    "similar_cases": CASES_READ,
    "memory_status": CASES_READ,
    "assistant_knowledge_status": CASES_READ,
    "question_answer": ASK,
    "assistant_chat": ASK,
    "memory_chat": ASK,
    "analyzer_recommendation": ASK,
    "create_case_from_finding": CASES_WRITE,
    "update_investigation": CASES_WRITE,
    "update_rca": CASES_WRITE,
    "update_resolution": CASES_WRITE,
    "index_case_memory": CASES_WRITE,
}

Level = Literal["read", "write"]


def parse_scopes(value: str | None) -> list[str]:
    """A space-separated scope string as a list, in the order sent, without repeats."""
    seen: list[str] = []
    for item in (value or "").split():
        if item not in seen:
            seen.append(item)
    return seen


def scope_string(scopes: frozenset[str] | set[str] | list[str]) -> str:
    """Scopes in the standard order, space-separated."""
    return " ".join(scope for scope in SCOPES if scope in scopes)


@dataclass(frozen=True)
class AgentAccess:
    """Who is calling and which scopes it holds. `client_id` is set for a registered agent's token,
    None for a token from the environment (or no token at all on an open install)."""

    scopes: frozenset[str]
    client_id: str | None = None
    client_name: str | None = None

    @classmethod
    def of_level(cls, level: Level) -> "AgentAccess":
        return cls(scopes=frozenset(SCOPES) if level == "write" else READ_SCOPES)

    @property
    def level(self) -> Level:
        """"write" when the token holds a scope beyond reading."""
        return "read" if self.scopes <= READ_SCOPES else "write"

    def read_only(self) -> "AgentAccess":
        return AgentAccess(scopes=self.scopes & READ_SCOPES, client_id=self.client_id, client_name=self.client_name)

    def allows(self, tool: str) -> bool:
        scope = TOOL_SCOPES.get(tool)
        return scope is not None and scope in self.scopes

    def refusal(self, tool: str) -> str:
        """Why this token can't call the tool, in the words the agent sees."""
        scope = TOOL_SCOPES.get(tool, "")
        if self.client_id is None:
            return f"{tool} changes data, and this token only allows the read-only tools. Use an MCP write token."
        return f"{tool} needs the {scope} scope, and this token holds: {scope_string(self.scopes) or 'none'}."
