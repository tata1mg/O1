"""Per-server READ-ONLY MCP tool allowlists.

Why: `--allowedTools mcp__bitbucket` grants EVERY tool of that server — including create_pull_request,
merge_pull_request and create_branch — to an agent whose context is full of untrusted ingested text
(a Confluence PRD, a grooming transcript). Same for atlassian's editJiraIssue/createConfluencePage.
That is the "lethal trifecta" (private data + untrusted content + action capability) in one stage, and the
consensus mitigation is architectural: remove the action capability. These allowlists are that removal —
stages get named read tools only, so an injected instruction has nothing to call.

Adding a server: add its read-only tools here. Unknown servers are DENIED (EngineFailure), deliberately —
a missing entry must fail loudly rather than silently fall back to a whole-server grant.
"""

from __future__ import annotations

from .contracts import EngineFailure

# Tools that are NOT read-only but are granted anyway because a PreToolUse hook constrains every
# invocation to a fixed read-only form. Each entry names its enforcement so the security test can
# hold the exception accountable instead of the read-only invariant silently eroding.
HOOK_GUARDED_TOOLS: dict[str, str] = {
    # arbitrary-JS Plugin API tool; guard_writes.py permits ONLY the fixed enumeration scripts in
    # USE_FIGMA_SCRIPTS (page list / sibling inventory / children inventory), node id substituted
    "use_figma": "rfc_agent.hooks.guard_writes.USE_FIGMA_SCRIPTS",
}

# The browser tools of the testing workflow's `execute_ui_agent` stage (@playwright/mcp). These ACT — an
# agent clicks and types on a live test environment while reading page text nobody vetted — so this is
# the one server granted for what it does rather than for what it reads. The exception is bounded three
# ways: only the tools below are granted (no script evaluation, no file upload, no cookie or route
# tools); every call passes guard_browser.py, which denies a navigation off the run's own origin and
# denies everything when no origin is set; and the stage never hands the agent a credential.
BROWSER_GUARD = "rfc_agent.hooks.guard_browser.denial"
BROWSER_READ_TOOLS: tuple[str, ...] = (
    "browser_snapshot",
    "browser_find",
    "browser_take_screenshot",
    "browser_console_messages",
    "browser_network_requests",
)
BROWSER_ACTION_TOOLS: tuple[str, ...] = (
    "browser_navigate",
    "browser_navigate_back",
    "browser_reload",
    "browser_click",
    "browser_check",
    "browser_uncheck",
    "browser_hover",
    "browser_type",
    "browser_fill_form",
    "browser_select_option",
    "browser_press_key",
    "browser_wait_for",
    "browser_handle_dialog",
    "browser_tabs",
)
HOOK_GUARDED_TOOLS.update(dict.fromkeys(BROWSER_ACTION_TOOLS, BROWSER_GUARD))

# The device tools of the testing workflow's `execute_app` stage (`maestro mcp`). Same exception as the
# browser, on an Android emulator: `run` executes Maestro commands in the app. Bounded by guard_device.py on
# every call — one device serial per session, the run's app only, an allow-list of commands (no JavaScript,
# no clearState, no files or folders of flows), the forbidden-target pattern and the action limit. Left out:
# open_maestro_viewer and every Maestro Cloud tool. list_devices is granted (the server's own instructions
# tell an agent to confirm its device id there); the guard still holds every other call to the assigned one.
DEVICE_GUARD = "rfc_agent.hooks.guard_device.denial"
DEVICE_READ_TOOLS: tuple[str, ...] = ("list_devices", "inspect_screen", "take_screenshot", "cheat_sheet")
DEVICE_ACTION_TOOLS: tuple[str, ...] = ("run",)
HOOK_GUARDED_TOOLS.update(dict.fromkeys(DEVICE_ACTION_TOOLS, DEVICE_GUARD))

