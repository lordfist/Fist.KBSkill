"""Command-line entry point; each engine invocation has its own bound process."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from .runtime import configured_root


LOCK_WAIT = 10.0  # Seconds that a write waits for another one, so that parallel calls queue up.
PROJECT_COMMANDS = {"read", "write", "admin", "prepare", "guest"}


def project_root(value: str) -> Path:
    """The KB saved for a project by setup (.fist-kb.json); inherited FIST_KB_ROOT plays no part."""
    from .setup import read_binding
    project = Path(value).expanduser().absolute()
    root = read_binding(project)
    if root is None:
        raise ValueError(f"No KB is selected for {project}. Run `fist-kb setup {project} --mode create` "
                         "(or --mode existing --folder PATH) first.")
    return root


class WriteLocked(RuntimeError):
    code = "write_locked"


def _acquire(lock: Path) -> int:
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            return os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except (FileExistsError, PermissionError) as error:  # Windows denies access while the old lock is being deleted
            denied = isinstance(error, PermissionError)
            if denied and time.monotonic() >= deadline - LOCK_WAIT + 1.0 and not lock.exists():
                raise  # The folder takes no new file.
            if time.monotonic() >= deadline:
                if denied:
                    raise
                raise WriteLocked(f"Another write has held {lock} for more than {LOCK_WAIT:.0f} seconds. No write was "
                                  "started, so the same request can be sent again. If a stopped write left the lock, its "
                                  "PID is in the file: delete the file only when that process is gone.") from error
        time.sleep(0.05)


def _run_engine(command: list[str], env: dict[str, str], root, *, mutating: bool, stdin) -> int:
    """Serialize public writes; stale locks require explicit inspection."""
    lock = root / ".write.lock"
    payload = json.dumps({"pid": os.getpid(), "token": uuid.uuid4().hex},
                         separators=(",", ":")).encode("utf-8")
    if mutating:
        descriptor = _acquire(lock)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
        except OSError as error:
            raise RuntimeError(f"Could not initialize write lock {lock}; inspect any remaining lock. "
                               "No engine write was started.") from error
    returncode = 2
    cleanup_failed = False
    try:
        returncode = subprocess.run(command, env=env, stdin=stdin, check=False).returncode
    finally:
        if mutating:
            try:
                if lock.read_bytes() != payload:
                    raise OSError("Lock contents changed; refusing to remove a lock not owned by this call")
                lock.unlink()
            except OSError as error:
                cleanup_failed = True
                # Preserve the engine's JSON and outcome rather than printing a second JSON object.
                print(f"Write-lock cleanup failed: {error}. Inspect KB state and {lock}; "
                      "a write may already have completed. No retry or repair was attempted.", file=sys.stderr)
    return 2 if cleanup_failed else returncode


def _mutating(module: str, rest: list[str]) -> bool:
    """Writes, preparation, initialization and a real migration change files in the selected KB folder."""
    if any(flag in rest for flag in ("-h", "--help")) or not rest:
        return False
    if module == "prepare":
        return rest[0] == "prepare"
    if module != "kb":
        return False
    if rest[0] == "write":
        return True
    return (rest[0] == "admin" and len(rest) > 1 and (
        (rest[1] in {"init", "migrate-v07"} and "--dry-run" not in rest) or (rest[1] == "recover" and "--apply" in rest)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fist-kb", allow_abbrev=False,
        description="Local, typed knowledge records with one read and one write operation. No agent role is installed.")
    parser.add_argument("--kb", help="Exact KnowledgeBase data directory (or set FIST_KB_ROOT)")
    parser.add_argument("--project", help="Project directory whose saved KB selection (.fist-kb.json) to use for "
                        "read, write, admin, prepare or guest; ignores FIST_KB_ROOT")
    parser.add_argument("--project-mode", action="store_true", help="MCP uses saved per-project selections, ignoring FIST_KB_ROOT")
    parser.add_argument("--version", action="store_true", help="Show the installed package version")
    parser.add_argument("command", nargs="?",
                        help="init, mcp, setup, setup-status, session-context, read, write, admin, prepare or guest")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.version:
        from . import __version__
        print(__version__)
        return 0
    if args.command is None:
        parser.print_help()
        return 0
    try:
        if args.project is not None:
            if args.kb:
                raise ValueError("Choose --project or --kb, not both.")
            if args.command not in PROJECT_COMMANDS:
                raise ValueError("--project selects the KB for read, write, admin, prepare and guest. "
                                 "setup, setup-status and session-context take the project as their own argument; "
                                 "the MCP server uses --project-mode.")
        if args.command == "init":
            subparser = argparse.ArgumentParser(prog="fist-kb init", allow_abbrev=False)
            subparser.add_argument("project_dir")
            subparser.add_argument("--purpose", default="", help="What this KB is for (can be set later)")
            subparser.add_argument("--owner", default="", help="Who owns this KB (can be set later)")
            initial = subparser.parse_args(args.arguments)
            from .initialize import initialize
            result = initialize(initial.project_dir, purpose=initial.purpose, owner=initial.owner)
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0
        if args.command == "mcp":
            if args.arguments:
                raise ValueError("mcp accepts no additional arguments; select the data root with --kb")
            from .mcp_server import main as serve
            if args.project_mode and args.kb:
                raise ValueError("Choose --project-mode or --kb, not both.")
            selected = None if args.project_mode else args.kb or os.environ.get("FIST_KB_ROOT")
            result = serve(configured_root(selected) if selected else None)
            return result if isinstance(result, int) else 0
        if args.command in {"setup", "setup-status"}:
            subparser = argparse.ArgumentParser(prog="fist-kb " + args.command, allow_abbrev=False)
            subparser.add_argument("project")
            if args.command == "setup":
                subparser.add_argument("--mode", choices=["existing", "create", "migrate"], required=True)
                subparser.add_argument("--folder")
                subparser.add_argument("--replace", action="store_true",
                                       help="Change the saved selection, or replace one that is damaged or belongs to "
                                            "another folder (the old file is kept as a copy); no KB is deleted")
                subparser.add_argument("--allow-separate-store", action="store_true",
                                       help="Accept KB.parent as a separate evidence boundary from this project")
                subparser.add_argument("--by", help="migrate: the name recorded as the migration's writer")
            options = subparser.parse_args(args.arguments)
            from .setup import configure, status
            value = status(options.project) if args.command == "setup-status" else configure(
                options.project, options.mode, options.folder, replace=options.replace,
                allow_separate_store=options.allow_separate_store, by=options.by)
            print(json.dumps(value, ensure_ascii=False))
            return 0 if value.get("ok", False) else 2
        if args.command == "session-context":
            subparser = argparse.ArgumentParser(prog="fist-kb session-context", allow_abbrev=False,
                description="Print the selected project's KB orientation as plain text for a host session-start hook.")
            subparser.add_argument("--project", help="Project directory (default: CLAUDE_PROJECT_DIR, then the working directory)")
            options = subparser.parse_args(args.arguments)
            from .session_context import hook_project, session_context
            try:
                text = session_context(hook_project(options.project))
            except (OSError, ValueError, RuntimeError) as error:
                # A session-start hook must not disturb the session: add no context, explain on stderr.
                print(f"Fist KB session context unavailable: {error}", file=sys.stderr)
                return 0
            if text:
                print(text)
            return 0
        root = project_root(args.project) if args.project is not None else configured_root(args.kb)
        if not root.is_dir():
            raise ValueError(f"KnowledgeBase directory does not exist: {root}")
        module, rest = "kb", [args.command, *args.arguments]
        if args.command == "prepare":
            module, rest = "prepare", args.arguments
            if rest and rest[0] not in {"inspect", "prepare", "verify", "-h", "--help"}:
                rest = ["prepare", *rest]
        elif args.command == "guest":
            module, rest = "guest", args.arguments
        elif args.command not in {"read", "write", "admin"}:
            raise ValueError(f"Unknown command {args.command!r}. Use read, write, admin, prepare or guest with --kb; "
                             "see fist-kb --help.")
        env = {**os.environ, "FIST_KB_ROOT": str(root), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
        # read and write may take their request from stdin ("-"); other commands get no input.
        stdin = None if module == "kb" and rest[0] in {"read", "write"} else subprocess.DEVNULL
        # -P keeps the caller's working directory off sys.path, so project files cannot shadow imports.
        return _run_engine([sys.executable, "-X", "utf8", "-B", "-P", "-m", f"fist_kb._engine.{module}", *rest],
                           env, root, mutating=_mutating(module, rest), stdin=stdin)
    except (OSError, ValueError, RuntimeError) as error:
        code = getattr(error, "code", None) or ("initialization_failed" if args.command == "init" else "invocation_failed")
        value = {"ok": False, "error": {"code": code, "message": str(error)}}
        if isinstance(error, WriteLocked):
            value["outcome"] = "not_written"
        print(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
