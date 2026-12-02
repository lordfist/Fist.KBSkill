"""Plugin launcher for the MCP server and the session-start hook, on Windows, macOS and Linux.

Standard library only. Hosts start it through uv, which supplies a Python interpreter on every platform:

    uv run --no-project --no-config --python ">=3.11" <plugin root>/scripts/launch.py mcp
    uv run --offline --no-project --no-config --python ">=3.11" <plugin root>/scripts/launch.py session-context

mcp: prepares, when needed, and runs the server in a private runtime: uv-managed Python 3.12.15 and the
locked dependencies in an environment owned by this installation, under the user's data folder. It does not
change PATH or borrow a host virtual environment. Protocol output stays on stdout and diagnostics on stderr.

session-context: read-only. It uses only an environment that the mcp launcher already prepared and never
installs or downloads anything. Without that environment, or on any failure, it adds nothing and exits 0;
the working skill then loads the orientation through kb_read.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
PYTHON_VERSION = "3.12.15"


def runtime_root() -> Path:
    """The private runtime folder: FIST_KB_RUNTIME_DIR, else the platform's per-user data folder."""
    override = os.environ.get("FIST_KB_RUNTIME_DIR")
    if override:
        return Path(os.path.abspath(os.path.expanduser(override)))
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".local" / "share"
    return base / "FistKB" / "runtime"


def environment_dir(root: Path) -> Path:
    """One environment per installed package root and dependency declaration."""
    identity = str(PACKAGE_ROOT).encode("utf-8") + (PACKAGE_ROOT / "pyproject.toml").read_bytes()
    return root / "envs" / hashlib.sha256(identity).hexdigest().upper()[:16]


def environment_python(environment: Path) -> Path:
    return environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def package_env(root: Path) -> dict[str, str]:
    return {**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
            "FIST_KB_PLUGIN_ROOT": str(PACKAGE_ROOT), "FIST_KB_RUNTIME_DIR": str(root)}


def mcp() -> int:
    uv = shutil.which("uv") or os.environ.get("UV")
    if not uv:
        print("Fist KB needs uv on PATH to prepare its private runtime: "
              "https://docs.astral.sh/uv/getting-started/installation/", file=sys.stderr)
        return 1
    root = runtime_root()
    env = package_env(root)
    env.update({"UV_PROJECT_ENVIRONMENT": str(environment_dir(root)),
                "UV_PYTHON_INSTALL_DIR": str(root / "python"),
                "UV_PYTHON_PREFERENCE": "only-managed",
                "UV_PYTHON": PYTHON_VERSION,
                "UV_PYTHON_NO_REGISTRY": "1"})
    env.setdefault("UV_CACHE_DIR", str(root / "cache"))
    env.pop("VIRTUAL_ENV", None)  # An activated host venv is never the runtime; avoids uv's mismatch warning.
    if not environment_python(environment_dir(root)).is_file():
        print("Fist KB: preparing its private runtime. First launch needs internet access.", file=sys.stderr)
    command = [uv, "run", "--locked", "--python", PYTHON_VERSION, "--directory", str(PACKAGE_ROOT),
               "fist-kb", "--project-mode", "mcp"]
    if os.name == "nt":
        # os.exec* on Windows starts a new process and ends this one, detaching the host's stdio pipes.
        return subprocess.run(command, env=env).returncode
    os.execve(uv, command, env)
    return 1  # not reached


def session_context() -> int:
    try:
        root = runtime_root()
        python = environment_python(environment_dir(root))
        if python.is_file():
            subprocess.run([str(python), "-X", "utf8", "-B", "-P", "-m", "fist_kb", "session-context"],
                           env=package_env(root), stdin=subprocess.DEVNULL)
    except Exception as error:  # A session-start hook must not disturb the session.
        print(f"Fist KB session context unavailable: {error}", file=sys.stderr)
    return 0


def main(argv: list[str]) -> int:
    commands = {"mcp": mcp, "session-context": session_context}
    if len(argv) != 1 or argv[0] not in commands:
        print("usage: launch.py mcp | session-context", file=sys.stderr)
        return 2
    return commands[argv[0]]()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
