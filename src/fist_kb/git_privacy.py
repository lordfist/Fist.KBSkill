"""Local Git exclusions for an explicitly installed project, and advice for any other. Never change the index."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from .initialize import STATE_FILES
from .process import run_captured

GIT_TIMEOUT = 60
NOTE_TIMEOUT = 5  # For a call made only to give advice.
GIT_LOCATION = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX"}


class GitPrivacy:
    def __init__(self, directory: Path, timeout: float = GIT_TIMEOUT):
        self.root = None
        self.exclude = None
        self.timeout = timeout
        marker = next((p for p in (directory, *directory.parents) if (p / ".git").exists()), None)
        if marker is None:
            return
        if not shutil.which("git"):
            raise ValueError("Install Git or run setup outside this repository so private files can be protected.")
        def git_path(*args: str) -> str:
            run = self.git("-C", str(marker), "rev-parse", *args)
            return run.stdout.rstrip("\r\n") if run.returncode == 0 else ""
        root = git_path("--show-toplevel")
        if not root or Path(root).resolve() != marker.resolve():
            raise ValueError("Cannot verify the Git working tree for this project.")
        self.root = marker.resolve()
        target = git_path("--path-format=absolute", "--git-path", "info/exclude")
        if not target:
            raise ValueError("Cannot locate this repository's local Git exclusions.")
        self.exclude = Path(target)

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        """Bounded, for the repository found on disk whatever the caller's environment names, and without the caller's
        stdin: for the MCP server that is its protocol pipe."""
        env = {name: value for name, value in os.environ.items() if name.upper() not in GIT_LOCATION}
        try:
            return run_captured(["git", *args], env=env, timeout=self.timeout)
        except subprocess.TimeoutExpired as error:
            raise ValueError("Git did not answer in time, so its exclusions could not be checked.") from error

    def tracked(self, path: Path) -> bool:
        return self.listed(path)

    def would_add(self, *paths: Path) -> bool:
        """True if `git add` would pick up any of these files: in this work tree, not ignored and not yet tracked."""
        return self.listed(*paths, options=("--others", "--exclude-standard"))

    def listed(self, *paths: Path, options: tuple[str, ...] = ()) -> bool:
        if self.root is None:
            return False
        run = self.git("--literal-pathspecs", "-C", str(self.root), "ls-files", "-z", *options, "--",
                       *(path.relative_to(self.root).as_posix() for path in paths))
        run.check_returncode()
        return bool(run.stdout)

    def pattern(self, path: Path, directory: bool = False) -> str:
        """The exclusion line for exactly this path."""
        relative = path.relative_to(self.root).as_posix()
        if relative == "." or any(c in relative for c in "\r\n"):
            raise ValueError("Choose a KB subfolder whose path can be represented by a local Git exclusion.")
        return "/" + re.sub(r"([\\*?\[\] ])", r"\\\1", relative) + ("/" if directory else "")

    def update(self, path: Path, *, private: bool = True, directory: bool = False, preview: bool = False) -> None:
        if self.root is None:
            return
        block = ("# Fist KB local exclusion\n" + self.pattern(path, directory) + "\n").encode()
        target = self.exclude
        def content():
            return target.read_bytes() if target.exists() else b""
        def revised(old):
            if private:
                if block in old:
                    return old
                return old + (b"\n" if old and not old.endswith(b"\n") else b"") + block
            return old.replace(block, b"")
        current = content()
        if preview or revised(current) == current:
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        lock = target.with_name(target.name + ".lock")
        with lock.open("xb") as handle:
            replaced = False
            try:
                old = content()
                handle.write(revised(old))
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                if content() != old:
                    raise ValueError("Git exclusions changed concurrently; retry setup.")
                os.replace(lock, target)
                replaced = True
            finally:
                handle.close()
                if not replaced:
                    lock.unlink(missing_ok=True)

    def require_ignored(self, path: Path) -> None:
        if self.root is None:
            return
        result = self.git("-C", str(self.root), "check-ignore", "-q", "--no-index", "--",
                          path.relative_to(self.root).as_posix())
        if result.returncode:
            raise ValueError(f"Git does not ignore {path.name}. Check overriding .gitignore rules before setup.")

    def protect_store(self, path: Path, *, shared: bool, preview: bool = False) -> None:
        if not shared and self.tracked(path):
            raise ValueError("The chosen KB already has tracked files. Use --share-kb for intentional sharing "
                             "or choose a private location. The Git index was left intact.")
        self.update(path, private=not shared, directory=True, preview=preview)
        if not shared and not preview:
            self.require_ignored(path / "records.jsonl")


def store_sharing(project: Path) -> bool | None:
    """Whether a per-project install shares its KB through Git (--share-kb); None without such an install."""
    receipt = project / ".fist-kb" / "install.json"
    if receipt.is_file():
        state = json.loads(receipt.read_text("utf-8"))
        if state.get("format") == 2:
            return state["options"].get("share_kb", False)
    return None


def protect_selected_store(project: Path, store: Path) -> None:
    shared = store_sharing(project)
    if shared is not None:
        GitPrivacy(store.parent).protect_store(store, shared=shared)


def git_note(project: Path, store: Path, selection: Path) -> dict[str, Any]:
    """For a setup result: which of the new local files a commit could include, and the lines that would exclude them.

    Setup never changes a user's Git configuration outside a per-project install, so this only informs. It must not
    fail or hold up setup: no Git, no repository, a timeout or an odd path all mean no note.
    """
    lines: dict[str, list[str]] = {}
    try:
        targets = [([selection], selection, False)]
        if not store_sharing(project):
            targets.append(([store / name for name in STATE_FILES], store, True))
        trees = {folder: GitPrivacy(folder, timeout=NOTE_TIMEOUT) for folder in {path.parent for _, path, _ in targets}}
        for files, path, directory in targets:
            git = trees[path.parent]
            if git.would_add(*files):
                lines.setdefault(str(git.exclude), []).append(git.pattern(path, directory))
    except Exception:  # Advice only, whatever went wrong.
        return {}
    if not lines:
        return {}
    return {"git_note": {
        "message": "Git does not ignore these new local files, so a commit could include the project's knowledge or "
                   "local paths. Setup changed no Git settings. Tell the user, and add the lines to the exclude file "
                   "only if they want the files kept out of commits.",
        "add": [{"exclude_file": name, "lines": found} for name, found in lines.items()]}}
