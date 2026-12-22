"""Optional read-only KB viewer: a page, a small local server and a launcher in the KnowledgeBase folder.

    kb-viewer.html          the viewer; it reads core.json, records.jsonl, sources.json, journal.jsonl and the
                            prepared files straight from the folder, so it is never out of date
    kb-viewer-server.py     serves the folder on 127.0.0.1 only, read-only (standard library; any Python 3.8+)
    open-kb-viewer.cmd      Windows launcher: double-click to start the server and open the page
    open-kb-viewer.sh       Linux/macOS launcher: sh open-kb-viewer.sh

A page opened straight from disk (file://) may not read the files beside it, hence the server. install writes the
launcher for the system it runs on; refresh brings the page, the server and the launchers present up to date and
adds this system's launcher. Nothing is generated on commit, and the KB state is never changed here.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from . import kb_store as store

PAGE_NAME = "kb-viewer.html"
SERVER_NAME = "kb-viewer-server.py"
CMD_NAME = "open-kb-viewer.cmd"
SH_NAME = "open-kb-viewer.sh"
FILE_NAMES = (PAGE_NAME, SERVER_NAME, CMD_NAME, SH_NAME)
HERE = Path(__file__).resolve().parent
PAGE_SOURCE = HERE / PAGE_NAME
SERVER_SOURCE = HERE / "kb_viewer_server.py"

LAUNCHER_SH = '''#!/bin/sh
# Fist KB viewer launcher, written by `fist-kb admin viewer install`; `admin viewer refresh` rewrites it.
# Serves this KnowledgeBase folder to this computer only, read-only, and opens the viewer in the browser.
# Usage: sh open-kb-viewer.sh [--no-browser] [--port N]. Stop it with Ctrl+C.
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
for python in "${FIST_KB_PYTHON:-}" @PYTHON@ python3 python; do
    [ -n "$python" ] || continue
    if "$python" -c 'import sys; sys.exit(sys.version_info < (3, 8))' >/dev/null 2>&1; then
        exec "$python" "$here/kb-viewer-server.py" "$@"
    fi
done
echo "The Fist KB viewer needs Python 3.8 or newer. Install it, or set FIST_KB_PYTHON to its path." >&2
exit 1
'''

LAUNCHER_CMD = '''@echo off
rem Fist KB viewer launcher, written by `fist-kb admin viewer install`; `admin viewer refresh` rewrites it.
rem Serves this KnowledgeBase folder to this computer only, read-only, and opens the viewer in the browser.
rem Double-click it, or run: open-kb-viewer.cmd [--no-browser] [--port N]. Close the window to stop it.
setlocal
set "FIST_KB_VIEWER=%~dp0kb-viewer-server.py"
set "FIST_KB_PY=%FIST_KB_PYTHON%"
if defined FIST_KB_PY if exist "%FIST_KB_PY%" goto run
set "FIST_KB_PY=@PYTHON@"
if defined FIST_KB_PY if exist "%FIST_KB_PY%" goto run
rem The private Python of a per-project install beside this folder, recorded as a relative ASCII path.
set "FIST_KB_PY="
if exist "%~dp0..\\.fist-kb\\python\\.fist-kb-interpreter" set /p FIST_KB_PY=<"%~dp0..\\.fist-kb\\python\\.fist-kb-interpreter"
if defined FIST_KB_PY set "FIST_KB_PY=%~dp0..\\.fist-kb\\python\\%FIST_KB_PY%"
if defined FIST_KB_PY if exist "%FIST_KB_PY%" goto run
where py >nul 2>nul
if errorlevel 1 goto python
py -3 "%FIST_KB_VIEWER%" %*
goto done
:python
python "%FIST_KB_VIEWER%" %*
goto done
:run
"%FIST_KB_PY%" "%FIST_KB_VIEWER%" %*
:done
if errorlevel 1 pause
exit /b
'''


def launcher_name() -> str:
    return CMD_NAME if os.name == "nt" else SH_NAME


def launcher(name: str, python: str = sys.executable) -> bytes:
    """The launcher text. The Python running Fist KB is tried first, then the usual names, so a KB folder that moves
    to another computer still opens there."""
    if name == SH_NAME:
        quoted = "'" + python.replace("'", "'\\''") + "'" if python else ""
        return LAUNCHER_SH.replace("@PYTHON@", quoted).encode("utf-8")
    # cmd reads a batch file in the console's code page: a path it might misread is left out (py/python remain).
    usable = python if python.isascii() and not any(c in python for c in '"%!') else ""
    return LAUNCHER_CMD.replace("@PYTHON@", usable).replace("\n", "\r\n").encode("ascii")


def wanted(path: Path) -> dict[str, bytes]:
    """The files install or refresh should leave in the KB folder (bytes per name)."""
    files = {PAGE_NAME: PAGE_SOURCE.read_bytes(), SERVER_NAME: SERVER_SOURCE.read_bytes()}
    for name in (CMD_NAME, SH_NAME):
        if name == launcher_name() or (path / name).is_file():
            files[name] = launcher(name)
    return files


def write_atomic(path: Path, data: bytes, executable: bool = False) -> None:
    temp = store.stage_file(path, data)
    try:
        if executable:
            try:
                temp.chmod(0o755)
            except OSError:
                pass  # e.g. a FAT or network drive; `sh open-kb-viewer.sh` still works
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def place(files: dict[str, bytes]) -> list[str]:
    """Write the files that are missing or different; returns their names."""
    changed = []
    for name, data in files.items():
        path = store.KB_ROOT / name
        if path.is_file() and path.read_bytes() == data:
            continue
        write_atomic(path, data, executable=name == SH_NAME)
        changed.append(name)
    return changed


def open_hint() -> str:
    path = store.KB_ROOT / launcher_name()
    return (f"Double-click {path} (or run it from a terminal)" if os.name == "nt"
            else f"Run: sh {path}") + "; it opens the viewer in the browser and serves the KB until stopped."


def command(action: str | None) -> dict[str, Any]:
    page = store.KB_ROOT / PAGE_NAME
    if action in {"install", "refresh"}:
        if not PAGE_SOURCE.is_file() or not SERVER_SOURCE.is_file():
            raise store.KBError("viewer_unavailable", "this Fist KB package has no viewer")
        if action == "refresh" and not page.is_file():
            raise store.KBError("viewer_not_installed", "the viewer is not installed in this KB",
                                "Run `fist-kb admin viewer install` first.")
        store.require_valid(store.load_state())
        changed = place(wanted(store.KB_ROOT))
        return {"ok": True, "viewer": str(page), "launcher": str(store.KB_ROOT / launcher_name()), "updated": changed,
                "next": open_hint()}
    if action == "remove":
        removed = []
        for name in FILE_NAMES:
            path = store.KB_ROOT / name
            if path.is_file():
                path.unlink()
                removed.append(name)
        return {"ok": True, "removed": removed, "next": "The viewer is off; the KB is unchanged."}
    if action == "status" or action is None:
        files = {name: (store.KB_ROOT / name).is_file() for name in FILE_NAMES}
        result = {"ok": True, "enabled": files[PAGE_NAME], "files": files,
                  "usage": "fist-kb admin viewer install|refresh|remove|status"}
        if files[PAGE_NAME]:
            result["next"] = open_hint()
        return result
    raise store.KBError("request_invalid", f"unknown viewer action {action!r}",
                        "Use: admin viewer install, refresh, remove or status.")
