"""Install Fist KB into one project, without a global plugin.

    python scripts/install_project.py PROJECT [options]

Standard library only (Python 3.11+); install.sh and install.ps1 find or prepare such a Python first.
Everything the installer owns lives in PROJECT/.fist-kb/, plus the two skills in .claude/skills/ and
.agents/skills/ and its entries in the hosts' project settings. Nothing is written to the user's home folder.

By default agents use the KB through the project-local command line (sh .fist-kb/fist-kb or
.fist-kb\\fist-kb.cmd), which needs no packages, virtual environment or network. --with-mcp adds the MCP
server in a private virtual environment (needs uv or pip, and network once).

Re-running installs the current version and changes only what differs. --uninstall removes only what the
installer owns; the KnowledgeBase folder and .fist-kb.json (the project's KB selection) are never touched.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid

if sys.version_info < (3, 11):
    raise SystemExit("Fist KB needs Python 3.11 or newer.")

SOURCE = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(SOURCE / "src"))
from fist_kb.git_privacy import GitPrivacy

HOME = ".fist-kb"
SKILLS = {"fist-kb": "fist-kb", "setup": "fist-kb-setup"}  # source folder -> installed skill name
DOCS = ("USAGE.md", "EVIDENCE.md", "INTEGRATIONS.md")
HOOK_MATCHER = "startup|resume|clear|compact"
HOOK_STATUS = "Loading Fist KB core"
TOML_BEGIN = "# >>> fist-kb: managed by the Fist KB installer; re-run it to change, --uninstall to remove"
TOML_END = "# <<< fist-kb"
# Claude Code permission rules. Requests travel as files in .fist-kb/requests/ rather than JSON in the command:
# JSON braces and quotes in a command can make Claude Code ask even where an allow rule matches (for example
# under permissions.blockReadsOutsideWorkingDirectories). "/..." anchors to the project (primary working dir).
READ_PERMISSIONS = ["Bash(sh .fist-kb/fist-kb read:*)", "Bash(sh .fist-kb/fist-kb setup-status:*)",
                    "Edit(/.fist-kb/requests/**)"]
WRITE_PERMISSIONS = ["Bash(sh .fist-kb/fist-kb write:*)"]
MCP_READ_PERMISSIONS = ["mcp__fist-kb__kb_read", "mcp__fist-kb__kb_status"]
MCP_WRITE_PERMISSIONS = ["mcp__fist-kb__kb_write"]
ALL_PERMISSIONS = READ_PERMISSIONS + WRITE_PERMISSIONS + MCP_READ_PERMISSIONS + MCP_WRITE_PERMISSIONS

RUN_PY = '''"""Fist KB project-local entry point, written by the Fist KB installer. Do not edit; re-run the installer.

