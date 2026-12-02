"""The RFC context layer's approved operations and their engine-facing names (issue #24)."""

from __future__ import annotations

from dataclasses import dataclass, field

from .mcp_tools import READONLY_TOOLS


@dataclass(frozen=True)
class Backend:
    name: str
    label: str
    server: str
    prefix: str

    def tool(self, canonical: str) -> str:
        return self.prefix + canonical

    @property
    def tools(self) -> tuple[str, ...]:
        return tuple(self.tool(op) for op in READONLY_TOOLS["fleetlens"])


FLEETLENS = Backend("fleetlens", "FleetLens", "fleetlens", "mcp__fleetlens__")
MIND1 = Backend("mind1", "Mind1 via gateway", "litellm", "mcp__litellm__mind1_")

_TOOL_IDS = {b.tool(op): (b.name, op) for b in (FLEETLENS, MIND1) for op in READONLY_TOOLS["fleetlens"]}


def tool_metadata(name: str) -> dict[str, str]:
    """Exact matches only: a new tool on either server is not automatically a context tool."""
    found = _TOOL_IDS.get(name)
    return {"context_backend": found[0], "context_tool": found[1]} if found else {}


@dataclass(frozen=True)
class Binding:
    """Resolved access for one run invocation. Only the backend/exposures are persisted across resumes."""

    backend: Backend | None
    why: str
    exposures: dict[str, str] = field(default_factory=dict)
    fleetlens_registration: dict | None = None
    fleetlens_http: dict | None = None
    index: dict | None = None
    fatal: bool = False

    @property
    def codemode(self) -> bool:
        return any(mode in {"codemode", "codemode-deferred", "deferred"} for mode in self.exposures.values())

    def resume_key(self) -> dict:
        return {"backend": self.backend.name, "exposures": self.exposures} if self.backend else {}

    def prompt_note(self) -> str:
        if self.backend != MIND1:
            return ""
        suffix = "\n\nContext tools: references to FleetLens in this prompt mean Mind1 via the Axon gateway. "
        direct = [op for op in READONLY_TOOLS["fleetlens"] if self.exposures[MIND1.tool(op)] == "direct"]
        if direct:
            which = f" ({', '.join(direct)})" if self.codemode else ""
            suffix += f"Call direct tools{which} as `{MIND1.prefix}<operation>`. "
        if self.codemode:
            suffix += ("For context tools not declared directly, use `codemode`: "
                       "call `await tools.mcp__litellm__mind1_<operation>(args)` and return only the needed evidence. "
                       'For example `tools.mcp__litellm__mind1_find_symbol({query: "name"})` '
                       "when find_symbol is exposed through codemode.")
        return suffix.rstrip()