READONLY_TOOLS: dict[str, tuple[str, ...]] = {
    # NOT read-only: see BROWSER_ACTION_TOOLS above — every action tool is a named HOOK_GUARDED exception
    "playwright": BROWSER_READ_TOOLS + BROWSER_ACTION_TOOLS,
    # NOT read-only: see DEVICE_ACTION_TOOLS above — `run` is a named HOOK_GUARDED exception
    "maestro": DEVICE_READ_TOOLS + DEVICE_ACTION_TOOLS,
    "bitbucket": (
        "search_code",
        "get_file_content",
        "get_repository",
        "list_repositories",
        "list_branches",
        "list_commits",
        "get_commit",
    ),
    # the context layer (replaced context-service 2026-10-12). Every tool fleetlens 1.30 ships is a read.
    "fleetlens": (
        "get_service_graph",
        "list_services",
        "get_index_info",
        "discover_services",
        "discover_interfaces",
        "list_interfaces",
        "get_service_relationships",
        "get_endpoint_call_graph",
        "get_callers",
        "get_callees",
        "get_symbol",
        "find_symbol",
        "get_source",
        "get_engineering_guidance",
        "discover_libraries",
    ),
    # Mind1 replaced fleetlens (2026-12) with the same read tools; Claude Code reaches its own MCP server
    "mind1": (),  # filled below
    "gsheets": (
        # instrumentation-sheet inventory needs READS only — the server also ships ~35 write tools
        # (append/update/clear/format/delete) that must never reach an agent reading untrusted PRDs
        "sheets_check_access",
        "sheets_get_metadata",
        "sheets_get_values",
        "sheets_batch_get_values",
        "sheets_get_sheet_structure",
        "sheets_get_sheet_dimensions",
    ),
    "atlassian": (
        # Atlassian MCP v2: executeRead is the generic READ entry (sub-pages, comments, search …); the write and
        # destructive entries (executeWrite, executeDestructive) are deliberately not granted
        "getConfluenceContent",
        "getJiraIssue",
        "executeRead",
        "discover",
        "searchConfluence",
        "listJiraIssueComments",
    ),
    "figma": (
        "get_design_context",
        "get_screenshot",
        "get_metadata",
        "get_variable_defs",
        "get_figjam",
        # use_figma is WRITE-capable (arbitrary Plugin API JS) — granted anyway because it is the
        # only reliable large-file enumeration channel (get_metadata's page list silently truncated
        # 25 pages to 1, 2026-08-25). Containment is the guard_writes hook: only the fixed read-only
        # enumeration scripts in USE_FIGMA_SCRIPTS pass; everything else is denied at PreToolUse.
        # Served by mcp.figma.com under the operator's OAuth (surfaces as mcp__claude_ai_Figma__* in
        # stages — the local 3845 bridge does not carry it), probe-verified headless 2026-08-25.
        "use_figma",
    ),
}


READONLY_TOOLS["mind1"] = READONLY_TOOLS["fleetlens"]


# The same service reachable under user-scope names (Stage.inherit_user_mcp): the claude.ai Atlassian
# connector and the official figma plugin expose the SAME tool names under these prefixes. Grants are
# still per-tool — an alias never widens WHICH tools are callable, only which server name serves them.
USER_SCOPE_ALIASES: dict[str, tuple[str, ...]] = {
    "atlassian": ("claude_ai_Atlassian",),
    # Figma: grant every prefix it can arrive under, because which one is live depends on operator setup.
    # The figma PLUGIN (`plugin_figma_figma`) doesn't work headless (probed 2026-07-27) — plugin MCPs
    # aren't loaded for `claude -p` stages. The desktop Dev Mode server (127.0.0.1:3845/mcp) DOES work
    # headless as of 2026-08-11: the 2026-07-27 "never finishes connecting" was the operator's VIEW seat
    # (the server is seat-gated) — with a Dev seat a `claude -p` stage connects and lists all six tools.
    # It is now the default `figma` server (config keeps `figma-remote` = mcp.figma.com as fallback).
    # NOTE: rate limits are IDENTICAL local vs remote (both assume the seat: 15-20/min, 200-600/day,
    # attributed to the team OWNING the file) — local buys no-OAuth + org-block immunity, not quota.
    # Requires the desktop app RUNNING; doctor probes it. The aliases stay as harmless fallbacks.
    "figma": ("plugin_figma_figma", "claude_ai_Figma"),
}


def allowed_tools(servers: tuple[str, ...]) -> list[str]:
    """Explicit `mcp__<server>__<tool>` grants for the stage's servers. Never a whole-server grant."""
    out: list[str] = []
    for s in servers:
        tools = READONLY_TOOLS.get(s)
        if tools is None:
            raise EngineFailure(
                f"MCP server '{s}' has no read-only tool allowlist in mcp_tools.READONLY_TOOLS — refusing to "
                f"grant it (a whole-server grant would hand write tools to an agent reading untrusted input). "
                f"Add its read-only tools there."
            )
        for prefix in (s, *USER_SCOPE_ALIASES.get(s, ())):
            out += [f"mcp__{prefix}__{t}" for t in tools]
    return out