Runs the package copied next to this file. KB commands get this project's saved selection (--project), so
callers never pass a KB path; setup, setup-status and session-context default to this project.
"""
import os
import sys

if sys.version_info < (3, 11):
    sys.exit("Fist KB needs Python 3.11 or newer. Set FIST_KB_PYTHON to one.")
HOME = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HOME)
sys.dont_write_bytecode = True
# Engine commands run in child processes of this interpreter; they find the package through PYTHONPATH.
os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [HOME, os.environ.get("PYTHONPATH")]))
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["FIST_KB_PLUGIN_ROOT"] = HOME
for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(encoding="utf-8")

from fist_kb.cli import main  # noqa: E402

args = sys.argv[1:]
command = args[0] if args else None
if command in {"read", "write", "admin", "prepare", "guest"}:
    args = ["--project", PROJECT, *args]
elif command in {"setup", "setup-status"}:
    if len(args) == 1 or args[1].startswith("-"):
        args.insert(1, PROJECT)
    # Setup takes absolute folders; on the command line a relative one means relative to here.
    for index, value in enumerate(args):
        if value == "--folder" and index + 1 < len(args):
            args[index + 1] = os.path.abspath(args[index + 1])
        elif value.startswith("--folder="):
            args[index] = "--folder=" + os.path.abspath(value.split("=", 1)[1])
elif command == "session-context" and "--project" not in args:
    args.append("--project")
    args.append(PROJECT)
elif command == "mcp":
    args = ["--project-mode", *args]
try:
    code = main(args)
finally:
    # A request passed as @.fist-kb/requests/NAME.json is used once: remove it after the command has run.
    requests = os.path.normcase(os.path.join(HOME, "requests"))
    for value in args:
        path = os.path.abspath(value[1:]) if value.startswith("@") else ""
        if path.endswith(".json") and os.path.normcase(os.path.dirname(path)) == requests:
            try:
                os.remove(path)
            except OSError:
                pass
sys.exit(code)
'''

WRAPPER_SH = '''#!/bin/sh
# Fist KB project-local command line, written by the Fist KB installer. Do not edit; re-run the installer.
# Usage: sh .fist-kb/fist-kb read|write|setup|setup-status|admin|prepare|guest|session-context [...]
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
for python in "${FIST_KB_PYTHON:-}" "$(cat "$here/python-path" 2>/dev/null)" python3 python; do
    [ -n "$python" ] || continue
    if "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then
        exec "$python" "$here/run.py" "$@"
    fi
done
if py -3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then
    exec py -3 "$here/run.py" "$@"
fi
echo "Fist KB needs Python 3.11 or newer. Install it, or set FIST_KB_PYTHON to its path." >&2
exit 1
'''

WRAPPER_CMD = '''@echo off
rem Fist KB project-local command line, written by the Fist KB installer. Do not edit; re-run the installer.
rem Usage: .fist-kb\\fist-kb.cmd read^|write^|setup^|setup-status^|admin^|prepare^|guest^|session-context [...]
setlocal
set "FIST_KB_RUN=%~dp0run.py"
set "FIST_KB_PY=%FIST_KB_PYTHON%"
if not defined FIST_KB_PY if exist "%~dp0python-path" set /p FIST_KB_PY=<"%~dp0python-path"
if defined FIST_KB_PY if exist "%FIST_KB_PY%" goto run
rem cmd reads python-path in the console code page, which garbles a non-ASCII path. The installer's private Python
rem is also recorded relative to this folder, in ASCII.
set "FIST_KB_PY="
if exist "%~dp0python\\.fist-kb-interpreter" set /p FIST_KB_PY=<"%~dp0python\\.fist-kb-interpreter"
if defined FIST_KB_PY set "FIST_KB_PY=%~dp0python\\%FIST_KB_PY%"
if defined FIST_KB_PY if exist "%FIST_KB_PY%" goto run
where py >nul 2>nul
if not errorlevel 1 (
    py -3 "%FIST_KB_RUN%" %*
    exit /b
)
python "%FIST_KB_RUN%" %*
exit /b
:run
"%FIST_KB_PY%" "%FIST_KB_RUN%" %*
exit /b
'''.replace("\n", "\r\n")

GITIGNORE = """# Machine-local parts of the Fist KB project install.
python/
venv/
bin/
backup/
requests/
python-path
"""

CLI_LEAD = """
> **In this project Fist KB is installed for the command line, not as MCP tools.** Run the commands below from
> the project root. Wherever this skill or its references name a tool, run the matching command; requests are
> the same JSON objects. The project is filled in automatically, so leave out `project`."""
MCP_LEAD = """
> **In this project Fist KB is installed locally, with MCP tools.** Use the tools as this skill describes. If
> they are not available in this session, run the matching command below from the project root instead;
> requests are the same JSON objects, and the project is filled in automatically, so leave out `project`."""
PREAMBLE = """
>
> | Tool | Command |
> | --- | --- |
> | `kb_status(project, verify_runtime=true)` | `sh .fist-kb/fist-kb setup-status`; to verify the runtime, also `sh .fist-kb/fist-kb admin verify-tools` |
> | `kb_setup(project, mode, folder, replace?, allow_separate_store?, by?)` | `sh .fist-kb/fist-kb setup --mode create\\|existing\\|migrate --folder DIR [--replace] [--allow-separate-store] [--by NAME]` |
"""
# How requests travel differs by host. Claude Code asks for approval when JSON appears in a Bash command, so its
# skill writes request files. Codex matches its prefix rule on a single-quoted JSON argument, but creating a file
# asks for approval every time when its sandbox cannot start (as on Ubuntu with restricted user namespaces).
REQUEST_FILE = """`.fist-kb/requests/NAME.json` (a short name not used before in this session), then run the command with
> `@.fist-kb/requests/NAME.json`; the command deletes that file after it has run."""
REQUESTS = {
    ".claude/skills": """> | `kb_read(request)` | `sh .fist-kb/fist-kb read @.fist-kb/requests/NAME.json`; for the orientation (`{}`) just `sh .fist-kb/fist-kb read` |
