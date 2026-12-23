"""Fist KB engine entry point (Seed KB v08): two model-facing operations and a few admin commands.

    fist-kb --kb KB read  '{"query": "supplier csv"}'
    fist-kb --kb KB write @request.json        (or - for stdin)
    fist-kb --kb KB admin validate|verify-tools|init|migrate-v07|recover|export
    fist-kb --kb KB admin viewer install|refresh|remove|status

The public CLI runs this module in a child process with FIST_KB_ROOT naming the KB folder. The result is always
one JSON object with "ok". Exit status: 0 when ok, 1 otherwise, 2 for a command-line usage error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import kb_migrate
from . import kb_read
from . import kb_store as store
from . import kb_write
from ..runtime import PackageIntegrityError, verify_package


def read(request: dict[str, Any] | None = None) -> dict[str, Any]:
    """kb_read: orientation with no keys; ids, topic, query, kinds/status, changes_since or request otherwise."""
    return kb_read.read(request)


def write(request: dict[str, Any]) -> dict[str, Any]:
    """kb_write: one call commits and echoes what was stored; preview and confirm are optional."""
    return kb_write.write(request)


def emit(value: Any, pretty: bool = False) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=2 if pretty else None,
                                separators=None if pretty else (",", ":")) + "\n")


def load_request(argument: str | None) -> Any:
    if argument is None or argument == "-":
        text = sys.stdin.read()
    elif argument.startswith("@"):
        text = Path(argument[1:]).read_text(encoding="utf-8")
    else:
        text = argument
    return store.strict_loads(text, "request") if text.strip() else {}


def admin(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "verify-tools":
        status = store.tool_status()
        try:
            package = verify_package()
        except PackageIntegrityError as exc:
            package = {"ok": False, "error": str(exc)}
        return {"ok": status["status"] == "ok", **status, "kb_root": str(store.KB_ROOT), "package": package}
    if args.command == "init":
        if store.CORE_PATH.exists():
            raise store.KBError("already_initialized", "core.json already exists", "This KB is initialized.")
        for path, data in store.initial_files(args.purpose or "", args.owner or "").items():
            path.write_bytes(data)
        return {"ok": True, "initialized": str(store.KB_ROOT), "binding_root": str(store.BINDING_ROOT),
                "tools": store.tool_status()["status"]}
    if args.command == "migrate-v07":
        if not args.source or not args.by:
            raise store.KBError("request_invalid", "migrate-v07 needs --from OLD_KNOWLEDGEBASE and --by NAME")
        return kb_migrate.migrate(args.source, args.by, args.purpose, args.dry_run)
    if args.command == "recover":
        if args.apply:
            with store.writing():
                return store.recover(apply=True)
        try:
            with store.writing(look_only=True):  # Not in the middle of someone's commit.
                return store.recover()
        except (store.KBError, AttributeError, TypeError) as exc:
            if getattr(exc, "code", "") in {"v07_kb_requires_migration", "write_locked", "file_in_use"}:
                raise  # An intact older layout, or a KB in use: not a state to recover.
            if not isinstance(exc, store.KBError):
                exc = store.KBError("invalid_state", "core.json must be an object")
            return {"ok": True, "staging_files": [path.name for path in store.staging_files()], "core_error": exc.payload(),
                    "next": "Inspection only; nothing was changed. core.json itself is damaged: the owner can restore the "
                            "whole KnowledgeBase folder from a backup."}
    if args.command == "viewer":
        from . import kb_viewer
        return kb_viewer.command(args.action)
    state = store.load_state()
    if args.command == "validate":
        result = store.validate_state(state)
        warnings = result["warnings"]
        report = {"ok": result["ok"], "revision": state.revision, "errors": result["errors"][:50],
                  "error_count": len(result["errors"]), "warnings": warnings[:50],
                  "warning_count": len(warnings), "tools": store.tool_status()["status"]}
        if args.deep:
            sources = report["sources"] = store.check_sources(state)
            report["ok"] = report["ok"] and not any(sources[key] for key in ("changed", "prepared_changed",
                                                                             "history_failed"))
            if missing := sources["unavailable"]:
                # First, so that a long list of record warnings cannot push it out of the report.
                warnings = [f"{len(missing)} registered original file(s) cannot be found, so their content can no "
                            f"longer be checked: {', '.join(missing[:10])}{', ...' if len(missing) > 10 else ''}",
                            *warnings]
            if unused := store.unused_evidence(state):
                warnings = [f"{len(unused)} prepared file(s) that no source uses any more hold the text of an earlier "
                            f"preparation; they can be deleted: {', '.join(unused[:10])}", *warnings]
            report.update(warnings=warnings[:50], warning_count=len(warnings))
        return report
    if args.command == "export":
        return {"ok": True, "core": state.core, "records": state.records, "journal": state.journal,
                "sources": state.sources}
    raise store.KBError("request_invalid", f"unknown admin command {args.command}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fist-kb", description="Fist KB (Seed KB v08 engine)")
    sub = parser.add_subparsers(dest="operation", required=True)
    for name in ("read", "write"):
        command = sub.add_parser(name)
        command.add_argument("request", nargs="?", help="JSON text, @file or - for stdin; read defaults to {}")
        command.add_argument("--pretty", action="store_true")
    admin_parser = sub.add_parser("admin", allow_abbrev=False)  # callers look for "--apply" and "--dry-run"
    admin_parser.add_argument("command", choices=["validate", "verify-tools", "init", "migrate-v07", "recover",
                                                       "export", "viewer"])
    admin_parser.add_argument("action", nargs="?", help="viewer: install, refresh, remove or status")
    admin_parser.add_argument("--from", dest="source")
    admin_parser.add_argument("--apply", action="store_true", help="recover: finish or undo an interrupted write")
    admin_parser.add_argument("--deep", action="store_true", help="validate: also re-hash registered file sources")
    admin_parser.add_argument("--dry-run", action="store_true", help="migrate-v07: build and check in memory, write nothing")
    admin_parser.add_argument("--by")
    admin_parser.add_argument("--purpose")
    admin_parser.add_argument("--owner")
    admin_parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.operation == "read":
            result = read(load_request(args.request) if args.request is not None else {})
        elif args.operation == "write":
            result = write(load_request(args.request))
        else:
            result = admin(args)
    except store.KBError as exc:
        result = {"ok": False, "error": exc.payload()}
    except OSError as exc:
        result = {"ok": False, "error": {"code": "io_error", "message": str(exc)}}
    emit(result, args.pretty)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
