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
import datetime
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

if sys.version_info < (3, 11):
    raise SystemExit("Fist KB needs Python 3.11 or newer.")

SOURCE = Path(__file__).resolve().parent.parent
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
    """Desired files and setting entries, applied only where they differ from what is on disk."""

    def __init__(self, project: Path, dry_run: bool):
        self.project, self.dry_run = project, dry_run
        self.changes: list[dict[str, str]] = []
        self.stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")

    def note(self, action: str, path: Path, detail: str = "") -> None:
        entry = {"action": action, "path": path.relative_to(self.project).as_posix()}
        if detail:
            entry["detail"] = detail
        self.changes.append(entry)

    def guard(self, path: Path) -> None:
        for item in [path, *path.parents]:
            if item == self.project:
                return
            if item.is_symlink():
                raise InstallError(f"Refusing to write through a linked path: {item}")

    def backup(self, path: Path) -> None:
        if path.exists() and not self.dry_run:
            target = self.project / HOME / "backup" / f"{path.relative_to(self.project).as_posix().replace('/', '_')}.{self.stamp}"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)

    def write(self, path: Path, data: bytes, *, executable: bool = False, user_file: bool = False) -> None:
        self.guard(path)
        if path.is_file() and path.read_bytes() == data:
            return
        self.note("update" if path.exists() else "create", path)
        if self.dry_run:
            return
        if user_file:
            self.backup(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.fist-kb-tmp")
        temporary.write_bytes(data)
        if executable:
            temporary.chmod(0o755)
        os.replace(temporary, path)

    def remove(self, path: Path, *, user_file: bool = False) -> None:
        self.guard(path)
        if not path.exists():
            return
        self.note("remove", path)
        if self.dry_run:
            return
        if user_file:
            self.backup(path)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()

    def sync_tree(self, target: Path, files: dict[str, bytes]) -> None:
        """Make target hold exactly these files (the folder is owned by the installer)."""
        for name, data in files.items():
            self.write(target / name, data)
        if target.is_dir():
            for path in sorted(target.rglob("*"), reverse=True):
                name = path.relative_to(target).as_posix()
                if path.is_file() and name not in files:
                    self.remove(path)
                elif path.is_dir() and not any(key.startswith(name + "/") for key in files):
                    self.remove(path)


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


def owned_hook(hook: dict) -> bool:
    text = json.dumps(hook)
    return HOME in text and "run.py" in text


def merge_session_start(settings: dict, group: dict | None) -> None:
    """Replace this installer's SessionStart group (if any) and keep every other hook."""
    hooks = settings.get("hooks", {})
    groups = [g for g in hooks.get("SessionStart", [])
              if not (isinstance(g, dict) and any(owned_hook(h) for h in g.get("hooks", []) if isinstance(h, dict)))]
    if group is not None:
        groups.append(group)
    if groups:
        settings.setdefault("hooks", {})["SessionStart"] = groups
    elif "hooks" in settings:
        settings["hooks"].pop("SessionStart", None)
        if not settings["hooks"]:
            del settings["hooks"]


def wanted_permissions(options: argparse.Namespace) -> list[str]:
    """Reads always; writes only with --allow-writes; the MCP tool rules only with --with-mcp."""
    if not options.claude:
        return []
    rules = READ_PERMISSIONS + (MCP_READ_PERMISSIONS if options.with_mcp else [])
    if options.allow_writes:
        rules += WRITE_PERMISSIONS + (MCP_WRITE_PERMISSIONS if options.with_mcp else [])
    return rules


def merge_permissions(settings: dict, wanted: list[str]) -> None:
    ours = set(ALL_PERMISSIONS)
    permissions = settings.get("permissions", {})
    allow = [rule for rule in permissions.get("allow", []) if rule not in ours] + wanted
    if allow:
        settings.setdefault("permissions", {})["allow"] = allow
    elif "permissions" in settings:
        settings["permissions"].pop("allow", None)
        if not settings["permissions"]:
            del settings["permissions"]


def merge_mcp_json(settings: dict, server: dict | None) -> None:
    servers = settings.get("mcpServers", {})
    existing = servers.get("fist-kb")
    if existing is not None and not owned_hook(existing):
        raise InstallError("This project's .mcp.json already defines a different 'fist-kb' server; nothing was changed.")
    servers.pop("fist-kb", None)
    if server is not None:
        servers["fist-kb"] = server
    if servers:
        settings["mcpServers"] = servers
    else:
        settings.pop("mcpServers", None)


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def merge_toml_block(text: str, block: str | None, path: Path) -> str:
    pattern = re.compile(rf"\n?{re.escape(TOML_BEGIN)}\n.*?{re.escape(TOML_END)}\n?", re.DOTALL)
    if text.count(TOML_BEGIN) > 1 or text.count(TOML_BEGIN) != text.count(TOML_END):
        raise InstallError(f"{path} has damaged Fist KB markers; fix them first, nothing was changed.")
    text = pattern.sub("\n", text).rstrip("\n")
    if block is not None:
        text = (text + "\n\n" if text else "") + f"{TOML_BEGIN}\n{block}{TOML_END}"
    text = text + "\n" if text else ""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise InstallError(f"{path} would not be valid TOML ({error}); nothing was changed.") from error
    return text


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
                                f"{sys.version_info.major}.{sys.version_info.minor}", str(venv)], check=True, env=env)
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


