"""Per-project install: owned files only, user settings preserved, CLI and hooks work, clean uninstall."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

REPOSITORY = Path(__file__).resolve().parents[1]
INSTALLER = REPOSITORY / "scripts" / "install_project.py"


def load_installer():
    spec = importlib.util.spec_from_file_location("fist_kb_install_project", INSTALLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and ".git" not in p.relative_to(root).parts}


class InstallProjectTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="install-project-", dir=os.environ.get("FIST_KB_TEST_TMP"))
        self.area = Path(fixture.name).resolve()
        self.addCleanup(fixture.cleanup)
        self.project = self.area / "Project č with spaces"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.home = self.area / "home"
        self.home.mkdir()
        self.env = {key: value for key, value in os.environ.items()
                    if key not in {"FIST_KB_ROOT", "CLAUDE_PROJECT_DIR", "PLUGIN_ROOT", "FIST_KB_PLUGIN_ROOT"}}
        # Any write to the user's home folder would land here and fail the checks.
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), CODEX_HOME=str(self.home / ".codex"),
                        XDG_CONFIG_HOME=str(self.home / ".config"), XDG_DATA_HOME=str(self.home / ".local/share"),
                        XDG_CACHE_HOME=str(self.home / ".cache"), PYTHONDONTWRITEBYTECODE="1")
        self.user_settings = {"permissions": {"allow": ["Bash(ls:*)"]},
                              "hooks": {"SessionStart": [{"matcher": "startup",
                                                          "hooks": [{"type": "command", "command": "echo mine"}]}]}}
        self.user_toml = 'model = "x"\n\n[mcp_servers.other]\ncommand = "foo"\n'

    def add_user_settings(self):
        (self.project / ".claude").mkdir(exist_ok=True)
        (self.project / ".claude" / "settings.local.json").write_text(json.dumps(self.user_settings), "utf-8")
        (self.project / ".codex").mkdir(exist_ok=True)
        (self.project / ".codex" / "config.toml").write_text(self.user_toml, "utf-8")

    def installer(self, *args, ok=True):
        result = subprocess.run([sys.executable, "-B", str(INSTALLER), str(self.project), "--json", *args],
                                env=self.env, capture_output=True, encoding="utf-8", timeout=120)
        value = json.loads(result.stdout)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return value

    def cli(self, *args, input=None, cwd=None):
        wrapper = ([str(self.project / ".fist-kb" / "fist-kb.cmd")] if os.name == "nt"
                   else ["sh", str(self.project / ".fist-kb" / "fist-kb")])
        result = subprocess.run([*wrapper, *args], cwd=cwd or self.project, env=self.env, input=input,
                                capture_output=True, encoding="utf-8", timeout=120)
        self.assertNotIn("Traceback", result.stderr, result.stderr)
        return result.returncode, json.loads(result.stdout)

    def test_install_writes_only_project_files_and_keeps_user_settings(self):
        self.add_user_settings()
        value = self.installer()
        self.assertTrue(value["ok"])
        home = self.project / ".fist-kb"
        for name in ("run.py", "fist-kb", "fist-kb.cmd", "python-path", "install.json", ".gitignore",
                     "fist_kb/_manifest.json", "fist_kb/_engine/kb.py", "docs/USAGE.md"):
            self.assertTrue((home / name).is_file(), name)
        self.assertEqual(list(self.home.iterdir()), [], "The installer wrote to the home folder")
        settings = json.loads((self.project / ".claude" / "settings.local.json").read_text("utf-8"))
        self.assertIn("Bash(ls:*)", settings["permissions"]["allow"])
        self.assertIn("Bash(sh .fist-kb/fist-kb read:*)", settings["permissions"]["allow"])
        self.assertNotIn("Bash(sh .fist-kb/fist-kb write:*)", settings["permissions"]["allow"])
        self.assertIn("Edit(/.fist-kb/requests/**)", settings["permissions"]["allow"])
        self.assertFalse([rule for rule in settings["permissions"]["allow"] if rule.startswith("mcp__")])
        self.assertIn("requests/", (home / ".gitignore").read_text("utf-8"))
        mine, ours = settings["hooks"]["SessionStart"]
        self.assertEqual(mine, self.user_settings["hooks"]["SessionStart"][0])
        self.assertEqual(ours["hooks"][0]["args"], [str(home / "run.py"), "session-context"])
        self.assertEqual((self.project / ".codex" / "config.toml").read_text("utf-8"), self.user_toml)
        self.assertFalse((self.project / ".mcp.json").exists())
        for folder in (".claude/skills", ".agents/skills"):
            for name in ("fist-kb", "fist-kb-setup"):
                skill = self.project / folder / name / "SKILL.md"
                text = skill.read_text("utf-8")
                self.assertRegex(text, rf"^---\nname: {name}\n")
                self.assertIn("installed for the command line", text)
                if name == "fist-kb":
                    inline = "sh .fist-kb/fist-kb read '{\"ids\":[\"DEC-0001\"]}'"
                    if folder == ".claude/skills":  # Claude Code prompts on JSON in a command: request files.
                        self.assertIn("`sh .fist-kb/fist-kb read @.fist-kb/requests/NAME.json`", text)
                        self.assertNotIn(inline, text)
                    else:  # Codex prompts on every new file without its sandbox: JSON inline.
                        self.assertIn(inline, text)
                        self.assertIn("`sh .fist-kb/fist-kb write 'REQUEST'`", text)
                for link in re.findall(r"\]\(([^)#]+\.md)", text):
                    self.assertTrue((skill.parent / link).resolve().is_file(), f"{skill}: broken link {link}")
        for path in files(self.project):
            if path.endswith(".md"):
                continue  # Skills and docs may mention PowerShell; installed commands and settings must not use it.
            data = (self.project / path).read_bytes().lower()
            self.assertNotIn(b"powershell.exe", data, path)
            self.assertNotIn(b".ps1", data, path)

    def test_command_line_and_both_hooks_work_in_the_installed_project(self):
        self.installer()
        code, value = self.cli("setup-status")
        self.assertEqual((code, value["ready"]), (0, False))
        code, value = self.cli("setup", "--mode", "create", "--folder", ".")
        self.assertEqual(code, 0, value)
        self.assertEqual(value["kb_root"], str(self.project / "KnowledgeBase"))
        code, value = self.cli("write", "-", input=json.dumps({"by": "installer test", "changes": [
            {"new": {"kind": "observed_fact", "title": "Installed", "statement": "Written through the wrapper č."}}]}))
        self.assertEqual((code, value["outcome"]), (0, "committed"), value)
        code, value = self.cli("read", "-", input='{"query": "wrapper"}', cwd=self.project)
        self.assertEqual((code, value["matches"]), (0, 1), value)
        # Requests in .fist-kb/requests/ are used once and removed; @files elsewhere are left alone.
        requests = self.project / ".fist-kb" / "requests"
        requests.mkdir()
        (requests / "save.json").write_text(json.dumps({"by": "installer test", "changes": [
            {"new": {"kind": "observed_fact", "title": "From file", "statement": "Sent as a request file."}}]}), "utf-8")
        code, value = self.cli("write", "@.fist-kb/requests/save.json")
        self.assertEqual((code, value["outcome"]), (0, "committed"), value)
        (requests / "find.json").write_text('{"query": "request file"}', "utf-8")
        code, value = self.cli("read", "@.fist-kb/requests/find.json")
        self.assertEqual((code, value["matches"]), (0, 1), value)
        self.assertEqual(list(requests.iterdir()), [])
        # Codex passes the request inline, with apostrophes escaped in the JSON so single quotes need no escaping.
        code, value = self.cli("write", '{"by":"installer test","changes":[{"new":{"kind":"observed_fact",'
                               '"title":"Inline","statement":"Codex\\u0027s inline request."}}]}')
        self.assertEqual((code, value["outcome"]), (0, "committed"), value)
        code, value = self.cli("read", '{"query":"Codex\\u0027s inline"}')
        self.assertEqual((code, value["matches"]), (0, 1), value)
        (self.project / "keep.json").write_text('{"query": "wrapper"}', "utf-8")
        code, value = self.cli("read", "@keep.json")
        self.assertEqual(code, 0, value)
        self.assertTrue((self.project / "keep.json").is_file())
        (self.project / "keep.json").unlink()
        code, value = self.cli("read")
        self.assertEqual(code, 0, value)
        code, value = self.cli("admin", "verify-tools")
        self.assertEqual((code, value["status"]), (0, "ok"), value)

        settings = json.loads((self.project / ".claude" / "settings.local.json").read_text("utf-8"))
        hook = settings["hooks"]["SessionStart"][0]["hooks"][0]
        claude = subprocess.run([hook["command"], *hook["args"]], cwd=self.area, env=self.env,
                                capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(claude.returncode, 0, claude.stderr)
        self.assertIn(f"Project: {self.project};", claude.stdout)
        command = json.loads((self.project / ".codex" / "hooks.json").read_text("utf-8"))[
            "hooks"]["SessionStart"][0]["hooks"][0]["command"]
        codex = subprocess.run(command, shell=True, cwd=self.project / ".fist-kb", env=self.env,
                               capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(codex.returncode, 0, codex.stderr)
        self.assertEqual(codex.stdout, claude.stdout)
        self.assertEqual(list(self.project.rglob("__pycache__")), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_viewer_option_waits_for_a_kb_then_turns_the_viewer_on(self):
        value = self.installer("--with-viewer")
        self.assertFalse(value["viewer"]["enabled"], value)
        self.assertFalse((self.project / "KnowledgeBase").exists())
        code, value = self.cli("setup", "--mode", "create", "--folder", ".")
        self.assertEqual(code, 0, value)
        value = self.installer("--with-viewer")
        self.assertEqual(value["changes"], [])
        self.assertTrue(value["viewer"]["enabled"], value)
        kb = self.project / "KnowledgeBase"
        launcher = "open-kb-viewer.cmd" if os.name == "nt" else "open-kb-viewer.sh"
        self.assertEqual(Path(value["viewer"]["launcher"]), kb / launcher)
        for name in ("kb-viewer.html", "kb-viewer-server.py", launcher):
            self.assertTrue((kb / name).is_file(), name)
        self.assertIn(sys.executable, (kb / launcher).read_text("utf-8"), "the Python running Fist KB is tried first")
        self.installer("--uninstall")
        self.assertTrue((kb / "kb-viewer.html").is_file(), "uninstall keeps the KB folder, viewer included")
        self.assertEqual(list(self.project.rglob("__pycache__")), [])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_reinstall_changes_nothing_and_uninstall_keeps_knowledge_and_user_settings(self):
        self.add_user_settings()
        original_toml = (self.project / ".codex/config.toml").read_bytes()
        self.installer()
        before = files(self.project)
        self.assertEqual(self.installer()["changes"], [])
        self.assertEqual(files(self.project), before)
        self.cli("setup", "--mode", "create", "--folder", ".")
        kept = {name: data for name, data in files(self.project).items()
                if name.startswith("KnowledgeBase/") or name == ".fist-kb.json"}
        value = self.installer("--uninstall")
        self.assertTrue(value["ok"])
        after = files(self.project)
        self.assertEqual({name: after[name] for name in kept}, kept)
        self.assertEqual(json.loads(after[".claude/settings.local.json"]), self.user_settings)
        self.assertEqual(after[".codex/config.toml"], original_toml)
        left = {name for name in after if name not in kept}
        self.assertEqual({name for name in left if not name.startswith(".fist-kb/backup/")},
                         {".claude/settings.local.json", ".codex/config.toml"})
        self.assertFalse((self.project / ".agents").exists())

    def test_clean_project_uninstall_leaves_nothing(self):
        self.installer()
        self.installer("--uninstall")
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), [".git"])

    def test_dry_run_and_malformed_settings_change_nothing(self):
        planned = self.installer("--dry-run")
        self.assertGreater(len(planned["changes"]), 20)
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), [".git"])
        (self.project / ".claude").mkdir()
        (self.project / ".claude" / "settings.local.json").write_text("{not json", "utf-8")
        before = files(self.project)
        refused = self.installer(ok=False)
        self.assertIn("not valid JSON", refused["error"])
        self.assertEqual(files(self.project), before)

    def test_failed_install_keeps_owner_files_and_rolls_back_generated_files(self):
        installer = load_installer()
        self.add_user_settings()
        before = files(self.project)
        options = argparse.Namespace(claude=True, codex=True, hook=True, with_mcp=False,
                                     dry_run=False, allow_writes=False)
        with patch.object(installer, "verify_copy", side_effect=installer.InstallError("fixture fault")):
            with self.assertRaisesRegex(installer.InstallError, "fixture fault"):
                installer.install(self.project, options)
        self.assertEqual({name: data for name, data in files(self.project).items()
                          if not name.startswith(".fist-kb/backup/")}, before)
        self.assertFalse((self.project / ".fist-kb-install.lock").exists())
        self.installer()
        self.installer("--uninstall")
        self.assertEqual((self.project / ".codex/config.toml").read_bytes(), before[".codex/config.toml"])

    def test_file_ownership_from_first_install_through_uninstall(self):
        skill = self.project / ".agents/skills/fist-kb"
        skill.mkdir(parents=True)
        note = skill / "notes.md"
        note.write_text("User note", "utf-8")
        managed = skill / "SKILL.md"
        managed.write_text("Existing user skill", "utf-8")
        before = files(self.project)
        self.assertIn("unowned", self.installer(ok=False)["error"])
        self.assertEqual(files(self.project), before)
        managed.unlink()
        self.installer()
        self.installer()
        self.assertEqual(note.read_text("utf-8"), "User note")
        managed.write_text("Edited after install", "utf-8")
        before = files(self.project)
        self.assertIn("edited", self.installer(ok=False)["error"])
        self.assertEqual(files(self.project), before)
        self.installer("--uninstall")
        self.assertEqual(managed.read_text("utf-8"), "Edited after install")
        self.assertEqual(note.read_text("utf-8"), "User note")
        self.assertFalse((self.project / ".fist-kb/run.py").exists())

    def test_local_git_excludes_and_intentional_sharing(self):
        def ignored(name):
            r = subprocess.run(["git", "-C", str(self.project), "check-ignore", "-q", "--", name])
            self.assertIn(r.returncode, (0, 1))
            return r.returncode == 0
        self.installer()
        self.cli("setup", "--mode", "create", "--folder", ".")
        for name in (".fist-kb.json", "KnowledgeBase/records.jsonl", ".claude/settings.local.json",
                     ".codex/hooks.json", ".fist-kb/install.json"):
            self.assertTrue(ignored(name), name)
        self.installer("--share-kb")
        self.assertFalse(ignored("KnowledgeBase/records.jsonl"))
        self.assertTrue(ignored(".fist-kb.json"))
        self.installer()
        self.assertFalse(ignored("KnowledgeBase/records.jsonl"))
        self.installer("--private-kb")
        other = self.project / "memory [draft]"
        other.mkdir()
        code, selected = self.cli("setup", "--mode", "create", "--folder", str(other),
                                  "--allow-separate-store", "--replace")
        self.assertEqual(code, 0, selected)
        self.assertTrue(ignored("memory [draft]/KnowledgeBase/core.json"))
        self.installer("--uninstall")
        self.assertTrue(ignored("memory [draft]/KnowledgeBase/core.json"))

    def test_private_setup_refuses_overriding_git_rule(self):
        (self.project / ".gitignore").write_text("!/KnowledgeBase/\n", encoding="utf-8")
        error = self.installer(ok=False)
        self.assertIn("ignore", error["error"])
        self.assertFalse((self.project / ".fist-kb/run.py").exists())

    def test_already_tracked_config_is_preserved(self):
        config = self.project / ".codex/hooks.json"
        config.parent.mkdir()
        config.write_bytes(b'{"hooks":{}}\n')
        subprocess.run(["git", "-C", str(self.project), "add", ".codex/hooks.json"], check=True)
        before = files(self.project)
        self.assertIn("tracked", self.installer(ok=False)["error"])
        self.assertEqual(files(self.project), before)
        self.installer("--no-hook")
        self.assertEqual(config.read_bytes(), before[".codex/hooks.json"])
        self.assertEqual(subprocess.check_output(["git", "-C", str(self.project), "diff", "--", ".codex/hooks.json"]), b"")

    def test_cold_dry_run_never_bootstraps(self):
        import shutil
        # The program itself starts by absolute path. Its child PATH has neither Python nor uv.
        shells = []
        if os.name == "nt":
            for name in ("powershell", "pwsh"):
                if exe := shutil.which(name):
                    shells.append([exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(REPOSITORY / "install.ps1")])
            empty_path = os.environ["SystemRoot"] + "/System32"
        else:
            shells = [["/bin/sh", str(REPOSITORY / "install.sh")]]
            empty_path = str(self.area / "bin")
            Path(empty_path).mkdir()
            (Path(empty_path) / "dirname").symlink_to(shutil.which("dirname"))
        env = dict(self.env, PATH=empty_path, FIST_KB_PYTHON="", FIST_KB_REPO="invalid/no-download")
        for shell in shells:
            with self.subTest(shell=shell[0]):
                result = subprocess.run([*shell, str(self.project), "--dry-run"], cwd=self.project, env=env,
                                        capture_output=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"local checkout", result.stderr)
                self.assertEqual(files(self.project), {})
                self.assertFalse((self.project / ".fist-kb").exists())

    @unittest.skipUnless(os.name == "nt", "install.ps1 is the Windows installer")
    def test_powershell_bootstrap_ignores_the_console_code_page(self):
        import shutil
        # A stand-in uv: "python install" puts a working interpreter where uv would, "python find" prints its path in
        # UTF-8 as uv does. The console code page is set to one that garbles the project's non-ASCII name.
        tools = self.area / "tools"
        tools.mkdir()
        (tools / "uv.cmd").write_text('@"%FAKE_UV_PYTHON%" -X utf8 "%~dp0fake_uv.py" %*\r\n', "ascii")
        (tools / "fake_uv.py").write_text(
            "import os, pathlib, shutil, sys, tempfile, venv\n"
            "home = pathlib.Path(os.environ['UV_PYTHON_INSTALL_DIR']) / 'cpython-3.12.99-windows-x86_64-none'\n"
            "if sys.argv[1:3] == ['python', 'install']:\n"
            "    home.mkdir(parents=True)\n"
            "    with tempfile.TemporaryDirectory() as made:\n"
            "        venv.create(made, symlinks=False, with_pip=False)\n"
            "        shutil.copy(pathlib.Path(made, 'Scripts', 'python.exe'), home)\n"
            "        shutil.copy(pathlib.Path(made, 'pyvenv.cfg'), home)\n"
            "else:\n"
            "    print(home / 'python.exe')\n", "utf-8")
        env = dict(self.env, PATH=os.pathsep.join([str(tools), str(Path(shutil.which("git")).parent),
                                                   os.environ["SystemRoot"] + "\\System32"]),
                   FIST_KB_PYTHON="", FAKE_UV_PYTHON=sys.executable, TEST_INSTALLER=str(REPOSITORY / "install.ps1"),
                   TEST_PROJECT=str(self.project))
        command = ("try { [Console]::OutputEncoding = [Text.Encoding]::GetEncoding(852) } catch {}; "
                   "& $env:TEST_INSTALLER $env:TEST_PROJECT --no-hook; exit $LASTEXITCODE")
        shells = [exe for name in ("powershell", "pwsh") if (exe := shutil.which(name))]
        self.assertTrue(shells)
        for shell in shells:
            with self.subTest(shell=shell):
                result = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                                        cwd=self.area, env=env, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                private = self.project / ".fist-kb"
                self.assertEqual((private / "python" / ".fist-kb-interpreter").read_text("ascii"),
                                 "cpython-3.12.99-windows-x86_64-none\\python.exe")
                # The installed command and the viewer launcher find that Python too; no other one is on PATH.
                def run(command):
                    done = subprocess.run(f'cmd.exe /d /c "chcp 852 >nul & {command}"', cwd=self.project, env=env,
                                          capture_output=True, encoding="utf-8", errors="replace", timeout=60)
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                    return json.loads(done.stdout)

                self.assertTrue(run(r".fist-kb\fist-kb.cmd setup --mode create --folder .")["ok"])
                self.assertTrue(run(r".fist-kb\fist-kb.cmd admin viewer install")["ok"])
                viewer = subprocess.Popen(r'cmd.exe /d /c "chcp 852 >nul & KnowledgeBase\open-kb-viewer.cmd --no-browser"',
                                          cwd=self.project, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
                try:
                    self.assertIn("http://127.0.0.1:", viewer.stdout.readline())
                finally:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(viewer.pid)], capture_output=True)
                    viewer.communicate(timeout=30)
                (self.project / ".fist-kb.json").unlink()
                for folder in (".fist-kb", ".claude", ".agents", ".codex", "KnowledgeBase"):
                    shutil.rmtree(self.project / folder, ignore_errors=True)

    def test_distinct_writers_in_one_kb(self):
        self.installer()
        self.cli("setup", "--mode", "create", "--folder", ".")
        self.env["KB_ACTOR"] = "Default writer"
        request = {"expect_revision": 1, "by": "First", "changes": [{"core": {"owner": "Shared owner"}}]}
        self.assertEqual(self.cli("write", "-", input=json.dumps(request))[0], 0)
        for writer in ("First", "Second", None):
            request = {"changes": [{"new": {"ref": "r", "kind": "observed_fact", "statement": "Sample", "title": "Sample"}}]}
            if writer:
                request["by"] = writer
            _, result = self.cli("write", "-", input=json.dumps(request))
            _, result = self.cli("read", "-", input=json.dumps({"ids": [result["ids"]["r"]]}))
            self.assertEqual(result["results"][0]["created_by"], writer or "Default writer")
        del self.env["KB_ACTOR"]
        _, result = self.cli("write", "-", input=json.dumps(request))
        self.assertEqual(result["error"]["code"], "actor_required")

    def test_options_choose_hosts_hooks_and_write_permission(self):
        self.installer("--no-codex", "--no-hook", "--allow-writes")
        self.assertFalse((self.project / ".agents").exists())
        self.assertFalse((self.project / ".codex").exists())
        settings = json.loads((self.project / ".claude" / "settings.local.json").read_text("utf-8"))
        self.assertNotIn("hooks", settings)
        self.assertIn("Bash(sh .fist-kb/fist-kb write:*)", settings["permissions"]["allow"])
        self.assertFalse([rule for rule in settings["permissions"]["allow"] if rule.startswith("mcp__")])
        self.installer("--no-claude")
        self.assertFalse((self.project / ".claude").exists())
        self.assertTrue((self.project / ".agents" / "skills" / "fist-kb" / "SKILL.md").is_file())

    def test_mcp_option_adds_and_removes_only_its_server_entries(self):
        installer = load_installer()
        self.add_user_settings()
        python = self.project / ".fist-kb" / "venv" / "bin" / "python"
        options = argparse.Namespace(claude=True, codex=True, hook=True, allow_writes=False, with_mcp=True,
                                     dry_run=False)
        with patch.dict(os.environ, self.env, clear=True), patch.object(installer, "create_venv", return_value=python):
            installer.install(self.project, options)
        run_py = str(self.project / ".fist-kb" / "run.py")
        server = json.loads((self.project / ".mcp.json").read_text("utf-8"))["mcpServers"]["fist-kb"]
        self.assertEqual(server, {"command": str(python), "args": [run_py, "mcp"]})
        config = tomllib.loads((self.project / ".codex" / "config.toml").read_text("utf-8"))
        self.assertEqual(config["mcp_servers"]["fist-kb"], {"command": str(python), "args": [run_py, "mcp"]})
        self.assertEqual(config["mcp_servers"]["other"], {"command": "foo"})
        self.assertIn("with MCP tools", (self.project / ".claude/skills/fist-kb/SKILL.md").read_text("utf-8"))
        local = self.project / ".claude" / "settings.local.json"
        allow = json.loads(local.read_text("utf-8"))["permissions"]["allow"]
        self.assertIn("mcp__fist-kb__kb_read", allow)
        self.assertIn("mcp__fist-kb__kb_status", allow)
        self.assertNotIn("mcp__fist-kb__kb_write", allow)
        options.allow_writes = True
        with patch.dict(os.environ, self.env, clear=True), patch.object(installer, "create_venv", return_value=python):
            installer.install(self.project, options)
        allow = json.loads(local.read_text("utf-8"))["permissions"]["allow"]
        self.assertIn("mcp__fist-kb__kb_write", allow)
        self.assertIn("Bash(sh .fist-kb/fist-kb write:*)", allow)
        options.allow_writes = False
        options.with_mcp = False
        with patch.dict(os.environ, self.env, clear=True):
            installer.install(self.project, options)
        self.assertFalse((self.project / ".mcp.json").exists())
        self.assertFalse([rule for rule in json.loads(local.read_text("utf-8"))["permissions"]["allow"]
                          if rule.startswith("mcp__")])
        self.assertEqual((self.project / ".codex" / "config.toml").read_text("utf-8"), self.user_toml)
        (self.project / ".mcp.json").write_text(json.dumps({"mcpServers": {"fist-kb": {"command": "other"}}}), "utf-8")
        options.with_mcp = True
        with patch.dict(os.environ, self.env, clear=True), patch.object(installer, "create_venv", return_value=python), \
                self.assertRaisesRegex(installer.InstallError, "different 'fist-kb' server"):
            installer.install(self.project, options)


if __name__ == "__main__":
    unittest.main()