> | `kb_write(request)` | `sh .fist-kb/fist-kb write @.fist-kb/requests/NAME.json` |
>
> Pass request JSON in a file, never in the command itself. Write the request with your file tool to a new file
> """ + REQUEST_FILE + """ JSON in the command line (a
> heredoc, a pipe or a quoted argument) can make the host ask for approval even where the project allows the
> command. In Windows PowerShell or cmd use `.fist-kb\\fist-kb.cmd` in place of `sh .fist-kb/fist-kb`.""",
    ".agents/skills": """> | `kb_read(request)` | `sh .fist-kb/fist-kb read 'REQUEST'`; for the orientation (`{}`) just `sh .fist-kb/fist-kb read` |
> | `kb_write(request)` | `sh .fist-kb/fist-kb write 'REQUEST'` |
>
> Pass the request JSON as one argument in single quotes, on one line, for example
> `sh .fist-kb/fist-kb read '{"ids":["DEC-0001"]}'`. Write every apostrophe inside the JSON as `\\u0027` (for
> example `"don\\u0027t"`), so the argument never needs shell escaping. Do not use a heredoc, a pipe or a request
> file here: the command as shown runs without a prompt, while writing a file can ask the user for approval
> every time. In Windows PowerShell or cmd, which change quotes in arguments, use `.fist-kb\\fist-kb.cmd` in place
> of `sh .fist-kb/fist-kb` and pass the request as a file instead: write it with your file tool to a new file
> """ + REQUEST_FILE,
}
PREAMBLE_TAIL = """ There is no
> folder picker here: ask the user for the folder and pass `--folder`. Each command prints one JSON result; a
> non-zero exit code means it was refused or failed, and the JSON says why.
>
> Run each command as a shell call of its own that starts with `sh .fist-kb/fist-kb`: no `cd ... &&` before it,
> and nothing after it with `;`, `&&`, `||` or `|`, not even `echo $?`. The project's permission rules allow only
> a command that starts that way and holds nothing else, so a chained command makes the user approve it again.
> Read the outcome from the printed JSON, and run any other check as a separate call.
"""


class InstallError(Exception):
    pass


def project_dir(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise InstallError(f"The project must be an existing directory: {path}")
    if path == SOURCE or path.is_relative_to(SOURCE / "src"):
        raise InstallError("Choose a project outside the Fist KB source checkout.")
    return path


def version() -> str:
    return tomllib.loads((SOURCE / "pyproject.toml").read_text("utf-8"))["project"]["version"]


def dependencies() -> list[str]:
    return tomllib.loads((SOURCE / "pyproject.toml").read_text("utf-8"))["project"]["dependencies"]


def installed_skill(text: str, name: str, mcp: bool, folder: str) -> str:
    """The packaged skill for command-line use: renamed, host's CLI preamble after its frontmatter, links re-pointed."""
    if not text.startswith("---\n"):
        raise InstallError(f"Skill {name} has no frontmatter.")
    end = text.index("\n---\n", 4) + 5
    front, body = text[:end], text[end:]
    front = re.sub(r"^name: .*$", f"name: {name}", front, count=1, flags=re.MULTILINE)
    for source, target in SKILLS.items():
        body = body.replace(f"](../{source}/SKILL.md", f"](../{target}/SKILL.md")
    body = body.replace("](../../docs/", f"](../../../{HOME}/docs/")
    return front + (MCP_LEAD if mcp else CLI_LEAD) + PREAMBLE + REQUESTS[folder] + PREAMBLE_TAIL + body


