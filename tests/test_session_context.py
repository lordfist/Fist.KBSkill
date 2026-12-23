"""Session-start hook context: the orientation page that fits, nothing for unrelated projects, read-only."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv

from fist_kb.api import KnowledgeBase
from fist_kb.session_context import OUTPUT_LIMIT
from fist_kb.setup import CONFIG_NAME, configure

sys.path.insert(0, str(Path(__file__).resolve().parent))
from legacy_fixture import legacy_kb  # noqa: E402

REPOSITORY = Path(__file__).resolve().parents[1]


def snapshot(root):
    return {str(path.relative_to(root)): (None if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest())
            for path in sorted(root.rglob("*"))}


class SessionContextTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="session-context-", dir=os.environ.get("FIST_KB_TEST_TMP"))
        self.area = Path(fixture.name).resolve()

        def cleanup():
            fixture.cleanup()
            self.assertFalse(self.area.exists(), "Session-context fixture remained")

        self.addCleanup(cleanup)
        self.project = self.area / "Project č"
        self.project.mkdir()
        self.assertTrue(configure(self.project, "create", str(self.project))["ready"])
        self.kb = self.project / "KnowledgeBase"
        self.elsewhere = self.area / "unrelated"
        self.elsewhere.mkdir()
        self.env = dict(os.environ)
        for name in ("CLAUDE_PROJECT_DIR", "FIST_KB_ROOT"):
            self.env.pop(name, None)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"

    def core(self):
        """The stored core as orientation shows it: everything but the state-file hashes."""
        stored = json.loads((self.kb / "core.json").read_bytes())
        return {key: value for key, value in stored.items() if key != "state_files"}

    @staticmethod
    def shown_core(text):
        return json.loads(text.splitlines()[-1])["results"][0]["core"]

    def hook(self, *args, cwd=None, env=None):
        result = subprocess.run([sys.executable, "-X", "utf8", "-B", "-P", "-m", "fist_kb", "session-context",
                                 *map(str, args)], cwd=cwd or self.elsewhere, env=env or self.env,
                                capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr, result.stderr)
        return result.stdout

    def test_selected_project_receives_complete_orientation_within_hook_limit(self):
        before = snapshot(self.area)
        text = self.hook("--project", self.project)
        lines = text.splitlines()
        self.assertIn(f"Project: {self.project};", lines[0])
        self.assertIn("revision 1", lines[0])
        self.assertIn("The complete orientation", lines[1])
        orientation = json.loads(lines[-1])
        self.assertEqual((orientation["mode"], orientation["complete"]), ("orientation", True))
        self.assertEqual(self.shown_core(text), self.core())
        self.assertLessEqual(len(text.encode("utf-8")), OUTPUT_LIMIT)
        self.assertEqual(snapshot(self.area), before, "The session-start read changed files")

    def test_project_comes_from_argument_then_claude_project_dir_then_working_directory(self):
        expected = self.core()
        self.assertEqual(self.shown_core(self.hook(env={**self.env, "CLAUDE_PROJECT_DIR": str(self.project)})),
                         expected)
        self.assertEqual(self.shown_core(self.hook(cwd=self.project)), expected)
        self.assertEqual(self.hook("--project", self.elsewhere, cwd=self.project), "")

    def test_unconfigured_project_adds_nothing(self):
        before = snapshot(self.elsewhere)
        self.assertEqual(self.hook(), "")
        self.assertEqual(snapshot(self.elsewhere), before)

    def test_unusable_selection_gets_one_line_and_no_core(self):
        (self.elsewhere / CONFIG_NAME).write_text(json.dumps(
            {"format": 1, "project": str(self.project), "kb": str(self.kb)}), encoding="utf-8")
        foreign = self.hook()
        self.assertEqual(len(foreign.splitlines()), 1, foreign)
        self.assertIn("Run Fist KB setup", foreign)
        self.assertIn("replace=true", foreign)
        shutil.rmtree(self.kb)
        missing = self.hook("--project", self.project)
        self.assertEqual(len(missing.splitlines()), 1, missing)
        self.assertIn("unavailable", missing)

    def test_a_0_3_kb_gets_one_line_asking_for_migration(self):
        old = self.area / "Older project"
        old.mkdir()
        root = legacy_kb(old)
        before = snapshot(old)
        text = self.hook("--project", old)
        self.assertEqual(len(text.splitlines()), 1, text)
        self.assertIn("migrate", text)
        self.assertEqual(snapshot(old), before)
        self.assertTrue(root.is_dir())

    def test_a_forgotten_task_is_mentioned_at_session_start(self):
        kb = KnowledgeBase(self.kb)
        task = {"new": {"kind": "task", "title": "Naslov č", "statement": "Synthetic č. " * 90}}
        self.assertEqual(kb.write({"by": "fixture", "changes": [task] * 4})["outcome"], "committed")
        self.assertEqual(kb.write({"by": "fixture", "expect_revision": 2, "changes": [
            {"core": {"current_task": "TASK-0001"}}, {"status": {"id": "TASK-0001", "status": "completed"}}]})["outcome"],
            "committed")
        self.assertNotIn("stale_tasks", self.hook("--project", self.project))
        records = self.kb / "records.jsonl"
        rows = [{**json.loads(line), "updated_at": "2020-01-01T00:00:00+00:00"} for line in records.read_text("utf-8").splitlines()]
        records.write_bytes("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode())
        core = json.loads((self.kb / "core.json").read_bytes())
        core["state_files"]["records"] = hashlib.sha256(records.read_bytes()).hexdigest().upper()
        (self.kb / "core.json").write_text(json.dumps(core), encoding="utf-8")
        text = self.hook("--project", self.project)
        self.assertLessEqual(len(text.encode("utf-8")), OUTPUT_LIMIT)
        due = json.loads(text.splitlines()[-1])["reminders"]
        self.assertIn("TASK-0001 is completed", due["current_task"])
        self.assertEqual((due["stale_tasks"]["count"], due["stale_tasks"]["oldest"][0]["id"]), (3, "TASK-0002"))
        self.assertEqual(self.shown_core(text), self.core())

    def test_large_orientation_gets_a_first_page_within_the_limit(self):
        kb = KnowledgeBase(self.kb)
        changes = [{"new": {"ref": "t", "kind": "task", "title": "Ship the parser", "statement": "Ship it. " * 100,
                            "step": "review " * 60, "next": "fix the quoting bug " * 40, "stop": "owner approval"}},
                   {"core": {"current_task": "$t"}}, {"core": {"purpose": "Synthetic purpose. " * 30}}]
        changes += [{"new": {"ref": f"d{n}", "kind": "owner_decision", "title": f"Rule {n}",
                             "statement": "Standing rule. " * 60}} for n in range(10)]
        changes += [{"core": {"pin": [f"$d{n}" for n in range(10)]}}]
        changes += [{"log": {"id": "$t", "text": f"progress {n} " * 80}} for n in range(5)]
        self.assertTrue(kb.write({"by": "Synthetic regression", "changes": changes, "expect_revision": 1})["ok"])
        self.assertGreater(len(json.dumps(kb.read()).encode("utf-8")), OUTPUT_LIMIT)
        text = self.hook("--project", self.project)
        self.assertLessEqual(len(text.encode("utf-8")), OUTPUT_LIMIT)
        self.assertIn("revision 2", text.splitlines()[0])
        self.assertIn("first orientation page", text.splitlines()[1])
        page = json.loads(text.splitlines()[-1])
        self.assertFalse(page["complete"])
        self.assertEqual(page["results"][0]["core"], self.core())
        continued = kb.read({"continue": page["continue"]})
        self.assertTrue(continued["ok"], continued)

    def test_a_smaller_page_is_used_when_the_first_does_not_fit(self):
        # Long project and KB paths enlarge the text around the page; a lower limit stands in for them here.
        from unittest.mock import patch
        from fist_kb import session_context as hook
        kb = KnowledgeBase(self.kb)
        changes = [{"new": {"ref": f"d{n}", "kind": "owner_decision", "title": f"Rule {n}",
                            "statement": "Standing rule. " * 60}} for n in range(10)]
        changes += [{"core": {"pin": [f"$d{n}" for n in range(10)]}}]
        self.assertTrue(kb.write({"by": "Synthetic regression", "changes": changes, "expect_revision": 1})["ok"])
        limit = 3500
        self.assertGreater(len(json.dumps(kb.read({"budget": hook.BUDGETS[0]}), ensure_ascii=False,
                                          separators=(",", ":")).encode("utf-8")), limit)
        with patch.object(hook, "OUTPUT_LIMIT", limit):
            text = hook.session_context(self.project)
        self.assertLessEqual(len(text.encode("utf-8")), limit)
        page = json.loads(text.splitlines()[-1])
        self.assertEqual((page["mode"], page["complete"]), ("orientation", False))
        self.assertEqual(page["results"][0]["core"], self.core())

    def test_both_hosts_run_the_hook_at_start_resume_clear_and_compaction(self):
        def session_start(path):
            (group,) = json.loads((REPOSITORY / path).read_text(encoding="utf-8"))["hooks"]["SessionStart"]
            (hook,) = group["hooks"]
            return group["matcher"], hook

        for path in ("hooks/hooks.json", "hooks/codex-hooks.json"):
            matcher, _ = session_start(path)
            for source in ("startup", "resume", "clear", "compact"):
                self.assertRegex(source, f"^(?:{matcher})$")
            self.assertNotRegex("fork", f"^(?:{matcher})$")
        _, claude = session_start("hooks/hooks.json")
        self.assertEqual(claude["command"], "uv")
        self.assertIn("--offline", claude["args"], "The hook must never download")
        self.assertEqual(claude["args"][-2:], ["${CLAUDE_PLUGIN_ROOT}/scripts/launch.py", "session-context"])
        _, codex = session_start("hooks/codex-hooks.json")
        # Codex does not document the shell for hook commands; keep shell variable syntax out of it.
        self.assertNotRegex(codex["command"], r"[$%`]")
        self.assertNotIn("commandWindows", codex)
        self.assertIn("--offline", codex["command"])
        self.assertIn("'scripts', 'launch.py'", codex["command"])
        for manifest in ("plugin.json", ".codex-plugin/plugin.json"):
            data = json.loads((REPOSITORY / manifest).read_text(encoding="utf-8"))
            declared = data.get("extensions", {}).get("com.openai", {}).get("hooks", data.get("hooks"))
            self.assertEqual(declared, "./hooks/codex-hooks.json", manifest)

    def test_plugin_entries_start_the_python_launcher_through_uv_without_powershell(self):
        claude = json.loads((REPOSITORY / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        codex = json.loads((REPOSITORY / "mcp.json").read_text(encoding="utf-8"))
        for server, root in ((claude["mcpServers"]["fist-kb"], "${CLAUDE_PLUGIN_ROOT}"),
                             (codex["mcpServers"]["fist-kb"], "${PLUGIN_ROOT}")):
            self.assertEqual(server["command"], "uv")
            self.assertEqual(server["args"][-2:], [f"{root}/scripts/launch.py", "mcp"])
        for path in (".claude-plugin/plugin.json", "mcp.json", "hooks/hooks.json", "hooks/codex-hooks.json"):
            text = (REPOSITORY / path).read_text(encoding="utf-8").lower()
            self.assertNotIn("powershell.exe", text, path)
            self.assertNotIn(".ps1", text, path)
        self.assertEqual(sorted(p.name for p in (REPOSITORY / "scripts").iterdir() if p.suffix == ".ps1"), [])

    def test_launcher_hook_reads_only_the_runtime_the_launcher_prepared(self):
        runtime = self.area / "runtime"
        runtime.mkdir()
        fake_bin = self.area / "bin"
        fake_bin.mkdir()
        record = self.area / "uv-environment.txt"
        if os.name == "nt":
            uv = fake_bin / "uv.cmd"
            uv.write_text(f'@"{sys.executable}" -B -c "import os; from pathlib import Path; '
                          'Path(os.environ[\'FIST_KB_TEST_UV_RECORD\']).write_text('
                          'os.environ[\'UV_PROJECT_ENVIRONMENT\'], encoding=\'utf-8\')"\n', encoding="utf-8")
        else:
            uv = fake_bin / "uv"
            uv.write_text('#!/bin/sh\nprintf "%s" "$UV_PROJECT_ENVIRONMENT" > "$FIST_KB_TEST_UV_RECORD"\n', encoding="utf-8")
            uv.chmod(0o755)
        env = {**self.env, "PATH": f"{fake_bin}{os.pathsep}{self.env['PATH']}",
               "FIST_KB_RUNTIME_DIR": str(runtime), "FIST_KB_TEST_UV_RECORD": str(record)}

        def launch(mode, cwd):
            return subprocess.run([sys.executable, "-X", "utf8", "-B", str(REPOSITORY / "scripts" / "launch.py"), mode],
                                  cwd=cwd, env=env, capture_output=True, encoding="utf-8", timeout=120)

        quiet = launch("session-context", self.project)
        self.assertEqual((quiet.returncode, quiet.stdout), (0, ""), quiet.stderr)
        self.assertEqual(list(runtime.iterdir()), [], "The hook must not prepare a runtime")
        launched = launch("mcp", self.elsewhere)
        self.assertEqual(launched.returncode, 0, launched.stderr)
        environment = Path(record.read_text(encoding="utf-8"))
        self.assertTrue(environment.is_relative_to(runtime / "envs"), environment)
        python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if os.name == "nt":
            venv.EnvBuilder(with_pip=False).create(environment)
            env["PYTHONPATH"] = str(REPOSITORY / "src")  # The disposable interpreter has no installed package.
        else:
            python.parent.mkdir(parents=True)
            python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
            python.chmod(0o755)
        loaded = launch("session-context", self.project)
        self.assertEqual(loaded.returncode, 0, loaded.stderr)
        self.assertEqual(self.shown_core(loaded.stdout), self.core())

    @unittest.skipUnless(shutil.which("uv"), "needs uv")
    def test_hook_commands_as_written_stay_quiet_before_the_runtime_exists(self):
        runtime = self.area / "runtime"
        env = {**self.env, "FIST_KB_RUNTIME_DIR": str(runtime), "CLAUDE_PLUGIN_ROOT": str(REPOSITORY),
               "PLUGIN_ROOT": str(REPOSITORY), "CLAUDE_PROJECT_DIR": str(self.project)}
        (group,) = json.loads((REPOSITORY / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        args = [arg.replace("${CLAUDE_PLUGIN_ROOT}", str(REPOSITORY)) for arg in group["hooks"][0]["args"]]
        claude = subprocess.run([shutil.which("uv"), *args], cwd=self.project, env=env,
                                capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual((claude.returncode, claude.stdout), (0, ""), claude.stderr)
        (group,) = json.loads((REPOSITORY / "hooks/codex-hooks.json").read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        codex = subprocess.run(group["hooks"][0]["command"], shell=True, cwd=self.project, env=env,
                               capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual((codex.returncode, codex.stdout), (0, ""), codex.stderr)
        self.assertFalse(runtime.exists(), "The hook must not prepare a runtime")


if __name__ == "__main__":
    unittest.main()
