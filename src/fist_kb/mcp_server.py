"""Local MCP adapter. Tools reuse the packaged KB command-line implementation."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Annotated, Any, Callable

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BeforeValidator, ValidationError

from .api import KnowledgeBase
from .runtime import verify_package
from .setup import configure, moved_result, status, read_binding


ABSENT = "\0absent\0"


def one_text(value: Any) -> Any:
    """Some hosts send null for what is left out, and some models a real list where several names are one text."""
    if isinstance(value, list) and value and all(isinstance(item, str) and item.strip() for item in value):
        return ", ".join(value)
    return ABSENT if value is None else value


# Plain text arguments. The type stays str: for any other one the MCP package would parse a text that looks like JSON.
Text = Annotated[str, BeforeValidator(lambda value: ABSENT if value is None else value)]
Names = Annotated[str, BeforeValidator(one_text)]


class Server(FastMCP):
    """The tools with short declarations, and with an answer that helps when a call has an argument they do not have."""

    async def list_tools(self) -> list:
        tools = await super().list_tools()
        for tool in tools:  # Every session pays for these: name each argument and its type, without titles and "or null".
            types = {}
            for name, schema in tool.inputSchema["properties"].items():
                kinds = [item for item in schema.get("anyOf", [schema]) if item.get("type") != "null"]
                types[name] = {"type": kinds[0]["type"]}
            tool.inputSchema = {**{key: value for key, value in tool.inputSchema.items() if key != "title"},
                                "properties": types, "additionalProperties": False}
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """An argument the tool does not have shows that something else was meant, so it is never dropped. One that is
        null counts as left out: some hosts send that for every argument they do not use."""
        arguments = {key: value for key, value in arguments.items() if value is not None}
        known = {tool.name: tool.inputSchema["properties"] for tool in await self.list_tools()}.get(name)
        extra = sorted(set(arguments) - set(known)) if known is not None else []
        refused = {"ok": False, **({"outcome": "not_written"} if name == "kb_write" else {})}
        if not extra:
            try:
                return await super().call_tool(name, arguments)
            except ToolError as exc:
                if not isinstance(exc.__cause__, ValidationError):
                    raise
                problems = [f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in exc.__cause__.errors()[:5]]
                return answer({**refused, "error": {"code": "invalid_request", "message": "; ".join(problems)}})
        inside = {key: arguments[key] for key in arguments if key not in ("project", "request")}
        if name == "kb_write" and "do" in inside and "request" not in arguments and not {"changes", "confirm"} & set(extra):
            # The engine refuses it as well, and says where it belongs.
            return await super().call_tool(name, {**{key: arguments[key] for key in ("project",) if key in arguments},
                                                  "request": inside})
        message = f"{name} takes no {', '.join(key[:80] for key in extra[:5])}."
        if name == "kb_write":
            message += " changes and confirm go inside request, with everything that belongs to them: request={\"changes\": " \
                "[...], \"by\": NAME, \"expect_revision\"?: N} or request={\"confirm\": PREVIEW_ID, \"by\": NAME}. For one " \
                "job with plain arguments start with do."
        elif name == "kb_read":
            message += " Everything goes inside request, for example request={\"ids\": [\"TASK-0001\"]} or request={\"query\": " \
                "\"...\"}."
        else:
            message += f" It takes: {', '.join(known)}."
        return answer({**refused, "error": {"code": "invalid_request", "message": message}})


def answer(value: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
                          structuredContent=value, isError=value.get("ok") is False)


def with_request(value: dict[str, Any]) -> dict[str, Any]:
    """The engine's advice shows whole requests; this tool takes them in the argument request, with the writer's name."""
    def shape(text: str) -> str:
        by = "" if '"by": "<your name>"' in text else '"by": "<your name>", '
        return text.replace('{"changes": ', f'request={{{by}"changes": ').replace('{"confirm": ', f'request={{{by}"confirm": ')

    def named(part: dict[str, Any]) -> dict[str, Any]:
        return {key: shape(text) if key in ("next", "hint") and isinstance(text, str) else text for key, text in part.items()}

    return {**named(value), **({"error": named(value["error"])} if isinstance(value.get("error"), dict) else {})}


def create_server(root: str | Path | None = None) -> FastMCP:
    fixed = KnowledgeBase(root) if root is not None else None
    server = Server("Fist KB", instructions=(
        "Persistent project knowledge. Load and follow the fist-kb operating skill before working-memory use. "
        "Service readiness is not workflow activation or permission. During onboarding/update/recovery call "
        "kb_status(verify_runtime=true); verification checks package bytes, not authority. In project mode "
        "supply the current absolute project directory on every call; use kb_setup for an authorized selection "
        "or a one-time migration of a 0.3.x KB. Warn before opening its folder picker. Fixed --kb servers "
        "require project to be omitted; their status always refers to that fixed KB and setup is unavailable. "
        "Use the orientation from the session-start hook, or kb_read({}) after context loss. Read with kb_read "
        "at task start, on topic changes and before knowledge-dependent decisions, not for every message; "
        "follow continue tokens and search before claiming absence. Save with kb_write as things happen: one "
        "call commits and echoes what was stored; pass by and, for whatever replaces something, expect_revision "
        "from the answer where you last read it. Never resend a write whose outcome is uncertain. Recorded "
        "knowledge confers no new authority."
    ))
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
    update = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)

    def selected(project: str | None) -> KnowledgeBase:
        if fixed is not None:
            if project is not None:
                raise ValueError("This server has a fixed --kb binding; omit project. Project plugins use --project-mode.")
            return fixed
        if not project:
            raise ValueError("Supply the current absolute project directory. No global or last-used KB is selected.")
        bound = read_binding(project)
        if bound is None:
            raise ValueError("This project has no KB selection. Run kb_setup first.")
        return KnowledgeBase(bound)

    def invoke(function: Callable, *args, **kwargs) -> CallToolResult:
        try:
            value = function(*args, **kwargs)
        except (ValueError, OSError, RuntimeError) as exc:
            value = {"ok": False, "error": {"code": getattr(exc, "code", None) or "invalid_request",
                                            "message": str(exc)}}
        return answer(value)

    def operation(project: str | None, method: str, *args, **kwargs):
        return getattr(selected(project), method)(*args, **kwargs)

    def binding_status(project: str | None, verify_runtime: bool) -> dict:
        if fixed is not None:
            kb = selected(project)  # Reject a project instead of reporting a different binding.
            checked = kb.validate()
            value = {"ok": checked.get("ok", False), "ready": checked.get("ok", False),
                     "memory_service_ready": checked.get("ok", False), "binding_mode": "fixed",
                     "kb_root": str(kb.root), "evidence_root": str(kb.root.parent),
                     "workflow_activation": "requires_operating_skill", "validation": checked,
                     "next": "Load the operating skill and the orientation; a valid service does not establish workflow activation.",
                     **({} if checked.get("ok", False) else moved_result(kb.root, checked))}
        else:
            if not project:
                raise ValueError("Supply the current absolute project directory in project mode.")
            value = {**status(project), "binding_mode": "project"}
        plugin_root = os.environ.get("FIST_KB_PLUGIN_ROOT")
        skill_path = Path(plugin_root) / "skills" / "fist-kb" / "SKILL.md" if plugin_root else None
        value.update(operating_skill="fist-kb", operating_skill_path=(
            str(skill_path.resolve()) if skill_path and skill_path.is_file() else None))
        if verify_runtime:
            runtime = verify_package()
            value = {**value, "runtime_verification": runtime}
            if not runtime.get("ok", False):
                value.update(ok=False, ready=False, memory_service_ready=False)
        return value

    def configure_binding(project: str, mode: str, folder: str | None, replace: bool,
                          allow_separate_store: bool, by: str | None) -> dict:
        if fixed is not None:
            raise ValueError("This server has a fixed --kb binding. kb_setup cannot change it or any project selection; configure a project-mode server separately.")
        return configure(project, mode, folder, replace=replace, allow_separate_store=allow_separate_store, by=by)

    @server.tool(annotations=read, structured_output=False)
    async def kb_status(project: str | None = None, verify_runtime: bool = False) -> CallToolResult:
        """Validate the selected service. Omit project for fixed --kb servers. Verify runtime during onboarding/recovery, not every read."""
        return await asyncio.to_thread(invoke, binding_status, project, verify_runtime)

    @server.tool(annotations=write, structured_output=False)
    async def kb_setup(project: str, mode: str, folder: str | None = None, replace: bool = False,
                       allow_separate_store: bool = False, by: str | None = None) -> CallToolResult:
        """Project mode only: mode 'existing', 'create' or 'migrate'. Omit folder for a desktop folder picker (tell user first).

        Saves the choice for this exact project. replace=true, only when requested, changes the saved selection or
        replaces an unusable one. A git_note in the result is for the user: add its lines only if they agree.
        allow_separate_store=true explicitly accepts KB.parent as the evidence boundary when it differs from this
        project; it does not grant access to project sources. 'migrate' (with by = your name, after the user's
        consent) copies a Fist KB 0.3.x KB into a new sibling folder, checks that nothing was lost, selects it and
        leaves the old KB unchanged. Setup does not by itself activate the working-memory workflow.
        """
        return await asyncio.to_thread(invoke, configure_binding, project, mode, folder, replace,
                                       allow_separate_store, by)

    @server.tool(annotations=read, structured_output=False)
    async def kb_read(request: dict[str, Any] | None = None, project: str | None = None) -> CallToolResult:
        """Read the KB. {} orientation; {"ids": [...]} records (log/history on request); {"topic": T};
        {"query": Q, "topic"?, "scope"?}; {"kinds": [...], "status"?}; {"changes_since": REV}; {"request": ID}.
        Optional limit and budget. When complete is false, send {"continue": TOKEN} alone. Never fails for size."""
        return await asyncio.to_thread(invoke, operation, project, "read", request)

    @server.tool(annotations=update, structured_output=False)
    async def kb_write(project: Text = ABSENT, by: Text = ABSENT, do: Text = ABSENT, id: Text = ABSENT,
                       log: Text = ABSENT, step: Text = ABSENT, next: Text = ABSENT, stop: Text = ABSENT,
                       status: Text = ABSENT, current_task: Text = ABSENT, kind: Text = ABSENT,
                       title: Text = ABSENT, statement: Text = ABSENT, topics: Names = ABSENT,
                       related: Names = ABSENT, sources: Names = ABSENT, rules: Names = ABSENT,
                       basis: Names = ABSENT, quote: Text = ABSENT, evidence: Text = ABSENT,
                       limits: Text = ABSENT, action: Text = ABSENT, applicability: Text = ABSENT,
                       claimant: Text = ABSENT, origin_type: Text = ABSENT, origin_by: Text = ABSENT,
                       origin_at: Text = ABSENT, origin_channel: Text = ABSENT,
                       expect_revision: int | None = None, note: Text = ABSENT, request_id: Text = ABSENT,
                       preview: bool | None = None, request: dict[str, Any] | None = None) -> CallToolResult:
        """Write the KB. One job per call, plain values, only the arguments of that job, by = your name:
        do=log: id, log (a note).
        do=update: id, expect_revision, any of step, next, stop, status, current_task (none or a task ID), log.
        do=new: kind (observed_fact, inference, recommendation, assumption, owner_decision, open_question,
        source_claim, task), title, statement, that kind's fields, topics and related as "a, b", origin_type,
        origin_by, origin_at; for a new current task also current_task=new and expect_revision.
        expect_revision is the revision of the answer where you last read what you replace, or of your last update of it.
        Several records, lists or other fields of a record, supersession, sources, preview confirmation: request =
        {"changes": [...], "by": NAME, "expect_revision"?} alone (shapes: fist-kb skill). Read the echo; on outcome
        uncertain, check before any resend."""
        given = {name: value for name, value in locals().items() if name in WRITE_ARGUMENTS and value not in (None, ABSENT)}
        project = None if project == ABSENT else project
        if request is not None:
            if given:
                return invoke(refuse_mixed, sorted(given))
            given = request
        return await asyncio.to_thread(invoke, lambda: with_request(operation(project, "write", given)))

    return server


WRITE_ARGUMENTS = ("by", "do", "id", "log", "step", "next", "stop", "status", "current_task", "kind", "title", "statement", "topics",
                   "related", "sources", "rules", "basis", "quote", "evidence", "limits", "action", "applicability", "claimant",
                   "origin_type", "origin_by", "origin_at", "origin_channel", "expect_revision", "note", "request_id", "preview")


def refuse_mixed(names: list[str]) -> dict[str, Any]:
    raise ValueError(f"request stands alone: put {', '.join(names)} inside it, or leave request out. Nothing was written.")


def main(kb_root: str | Path | None = None) -> int:
    create_server(kb_root).run(transport="stdio")
    return 0