def tree(source: Path) -> dict[str, bytes]:
    return {path.relative_to(source).as_posix(): path.read_bytes() for path in sorted(source.rglob("*"))
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"}


class Plan:
    """Preflight every affected file before publishing the first change."""
    def __init__(self, project: Path, dry_run: bool):
        self.project, self.dry_run = project, dry_run
        self.changes = []
        self.pending = {}
        self.state_path = project / HOME / "install.json"
        self.guard(self.state_path)
        self.state = load_json(self.state_path)
        if self.state_path.exists() and self.state.get("format") != 2:
            raise InstallError("Unrecognized project install receipt. Preserve or move the old installation first.")
        self.previous = self.state.get("files", {})
        self.created_dirs = set(self.state.get("directories", []))
        self.owned = {}
        self.git = GitPrivacy(project)
        self.created_settings = set(self.state.get("created_settings", []))
        self.stamp = uuid.uuid4().hex

    def guard(self, path: Path) -> None:
        if not path.is_relative_to(self.project) or ".." in path.parts:
            raise InstallError(f"Outside the project: {path}")
        for item in (path, *path.parents):
            if item == self.project:
                return
            if item.is_symlink() or item.resolve() != item:
                raise InstallError(f"Refusing a linked project path: {item}")
            if item != path and item.exists() and not item.is_dir():
                raise InstallError(f"Expected a directory: {item}")

    def schedule(self, path: Path, data: bytes | None, *, user_file=False, executable=False) -> None:
        self.guard(path)
        if path.exists() and not path.is_file():
            raise InstallError(f"Expected a regular file: {path}")
        old = path.read_bytes() if path.exists() else None
        if data == old:
            return
        if user_file and data and self.git.tracked(path):
            new_lines = set(data.splitlines()) - set((old or b"").splitlines())
            for value in (str(self.project), str(sys.executable)):
                # JSON and TOML escape Windows separators.
                spellings = (value.encode(), json.dumps(value)[1:-1].encode())
                if any(p in line for line in new_lines for p in spellings):
                    raise InstallError(f"Refusing to add a machine path to tracked {path.name}. "
                                       "Use the marketplace plugin or disable this host integration.")
        name = path.relative_to(self.project).as_posix()
        if data is not None:
            for parent in path.parents:
                if parent == self.project or parent.exists():
                    break
                self.created_dirs.add(parent.relative_to(self.project).as_posix())
        self.pending[path] = (old, data, user_file, executable)
        action = "remove" if data is None else ("create" if old is None else "update")
        self.changes.append({"action": action, "path": name})

    def payload(self, path: Path, data: bytes, *, executable=False) -> None:
        self.guard(path)
        name = path.relative_to(self.project).as_posix()
        if path.exists():
            if not path.is_file() or self.previous.get(name) != file_hash(path.read_bytes()):
                raise InstallError(f"Preserved an unowned or edited file: {name}. "
                                   "Move it aside or keep the existing installation.")
        self.owned[name] = file_hash(data)
        self.schedule(path, data, executable=executable)

    def settings_file(self, path: Path, data: bytes | None) -> None:
        name = path.relative_to(self.project).as_posix()
        if not path.exists() and data:
            self.created_settings.add(name)
        generated = name in self.created_settings
        self.schedule(path, data, user_file=True)
        if path in self.pending and generated:
            old, new, _, executable = self.pending[path]
            self.pending[path] = (old, new, False, executable)
        if data is None:
            self.created_settings.discard(name)

    def obsolete_files(self) -> None:
        for name, old_hash in self.previous.items():
            if name in self.owned:
                continue
            path = self.project / name
            self.guard(path)
            managed = ((path.is_relative_to(self.project / HOME) and path != self.state_path)
                       or any(path == self.project / folder / skill / "SKILL.md"
                              for folder in (".claude/skills", ".agents/skills") for skill in SKILLS.values()))
            if not managed:
                raise InstallError("Unexpected path in the installer receipt.")
            if path.is_file() and file_hash(path.read_bytes()) == old_hash:
                self.schedule(path, None)
            elif path.exists():
                self.changes.append({"action": "keep", "path": name, "detail": "locally modified"})

    def apply(self, verify=None) -> None:
        if self.dry_run:
            return
        applied = []
        try:
            for path, (old, data, backup, executable) in self.pending.items():
                self.guard(path)
                if (path.read_bytes() if path.exists() else None) != old:
                    raise InstallError(f"File changed during installation: {path}")
                if backup and old is not None:
                    dest = self.project / HOME / "backup" / self.stamp / path.relative_to(self.project)
                    self.guard(dest)
                    atomic_file(dest, old)
                mode = path.stat().st_mode if path.exists() else None
                if data is None:
                    path.unlink()
                else:
                    atomic_file(path, data, 0o755 if executable else mode)
                applied.append((path, old, mode, data))
            if verify is not None:
                verify()
        except BaseException:
            for path, old, mode, written in reversed(applied):
                if (path.read_bytes() if path.exists() else None) == written:
                    if old is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_file(path, old, mode)
            raise
        for name in sorted(self.created_dirs, key=lambda n: len(Path(n).parts), reverse=True):
            directory = self.project / name
            self.guard(directory)
            if (Path(name).parts[0] in (HOME, ".claude", ".agents", ".codex")
                    and directory.is_dir() and not any(directory.iterdir())):
                directory.rmdir()



def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_file(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            if mode is not None:
                temp.chmod(mode)
            os.replace(temp, path)
        finally:
            handle.close()
            temp.unlink(missing_ok=True)


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise InstallError(f"{path} is not valid JSON ({error}); fix it first, nothing was changed.") from error
    if not isinstance(value, dict):
        raise InstallError(f"{path} does not hold a JSON object; nothing was changed.")
    return value


def dump_json(value: dict) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def change_hook(settings: dict, previous: dict | None, desired: dict | None) -> dict | None:
    if not previous and not desired:
        return None
    hooks = settings.get("hooks", {})
    groups = hooks.get("SessionStart", [])
    if not isinstance(groups, list):
        raise InstallError("SessionStart must be a list.")
    # An added hook in the same group still belongs to the user.
    if previous:
        for index, group in enumerate(groups):
            if group.get("matcher") == previous["matcher"] and previous["hooks"][0] in group.get("hooks", []):
                group["hooks"].remove(previous["hooks"][0])
                if not group["hooks"]:
                    groups.pop(index)
                break
        else:
            if desired and any(owned_hook(h) for g in groups for h in g.get("hooks", [])):
                raise InstallError("A managed SessionStart hook was edited. Review the existing hook first.")
    if desired and any(owned_hook(h) for g in groups for h in g.get("hooks", [])):
        raise InstallError("An unmanaged Fist KB hook already exists. Review it before installing.")
    if desired:
        groups.append(desired)
    if groups:
        settings.setdefault("hooks", {})["SessionStart"] = groups
    elif "hooks" in settings:
        hooks.pop("SessionStart", None)
        if not hooks:
            settings.pop("hooks")
    return desired


def owned_hook(hook: dict) -> bool:
    return HOME in json.dumps(hook) and "run.py" in json.dumps(hook)


def update_json(plan: Plan, path: Path, transform) -> None:
    plan.guard(path)
    settings = load_json(path)
    original = dump_json(settings)
    transform(settings)
    if dump_json(settings) != original:
        generated = path.relative_to(plan.project).as_posix() in plan.created_settings
        plan.settings_file(path, dump_json(settings) if settings or not generated else None)


def host_settings(plan: Plan, options, python: Path, mcp_python: Path | None) -> dict:
    project = plan.project
    run_py = project / HOME / "run.py"
    previous = plan.state.get("settings", {})
    managed = {}
    argv = [str(python), str(run_py), "session-context"]
    for host, filename in (("claude", ".claude/settings.local.json"), ("codex", ".codex/hooks.json")):
        enabled = options is not None and getattr(options, host)
        command = {"command": argv[0], "args": argv[1:]} if host == "claude" else {"command": command_line(argv)}
        desired = {"matcher": HOOK_MATCHER, "hooks": [{"type": "command", **command, "timeout": 30,
                   "statusMessage": HOOK_STATUS}]} if enabled and options.hook else None

        def update(settings):
            managed[host] = change_hook(settings, previous.get(host), desired)
            if host == "claude":
                permissions = settings.get("permissions", {})
                rules = [r for r in permissions.get("allow", []) if r not in previous.get("permissions", [])]
                wanted = wanted_permissions(options) if enabled else []
                managed["permissions"] = [r for r in wanted if r not in rules]
                if not wanted and not previous.get("permissions"):
                    return
                rules.extend(managed["permissions"])
                if rules:
                    settings.setdefault("permissions", {})["allow"] = rules
                elif "permissions" in settings:
                    permissions.pop("allow", None)
                    if not permissions:
                        settings.pop("permissions")
        update_json(plan, project / filename, update)

    def mcp(settings):
        servers = settings.get("mcpServers", {})
        existing = servers.get("fist-kb")
        desired = {"command": str(mcp_python), "args": [str(run_py), "mcp"]} if mcp_python and options.claude else None
        if not desired and not previous.get("mcp"):
            return
        if existing and existing == previous.get("mcp"):
            del servers["fist-kb"]
        elif existing and desired:
            raise InstallError("This project's .mcp.json already defines a different 'fist-kb' server.")
        if desired:
            servers["fist-kb"] = desired
            managed["mcp"] = desired
        if servers:
            settings["mcpServers"] = servers
        else:
            settings.pop("mcpServers", None)
    update_json(plan, project / ".mcp.json", mcp)

    config = project / ".codex/config.toml"
    plan.guard(config)
    original = config.read_bytes().decode("utf-8") if config.exists() else ""
    text = original
    old_block = previous.get("toml")
    if old_block and text.count(old_block) == 1:
        text = text.replace(old_block, "", 1)
    if TOML_BEGIN in text or TOML_END in text:
        if options and options.codex and mcp_python:
            raise InstallError("Preserved an edited or unowned Fist KB block in .codex/config.toml.")
    if options and options.codex and mcp_python:
        if "fist-kb" in tomllib.loads(text).get("mcp_servers", {}):
            raise InstallError("This project's .codex/config.toml already defines a different 'fist-kb' server.")
        newline = "\r\n" if "\r\n" in text else "\n"
        block = (("" if not text or text.endswith("\n") else newline) + newline
                 + newline.join([TOML_BEGIN, "[mcp_servers.fist-kb]",
                                 f"command = {json.dumps(str(mcp_python), ensure_ascii=False)}",
                                 f"args = [{json.dumps(str(run_py), ensure_ascii=False)}, \"mcp\"]", TOML_END, ""]))
        managed["toml"] = block
        text += block
    tomllib.loads(text)
    if text != original:
        generated = config.relative_to(project).as_posix() in plan.created_settings
        plan.settings_file(config, text.encode() if text or not generated else None)
    return managed


def wanted_permissions(options) -> list[str]:
    rules = READ_PERMISSIONS + (MCP_READ_PERMISSIONS if options.with_mcp else [])
    if options.allow_writes:
        rules += WRITE_PERMISSIONS + (MCP_WRITE_PERMISSIONS if options.with_mcp else [])
    return rules


def command_line(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def create_venv(project: Path, dry_run: bool) -> Path:
    venv = project / HOME / "venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if dry_run or python.is_file():
        return python
    uv = shutil.which("uv")
    errors = []
    if uv:
        # A temporary uv cache keeps downloads out of the user's home folder.
        with tempfile.TemporaryDirectory(prefix="fist-kb-uv-") as cache:
            env = {**os.environ, "UV_CACHE_DIR": cache, "UV_LINK_MODE": "copy"}
            try:
                subprocess.run([uv, "venv", "--quiet", "--python",
                                sys.executable, str(venv)], check=True, env=env)
                subprocess.run([uv, "pip", "install", "--quiet", "--python", str(python), *dependencies()],
                               check=True, env=env)
                return python
            except subprocess.CalledProcessError as error:
                errors.append(f"uv: {error}")
                shutil.rmtree(venv, ignore_errors=True)
    for copies in ([], ["--copies"]):
        try:
            subprocess.run([sys.executable, "-m", "venv", *copies, str(venv)], check=True, capture_output=True)
            subprocess.run([str(python), "-m", "pip", "install", "--quiet", "--no-cache-dir", *dependencies()],
                           check=True)
            return python
        except subprocess.CalledProcessError as error:
            errors.append(f"venv{' --copies' if copies else ''}: {(error.stderr or b'').decode(errors='replace')[-300:]}")
            shutil.rmtree(venv, ignore_errors=True)
    raise InstallError("Could not prepare the MCP environment (install uv, or a Python with venv and pip): "
                       + "; ".join(errors))


def verify_copy(project: Path) -> None:
    check = ("import json, sys; sys.path.insert(0, sys.argv[1]); from fist_kb.runtime import verify_package; "
             "result = verify_package(); print(json.dumps(result)); sys.exit(0 if result['ok'] else 1)")
    completed = subprocess.run([sys.executable, "-I", "-B", "-c", check, str(project / HOME)],
                               capture_output=True, encoding="utf-8")
    if completed.returncode != 0:
        raise InstallError(f"The copied package failed its integrity check: {completed.stdout or completed.stderr}")


def plan_install(plan: Plan, options) -> tuple[bool, bool]:
    project = plan.project
    home = project / HOME
    python = Path(sys.executable)
    for folder, files in ((home / "fist_kb", tree(SOURCE / "src/fist_kb")),
                          (home / "docs", {name: (SOURCE / "docs" / name).read_bytes() for name in DOCS})):
        for name, data in files.items():
            plan.payload(folder / name, data)
    for name, data in (("run.py", RUN_PY), ("fist-kb", WRAPPER_SH), ("fist-kb.cmd", WRAPPER_CMD),
                       (".gitignore", GITIGNORE), ("python-path", str(python) + "\n")):
        plan.payload(home / name, data.encode(), executable=name == "fist-kb")
    for host, folder in (("claude", ".claude/skills"), ("codex", ".agents/skills")):
        if getattr(options, host):
            for src, name in SKILLS.items():
                text = installed_skill((SOURCE / "skills" / src / "SKILL.md").read_text("utf-8"),
                                       name, options.with_mcp, folder)
                plan.payload(project / folder / name / "SKILL.md", text.encode())
    plan.obsolete_files()
    venv = home / "venv"
    plan.guard(venv)
    marker = venv / ".fist-kb-runtime"
    if options.with_mcp and venv.exists() and not (marker.is_file() and marker.read_bytes() == b"Fist KB MCP v1\n"):
        raise InstallError("Preserved an existing unowned .fist-kb/venv. Move it before enabling MCP.")
    if options.with_mcp:
        mcp_python = create_venv(project, True)
        if venv.exists() and not mcp_python.is_file():
            raise InstallError("Incomplete MCP environment. Move it aside before reinstalling.")
    else:
        mcp_python = None
    managed = host_settings(plan, options, python, mcp_python)
    shared = getattr(options, "share_kb", None)
    if shared is None:
        shared = plan.state.get("options", {}).get("share_kb", False)
    state = {"format": 2, "version": version(), "files": plan.owned, "settings": managed,
             "created_settings": sorted(plan.created_settings), "directories": sorted(plan.created_dirs),
             "options": {"claude": options.claude, "codex": options.codex, "hook": options.hook,
                         "with_mcp": options.with_mcp, "allow_writes": options.allow_writes, "share_kb": shared}}
    plan.schedule(plan.state_path, dump_json(state))
    return options.with_mcp, shared


def private_paths(plan: Plan, shared: bool):
    project = plan.project
    from fist_kb.setup import read_binding
    selected = read_binding(project) or project / "KnowledgeBase"
    store_git = GitPrivacy(selected.parent)
    store_git.protect_store(selected, shared=shared, preview=True)
    for name in (HOME, ".fist-kb.json"):
        if plan.git.tracked(project / name):
            raise InstallError(f"{name} is already tracked. Keep the local installation and its selection private.")
    for name in (HOME, ".fist-kb.json", ".claude/settings.local.json", ".codex/hooks.json", ".codex/config.toml",
                 ".mcp.json"):
        path = project / name
        if name in (HOME, ".fist-kb.json") or path in plan.pending:
            plan.git.update(path, directory=name == HOME, preview=plan.dry_run)
            if not plan.dry_run and not plan.git.tracked(path):
                plan.git.require_ignored(path / "install.json" if name == HOME else path)
    if not shared:
        store_git.protect_store(selected, shared=False, preview=plan.dry_run)
    return selected, store_git


@contextmanager
def installation_lock(project: Path, dry_run: bool):
    if dry_run:
        yield
        return
    lock = project / ".fist-kb-install.lock"
    try:
        handle = lock.open("xb")
    except FileExistsError as error:
        raise InstallError("Another installation is active or left a lock. Check it before retrying.") from error
    try:
        with handle:
            handle.write(str(os.getpid()).encode())
            yield
    finally:
        lock.unlink(missing_ok=True)


def install(project: Path, options: argparse.Namespace) -> Plan:
    with installation_lock(project, options.dry_run):
        plan = Plan(project, options.dry_run)
        needs_mcp, shared = plan_install(plan, options)
        selected, store_git = private_paths(plan, shared)
        if not plan.dry_run and needs_mcp:
            env_python = create_venv(project, False)
            if env_python.is_file():
                atomic_file(project / HOME / "venv" / ".fist-kb-runtime", b"Fist KB MCP v1\n")
        def verify():
            verify_copy(project)
            if shared:
                store_git.protect_store(selected, shared=True)
        plan.apply(verify)
        return plan


def uninstall(project: Path, options: argparse.Namespace) -> Plan:
    with installation_lock(project, options.dry_run):
        plan = Plan(project, options.dry_run)
        if not plan.state:
            return plan
        plan.obsolete_files()
        host_settings(plan, None, Path(sys.executable), None)
        plan.schedule(plan.state_path, None)
        plan.apply()
        return plan


def enable_viewer(project: Path) -> dict:
    """Turn on the KB viewer for the project's selected KB, if it has one yet (it usually does not before setup)."""
    if not (project / ".fist-kb.json").is_file():
        return {"enabled": False, "reason": "no KB is selected yet",
                "next": "After setup: sh .fist-kb/fist-kb admin viewer install (Windows: .fist-kb\\fist-kb.cmd ...)"}
    completed = subprocess.run([sys.executable, "-B", str(project / HOME / "run.py"), "admin", "viewer", "install"],
                               cwd=project, capture_output=True, encoding="utf-8", timeout=300)
    try:
        result = json.loads(completed.stdout)
    except ValueError:
        raise InstallError(f"Could not turn on the viewer: {completed.stdout}{completed.stderr}") from None
    if not result.get("ok"):
        raise InstallError(f"Could not turn on the viewer: {json.dumps(result.get('error', result))}")
    return {"enabled": True, "page": result["viewer"], "launcher": result["launcher"], "next": result["next"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="install_project.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project", nargs="?", default=".", help="Project directory (default: current directory)")
    parser.add_argument("--no-claude", dest="claude", action="store_false", help="Skip Claude Code files")
    parser.add_argument("--no-codex", dest="codex", action="store_false", help="Skip Codex files")
    parser.add_argument("--no-hook", dest="hook", action="store_false",
                        help="Do not add the session-start hook that puts the KB orientation in context")
    parser.add_argument("--allow-writes", action="store_true",
                        help="Let Claude Code run KB writes without asking, as commands and, with --with-mcp, as "
                             "MCP tools (reads are always allowed)")
    parser.add_argument("--with-mcp", action="store_true",
                        help="Also add the MCP server, in a private virtual environment (uv or pip, network once)")
    sharing = parser.add_mutually_exclusive_group()
    sharing.add_argument("--share-kb", dest="share_kb", action="store_true", default=None,
                         help="Allow the selected KB data to be included in Git")
    sharing.add_argument("--private-kb", dest="share_kb", action="store_false", default=None,
                         help="Protect untracked KB data with local Git exclusions (default on first install)")
    parser.add_argument("--with-viewer", action="store_true",
                        help="Also turn on the read-only KB viewer (a page, a local server and a launcher for "
                             "this system in the KnowledgeBase folder) when a KB is already selected; otherwise "
                             "print how to turn it on after setup")
    parser.add_argument("--dry-run", action="store_true", help="Show what would change without changing anything")
    parser.add_argument("--uninstall", action="store_true",
                        help="Remove what the installer owns; the KB and .fist-kb.json are kept")
    parser.add_argument("--json", action="store_true", help="Print one JSON result")
    options = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # redirected on Windows, the default encoding may not fit the project path
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        project = project_dir(options.project)
        plan = (uninstall if options.uninstall else install)(project, options)
        viewer = (enable_viewer(project) if options.with_viewer and not options.uninstall and not options.dry_run
                  else None)
    except (InstallError, ValueError, OSError, subprocess.SubprocessError) as error:
        if options.json:
            print(json.dumps({"ok": False, "error": str(error)}))
        else:
            print(f"Fist KB: {error}", file=sys.stderr)
        return 2
    result = {"ok": True, "project": str(project), "version": version(), "dry_run": options.dry_run,
              "operation": "uninstall" if options.uninstall else "install", "changes": plan.changes}
    if viewer is not None:
        result["viewer"] = viewer
    if options.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    verb = "Would change" if options.dry_run else "Changed"
    print(f"Fist KB {result['version']} {result['operation']} in {project}")
    print(f"{verb} {len(plan.changes)} file(s)" + (":" if plan.changes else "; already up to date."))
    for change in plan.changes:
        print(f"  {change['action']:6} {change['path']}")
    if viewer is not None:
        print(f"Viewer: {viewer['next']}" if viewer["enabled"] else f"Viewer: {viewer['reason']}. {viewer['next']}")
    if not options.uninstall and not options.dry_run:
        print("\nNext:\n"
              "  1. Start Claude Code or Codex in this project and ask: \"Set up Fist KB for this project.\"\n"
              "     Or yourself: sh .fist-kb/fist-kb setup --mode create --folder .\n"
              "  2. Codex: trust this project, then review and trust the hook with /hooks.\n"
              "  3. Keep .fist-kb.json, .claude/settings.local.json and .codex/hooks.json out of shared commits:\n"
              "     they hold paths for this machine. Teammates run the installer themselves.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