HOST_FOLDERS = (".claude/skills", ".agents/skills", ".claude", ".agents", ".codex")


def preflight(project: Path) -> None:
    """Read every host settings file this installer may change before anything is written."""
    load_json(project / ".claude" / "settings.local.json")
    merge_mcp_json(dict(load_json(project / ".mcp.json")), None)
    load_json(project / ".codex" / "hooks.json")
    config = project / ".codex" / "config.toml"
    if config.exists():
        merge_toml_block(config.read_text("utf-8"), None, config)


def prune(plan: Plan) -> None:
    """Remove host folders the installer left empty."""
    for folder in HOST_FOLDERS:
        path = plan.project / folder
        if path.is_dir() and not plan.dry_run and not any(path.iterdir()):
            path.rmdir()


def install(project: Path, options: argparse.Namespace) -> Plan:
    preflight(project)
    plan = Plan(project, options.dry_run)
    home = project / HOME
    run_py = home / "run.py"
    python = Path(sys.executable)

    # Files owned by the installer.
    plan.sync_tree(home / "fist_kb", tree(SOURCE / "src" / "fist_kb"))
    plan.sync_tree(home / "docs", {name: (SOURCE / "docs" / name).read_bytes() for name in DOCS})
    plan.write(run_py, RUN_PY.encode("utf-8"))
    plan.write(home / "fist-kb", WRAPPER_SH.encode("utf-8"), executable=True)
    plan.write(home / "fist-kb.cmd", WRAPPER_CMD.encode("utf-8"))
    plan.write(home / ".gitignore", GITIGNORE.encode("utf-8"))
    plan.write(home / "python-path", (str(python) + "\n").encode("utf-8"))

    folders = ([".claude/skills"] if options.claude else []) + ([".agents/skills"] if options.codex else [])
    for folder in (".claude/skills", ".agents/skills"):
        for source, name in SKILLS.items():
            if folder in folders:
                text = installed_skill((SOURCE / "skills" / source / "SKILL.md").read_text("utf-8"), name,
                                       options.with_mcp, folder)
                plan.sync_tree(project / folder / name, {"SKILL.md": text.encode("utf-8")})
            else:
                plan.remove(project / folder / name)

    # Optional MCP server in a private environment.
    mcp_python = create_venv(project, options.dry_run) if options.with_mcp else None
    if mcp_python is None:
        plan.remove(home / "venv")

    # Claude Code: hook and permissions are machine-local (absolute interpreter path): settings.local.json.
    hook_argv = [str(python), str(run_py), "session-context"]
    local = project / ".claude" / "settings.local.json"
    settings = load_json(local)
    merge_session_start(settings, {"matcher": HOOK_MATCHER, "hooks": [{
        "type": "command", "command": hook_argv[0], "args": hook_argv[1:], "timeout": 30,
        "statusMessage": HOOK_STATUS}]} if options.claude and options.hook else None)
    merge_permissions(settings, wanted_permissions(options))
    write_settings(plan, local, settings)

    mcp_json = project / ".mcp.json"
    settings = load_json(mcp_json)
    merge_mcp_json(settings, {"command": str(mcp_python), "args": [str(run_py), "mcp"]}
                   if options.claude and mcp_python else None)
    write_settings(plan, mcp_json, settings)

    # Codex: project hooks and MCP servers load only in trusted projects; hooks also need review in /hooks.
    codex_hooks = project / ".codex" / "hooks.json"
    settings = load_json(codex_hooks)
    merge_session_start(settings, {"matcher": HOOK_MATCHER, "hooks": [{
        "type": "command", "command": command_line(hook_argv), "timeout": 30,
        "statusMessage": HOOK_STATUS}]} if options.codex and options.hook else None)
    write_settings(plan, codex_hooks, settings)

    config = project / ".codex" / "config.toml"
    text = config.read_text("utf-8") if config.exists() else ""
    block = (f"[mcp_servers.fist-kb]\ncommand = {toml_string(str(mcp_python))}\n"
             f"args = [{toml_string(str(run_py))}, \"mcp\"]\n") if options.codex and mcp_python else None
    updated = merge_toml_block(text, block, config)
    if updated != text:
        if updated:
            plan.write(config, updated.encode("utf-8"), user_file=True)
        else:
            plan.remove(config)

    state = {"format": 1, "version": version(), "options": {
        "claude": options.claude, "codex": options.codex, "hook": options.hook,
        "allow_writes": options.allow_writes, "with_mcp": options.with_mcp}}
    plan.write(home / "install.json", dump_json(state))
    prune(plan)
    if not options.dry_run:
        verify_copy(project)
    return plan


def write_settings(plan: Plan, path: Path, settings: dict) -> None:
    """Write merged settings; a file left with nothing but this installer's entries is removed."""
    if settings:
        plan.write(path, dump_json(settings), user_file=True)
    elif path.exists():
        plan.remove(path)
        if path.parent != plan.project and path.parent.is_dir() and not plan.dry_run and not any(path.parent.iterdir()):
            path.parent.rmdir()


def uninstall(project: Path, options: argparse.Namespace) -> Plan:
    preflight(project)
    plan = Plan(project, options.dry_run)
    home = project / HOME
    for folder in (".claude/skills", ".agents/skills"):
        for name in SKILLS.values():
            plan.remove(project / folder / name)
    local = project / ".claude" / "settings.local.json"
    settings = load_json(local)
    merge_session_start(settings, None)
    merge_permissions(settings, [])
    write_settings(plan, local, settings)
    mcp_json = project / ".mcp.json"
    settings = load_json(mcp_json)
    merge_mcp_json(settings, None)
    write_settings(plan, mcp_json, settings)
    codex_hooks = project / ".codex" / "hooks.json"
    settings = load_json(codex_hooks)
    merge_session_start(settings, None)
    write_settings(plan, codex_hooks, settings)
    config = project / ".codex" / "config.toml"
    if config.exists():
        text = config.read_text("utf-8")
        updated = merge_toml_block(text, None, config)
        if updated != text:
            if updated:
                plan.write(config, updated.encode("utf-8"), user_file=True)
            else:
                plan.remove(config)
    if home.exists():
        # Keep backups of the user's own files, if any were made; remove everything else the installer owns.
        for path in sorted(home.iterdir()):
            if path.name != "backup":
                plan.remove(path)
        if not plan.dry_run and not (home / "backup").exists():
            home.rmdir()
    prune(plan)
    return plan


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
    parser.add_argument("--dry-run", action="store_true", help="Show what would change without changing anything")
    parser.add_argument("--uninstall", action="store_true",
                        help="Remove what the installer owns; the KB and .fist-kb.json are kept")
    parser.add_argument("--json", action="store_true", help="Print one JSON result")
    options = parser.parse_args(argv)
    try:
        project = project_dir(options.project)
        plan = (uninstall if options.uninstall else install)(project, options)
    except InstallError as error:
        if options.json:
            print(json.dumps({"ok": False, "error": str(error)}))
        else:
            print(f"Fist KB: {error}", file=sys.stderr)
        return 2
    result = {"ok": True, "project": str(project), "version": version(), "dry_run": options.dry_run,
              "operation": "uninstall" if options.uninstall else "install", "changes": plan.changes}
    if options.json:
        print(json.dumps(result, ensure_ascii=False))
        return 0
    verb = "Would change" if options.dry_run else "Changed"
    print(f"Fist KB {result['version']} {result['operation']} in {project}")
    print(f"{verb} {len(plan.changes)} file(s)" + (":" if plan.changes else "; already up to date."))
    for change in plan.changes:
        print(f"  {change['action']:6} {change['path']}")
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
