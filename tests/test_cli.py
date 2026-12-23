"""Portable public CLI regressions using only disposable, synthetic knowledge.

Run with `python -m unittest discover -s tests`. The package must be importable
(for source development set PYTHONPATH to src). No installer, agent role files,
network, model, optional PDF parser, or private corpus is needed.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest().upper()


def snapshot(root):
    return {str(path.relative_to(root)): (None if path.is_dir() else digest(path.read_bytes()))
            for path in sorted(root.rglob("*"))}


def new(kind="observed_fact", title="Observation", statement="A synthetic observation.", **fields):
    return {"new": {"kind": kind, "title": title, "statement": statement, **fields}}


STATE = ("core.json", "records.jsonl", "journal.jsonl", "sources.json")


class PublicCliTests(unittest.TestCase):
    def setUp(self):
        temporary_parent = Path(os.environ.get("FIST_KB_TEST_TMP", Path(__file__).resolve().parent)).resolve()
        area = tempfile.TemporaryDirectory(prefix="fist-kb-test-", dir=temporary_parent)
        self.area = Path(area.name).resolve()

        def cleanup():
            area.cleanup()
            self.assertFalse(self.area.exists(), "Disposable test directory was not removed")

        self.addCleanup(cleanup)
        self.project = self.area / "Project with spaces č"
        self.project.mkdir()
        self.kb = self.project / "KnowledgeBase"
        self.host = self.area / "unrelated working directory"
        self.host.mkdir()
        self.host_temp = self.area / "host-temp"
        self.host_temp.mkdir()
        self.env = dict(os.environ)
        for name in ("FIST_KB_ROOT", "KB_ACTOR", "SEED_KB_TEST_FAULT"):
            self.env.pop(name, None)
        self.env.update(PYTHONDONTWRITEBYTECODE="1", TMP=str(self.host_temp), TEMP=str(self.host_temp),
                        TMPDIR=str(self.host_temp))
        package = importlib.util.find_spec("fist_kb")
        self.assertIsNotNone(package, "Install the package or set PYTHONPATH to src")
        self.package_root = Path(next(iter(package.submodule_search_locations))).resolve()
        self.package_before = snapshot(self.package_root)
        self.command("init", self.project, "--purpose", "Synthetic regression KB", "--owner", "Tester")

    def tearDown(self):
        self.assertEqual(snapshot(self.package_root), self.package_before,
                         "A CLI operation changed installed package files or created bytecode")

    def process(self, *args, env=None, input=None):
        return subprocess.run([sys.executable, "-X", "utf8", "-B", "-m", "fist_kb", *map(str, args)],
                              cwd=self.host, env=env or self.env, capture_output=True,
                              encoding="utf-8", timeout=60, input=input)

    def command(self, *args, ok=True, env=None, input=None):
        result = self.process(*args, env=env, input=input)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr, result.stderr)
        try:
            return json.loads(result.stdout)
        except ValueError:
            self.fail(f"CLI did not return JSON: {result.stdout!r}; stderr={result.stderr!r}")

    def native(self, *args, root=None, ok=True, env=None):
        return self.command("--kb", root or self.kb, *args, ok=ok, env=env)

    def read(self, request=None, root=None, ok=True):
        return self.command("--kb", root or self.kb, "read", "-", ok=ok, input=json.dumps(request or {}))

    def write(self, request, root=None, ok=True):
        return self.command("--kb", root or self.kb, "write", "-", ok=ok,
                            input=json.dumps({"by": "Synthetic regression", **request}))

    def revision(self, root=None):
        return json.loads(((root or self.kb) / "core.json").read_bytes())["revision"]

    def state(self, root=None):
        return {name: ((root or self.kb) / name).read_bytes() for name in STATE}

    def test_empty_init_is_project_data_only_and_valid(self):
        core = json.loads((self.kb / "core.json").read_bytes())
        self.assertEqual((core["schema"], core["revision"]), ("seed-kb-8", 1))
        self.assertEqual(core["binding"]["root"], str(self.project.resolve()))
        self.assertEqual((core["purpose"], core["owner"]), ("Synthetic regression KB", "Tester"))
        self.assertEqual({p.name for p in self.project.iterdir()}, {"KnowledgeBase"})
        self.assertEqual({p.name for p in self.kb.iterdir()}, set(STATE))
        self.assertTrue(self.native("admin", "validate")["ok"])
        self.assertEqual(self.read({"query": "absent"})["matches"], 0)

    def test_explicit_selection_or_environment_is_required(self):
        before = snapshot(self.project)
        refused = self.command("read", ok=False)
        self.assertEqual(refused["error"]["code"], "invocation_failed")
        orientation = self.command("read", env={**self.env, "FIST_KB_ROOT": str(self.kb)})
        self.assertTrue(orientation["ok"])
        self.assertEqual(orientation["mode"], "orientation")
        self.assertEqual(snapshot(self.project), before)

    def test_project_selects_its_saved_kb_and_ignores_the_environment(self):
        other = self.area / "other"
        other.mkdir()
        self.command("init", other)
        refused = self.command("--project", self.project, "read", ok=False)
        self.assertEqual(refused["error"]["code"], "invocation_failed")
        self.assertIn("No KB is selected", refused["error"]["message"])
        self.assertEqual(list(self.project.glob(".fist-kb*")), [], "A refused read must not save a selection")
        setup = self.command("setup", self.project, "--mode", "existing", "--folder", self.project)
        self.assertTrue(setup["ready"], setup)
        env = {**self.env, "FIST_KB_ROOT": str(other / "KnowledgeBase")}
        written = self.command("--project", self.project, "write", "-", env=env,
                               input=json.dumps({"by": "Synthetic regression", "changes": [new(title="Via project")]}))
        self.assertEqual(written["outcome"], "committed", written)
        self.assertEqual(self.revision(), 2)
        self.assertEqual(self.revision(other / "KnowledgeBase"), 1, "FIST_KB_ROOT must not be used with --project")
        relative = subprocess.run([sys.executable, "-X", "utf8", "-B", "-m", "fist_kb", "--project", ".", "read", "-"],
                                  cwd=self.project, env=env, capture_output=True, encoding="utf-8", timeout=60,
                                  input=json.dumps({"query": "Via project"}))
        self.assertEqual(relative.returncode, 0, relative.stdout + relative.stderr)
        self.assertEqual(json.loads(relative.stdout)["matches"], 1)

    def test_project_is_exclusive_with_kb_and_limited_to_kb_commands(self):
        before = snapshot(self.project)
        both = self.command("--project", self.project, "--kb", self.kb, "read", ok=False)
        self.assertIn("not both", both["error"]["message"])
        for command in (["mcp"], ["init", self.area / "x"], ["setup-status", self.project]):
            refused = self.command("--project", self.project, *command, ok=False)
            self.assertIn("--project selects the KB", refused["error"]["message"])
        self.assertEqual(snapshot(self.project), before)

    def test_package_tool_identity_does_not_require_seed_provenance(self):
        before = snapshot(self.project)
        result = self.native("admin", "verify-tools")
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "ok")
        self.assertGreaterEqual(result["package"]["files_checked"], 10)
        self.assertEqual(result["kb_root"], str(self.kb.resolve()))
        self.assertEqual(snapshot(self.project), before)

    def test_init_refuses_existing_kb_without_replacing_any_bytes(self):
        self.write({"changes": [new(statement="Already owned knowledge")]})
        before = snapshot(self.project)
        self.command("init", self.project, ok=False)
        self.assertEqual(snapshot(self.project), before)

    def test_init_preserves_existing_project_and_role_files(self):
        other = self.area / "Existing project"
        other.mkdir()
        (other / "AGENTS.md").write_text("Existing project instructions.\n", encoding="utf-8")
        (other / "notes.txt").write_bytes(b"Original source bytes\r\n")
        before = {p.name: p.read_bytes() for p in other.iterdir()}
        self.command("init", other)
        for name, data in before.items():
            self.assertEqual((other / name).read_bytes(), data)
        self.assertFalse((other / ".SeedAnalyzer").exists())
        self.assertFalse((other / "CLAUDE.md").exists())

    def test_preview_is_read_only_until_confirmed_and_a_changed_kb_refuses_it(self):
        before = self.state()
        preview = self.write({"changes": [new(statement="Exact prospective value")], "preview": True})
        self.assertEqual(preview["outcome"], "preview")
        self.assertIn("Exact prospective value", json.dumps(preview))
        self.assertEqual(self.state(), before)
        self.write({"changes": [new(title="Intervening", statement="Another writer")]})
        stale = self.write({"confirm": preview["preview_id"]}, ok=False)
        self.assertEqual(stale["outcome"], "not_written")
        preview = self.write({"changes": [new(statement="Exact prospective value")], "preview": True})
        confirmed = self.write({"confirm": preview["preview_id"]})
        self.assertEqual((confirmed["outcome"], confirmed["revision"]), ("committed", 3))
        found = self.read({"ids": ["FACT-0002"]})["results"][0]
        self.assertEqual(found["statement"], "Exact prospective value")

    def test_held_write_lock_blocks_writes_and_prepare_but_not_reads(self):
        source = self.project / "source.md"
        source.write_bytes(b"# Synthetic source\nA small observation for lock testing.\n")
        self.write({"changes": [{"source": {"locator": {"type": "file", "path": str(source)}}}, new()]})
        lock = self.kb / ".write.lock"
        held = json_bytes({"pid": os.getpid(), "token": "synthetic-test-owner"})
        lock.write_bytes(held)
        before = self.state()
        self.assertTrue(self.read()["ok"])
        self.assertTrue(self.native("admin", "validate")["ok"])
        refused = self.write({"changes": [{"log": {"id": "FACT-0001", "text": "Blocked note"}}]}, ok=False)
        self.assertEqual((refused["outcome"], refused["error"]["code"]), ("not_written", "write_locked"))
        refused_preview = self.write({"changes": [new()], "preview": True}, ok=False)
        self.assertEqual(refused_preview["error"]["code"], "write_locked")
        refused_prepare = self.native("prepare", "SRC-0001", "--actor", "Synthetic regression", "--compact", ok=False)
        self.assertEqual(refused_prepare["error"]["code"], "write_locked")
        self.assertEqual(lock.read_bytes(), held)
        self.assertEqual(self.state(), before)
        # This test owns this synthetic lock; removing it is not stale-lock recovery.
        lock.unlink()
        self.write({"changes": [{"log": {"id": "FACT-0001", "text": "Allowed note"}}]})
        self.assertFalse(lock.exists(), "A successful write left its own write lock")
        self.native("prepare", "SRC-0001", "--actor", "Synthetic regression", "--compact")
        self.assertFalse(lock.exists(), "Successful source preparation left its own write lock")

    def test_replaced_values_go_to_history_and_long_logs_page_back_whole(self):
        notes = [f"Note {number} " + "detail " * 300 for number in range(7)]
        self.write({"changes": [new(statement="First answer")]
                    + [{"log": {"id": "FACT-0001", "text": note}} for note in notes]})
        revision = self.revision()
        self.write({"changes": [{"set": {"id": "FACT-0001", "fields": {"statement": "Corrected answer"}}}],
                    "expect_revision": revision})
        stale = self.write({"changes": [{"set": {"id": "FACT-0001", "fields": {"statement": "Stale edit"}}}],
                            "expect_revision": revision}, ok=False)
        self.assertEqual(stale["error"]["code"], "stale_target")
        result, parts = self.read({"ids": ["FACT-0001"], "log": "all", "history": True, "budget": 600}), []
        while True:
            self.assertTrue(result["ok"], result)
            parts.extend(result["results"])
            if result["complete"]:
                break
            result = self.read({"continue": result["continue"]})
        entries = {}
        for part in parts:
            if "log" in part:
                entries.setdefault(part["log"], []).append(part.get("text", ""))
        self.assertEqual(["".join(chunks) for _, chunks in sorted(entries.items())], notes)
        history = [part for part in parts if "history" in part]
        self.assertEqual([(part["field"], part["value"]) for part in history], [("statement", "First answer")])
        current = [part for part in parts if part.get("id") == "FACT-0001" and "statement" in part]
        self.assertEqual(current[0]["statement"], "Corrected answer")

    def test_route_lead_keeps_authored_order(self):
        self.write({"changes": [new(title="First record", ref="a", topics=["guide"]),
                                new(title="Second record", ref="b", topics=["guide"]),
                                {"core": {"route": {"topic": "guide", "about": "Synthetic guide", "lead": ["$b", "$a"]}}}],
                    "expect_revision": 1})
        view = self.read({"topic": "guide"})
        self.assertEqual([part["id"] for part in view["results"] if "id" in part][:2], ["FACT-0002", "FACT-0001"])

    def test_two_roots_and_unrelated_working_directory_stay_isolated(self):
        other = self.area / "Second project"
        other.mkdir()
        self.command("init", other)
        other_kb = other / "KnowledgeBase"
        self.write({"changes": [new(statement="Project alpha only")]})
        self.write({"changes": [new(statement="Project beta only")]}, root=other_kb)
        beta_before = self.state(other_kb)
        self.assertEqual(self.read({"ids": ["FACT-0001"]})["results"][0]["statement"], "Project alpha only")
        self.assertEqual(self.read({"ids": ["FACT-0001"]}, root=other_kb)["results"][0]["statement"],
                         "Project beta only")
        self.write({"changes": [{"set": {"id": "FACT-0001", "fields": {"statement": "Project alpha changed"}}}],
                    "expect_revision": 2})
        self.assertEqual(self.state(other_kb), beta_before)
        self.assertEqual(list(self.host.iterdir()), [])

    def test_working_directory_modules_do_not_shadow_engine_imports(self):
        # A console script or MCP server keeps its working directory off sys.path, but a
        # `python -m` child would prepend it. A project folder holding json.py must not
        # replace the standard library in any CLI, API or guest child process.
        (self.host / "json.py").write_text('raise SystemExit("planted json.py was imported")\n', encoding="utf-8")

        def run(*args, env=None, input=None):
            result = subprocess.run([sys.executable, "-X", "utf8", "-B", "-P", *map(str, args)],
                                    cwd=self.host, env=env or self.env, capture_output=True,
                                    encoding="utf-8", timeout=60, input=input)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("planted", result.stdout + result.stderr)
            return json.loads(result.stdout)

        self.assertTrue(run("-m", "fist_kb", "--kb", self.kb, "admin", "validate")["ok"])
        written = run("-m", "fist_kb", "--kb", self.kb, "write", "-",
                      input=json.dumps({"by": "Synthetic regression", "changes": [new()]}))
        self.assertEqual(written["outcome"], "committed")
        api = run("-c", "import json, sys\nfrom fist_kb.api import KnowledgeBase\nkb = KnowledgeBase(sys.argv[1])\n"
                  "w = kb.write({'by': 'Synthetic regression', 'changes': [{'log': {'id': 'FACT-0001', 'text': 'x'}}]})\n"
                  "print(json.dumps({'write': w, 'read': kb.read({'ids': ['FACT-0001']})}))", self.kb)
        self.assertEqual(api["write"]["outcome"], "committed", api)
        self.assertEqual(api["read"]["revision"], 3)
        self.assertTrue(run("-m", "fist_kb", "--kb", self.kb, "guest", "info")["ok"])

    def test_data_tools_directory_is_never_used_as_runtime_code(self):
        self.write({"changes": [new(statement="Package implementation is selected")]})
        data_tools = self.kb / "tools"
        data_tools.mkdir()
        sentinel = data_tools / "kb_store.py"
        sentinel.write_text("This is synthetic data, not valid Python source.\n", encoding="utf-8")
        before = sentinel.read_bytes()
        self.assertEqual(self.read({"ids": ["FACT-0001"]})["results"][0]["statement"],
                         "Package implementation is selected")
        self.assertEqual(self.write({"changes": [{"log": {"id": "FACT-0001", "text": "Still the package"}}]})["outcome"],
                         "committed")
        self.assertTrue(self.native("guest", "info")["ok"])
        self.assertEqual(sentinel.read_bytes(), before)

    def test_copy_does_not_silently_rebind_an_existing_kb(self):
        target = self.area / "Copied project"
        target.mkdir()
        copy_kb = target / "KnowledgeBase"
        shutil.copytree(self.kb, copy_kb)
        before = snapshot(copy_kb)
        refused = self.native("admin", "validate", root=copy_kb, ok=False)
        self.assertTrue(any("binding.root" in error for error in refused["errors"]), refused)
        self.assertEqual(self.read(root=copy_kb, ok=False)["error"]["code"], "invalid_state")
        written = self.command("--kb", copy_kb, "write", "-", ok=False,
                               input=json.dumps({"by": "Synthetic regression", "changes": [new()]}))
        self.assertEqual(written["outcome"], "not_written")
        self.assertEqual(snapshot(copy_kb), before)

    def test_guest_reads_are_fingerprinted_and_write_nothing(self):
        self.write({"changes": [new(statement="Guest-visible observation", limits="Still part of the fingerprint")]})
        stored = self.native("admin", "export")["records"][0]
        before = snapshot(self.project)
        info = self.native("guest", "info")
        found = self.native("guest", "read", json.dumps({"query": "Guest-visible"}))
        selected = self.native("guest", "read", json.dumps({"ids": ["FACT-0001"], "fields": ["statement"]}))
        self.assertTrue(info["ok"])
        self.assertEqual((info["interface_version"], info["owner"], info["kb_revision"]), (2, "Tester", 2))
        self.assertEqual(info["kb_root"], str(self.kb.resolve()))
        self.assertEqual(selected["result"]["results"][0]["statement"], "Guest-visible observation")
        expected = digest(json_bytes(stored))
        self.assertEqual(selected["record_fingerprints"]["FACT-0001"], expected)
        self.assertEqual(found["record_fingerprints"]["FACT-0001"], expected)
        self.assertEqual(snapshot(self.project), before)

    def test_guest_refusals_are_distinct_and_change_nothing(self):
        before = self.state()
        self.native("guest", "write", "{}", ok=False)
        invalid = self.native("guest", "read", "not json", ok=False)
        self.assertEqual(invalid["result"]["error"]["category"], "invalid_request")
        unknown = self.native("guest", "read", json.dumps({"frobnicate": True}), ok=False)
        self.assertEqual(unknown["result"]["error"]["code"], "request_invalid")
        self.assertEqual(self.state(), before)
        self.write({"changes": [{"core": {"guest_reads": False}}], "expect_revision": 1})
        disabled = self.native("guest", "info", ok=False)
        self.assertEqual(disabled["result"]["error"]["code"], "guest_access_disabled")
        path = self.kb / "records.jsonl"
        path.write_bytes(path.read_bytes() + b"\n")
        inconsistent = self.state()
        result = self.native("guest", "info", ok=False)
        self.assertEqual(result["result"]["error"]["category"], "inconsistent_state")
        self.assertEqual(self.state(), inconsistent)

    def test_source_preparation_is_explicit_and_bound_to_registered_bytes(self):
        original = self.project / "observation.md"
        data = b"# Synthetic source\n\nThe sample component uses a turquoise label.\n"
        original.write_bytes(data)
        self.write({"changes": [{"source": {"ref": "s", "locator": {"type": "file", "path": str(original)},
                                            "title": "Synthetic observation"}},
                                new(statement="The label colour was observed.", sources=["$s"])]})
        before = self.state()
        self.native("prepare", "inspect", original, "--compact")
        self.assertEqual(self.state(), before)
        prepared = self.native("prepare", "prepare", "SRC-0001", "--actor", "Synthetic regression", "--compact")
        self.assertEqual(prepared["outcome"], "committed", prepared)
        self.assertEqual(original.read_bytes(), data)
        self.assertTrue(self.native("prepare", "verify", "SRC-0001", "--compact")["ok"])
        evidence = [part for part in self.read({"query": "turquoise"})["results"] if "evidence" in part]
        self.assertEqual(evidence[0]["evidence"], "SRC-0001")
        original.write_bytes(b"Changed synthetic source, requiring a new source version.\n")
        self.native("prepare", "verify", "SRC-0001", "--compact", ok=False)
        deep = self.native("admin", "validate", "--deep", ok=False)
        self.assertEqual(deep["sources"]["changed"], ["SRC-0001"])

    def test_sources_outside_the_binding_root_are_refused(self):
        outside = self.area / "outside.txt"
        outside.write_text("Not inside the project.\n", encoding="utf-8")
        before = self.state()
        refused = self.write({"changes": [{"source": {"locator": {"type": "file", "path": str(outside)}}}]}, ok=False)
        self.assertEqual(refused["outcome"], "not_written")
        self.assertEqual(self.state(), before)
        inspection = self.native("prepare", "inspect", outside, "--compact", ok=False)
        self.assertFalse(inspection["ok"])

    def kb_files(self):
        """Without the empty lock file that the first write leaves."""
        return {path.name for path in self.kb.iterdir()} - {".commit.lock"}

    VIEWER = ("kb-viewer.html", "kb-viewer-server.py")
    LAUNCHER = "open-kb-viewer.cmd" if os.name == "nt" else "open-kb-viewer.sh"

    def test_viewer_is_off_until_installed(self):
        self.write({"changes": [new(title="No viewer yet")]})
        self.assertEqual(self.kb_files(), set(STATE))
        status = self.native("admin", "viewer", "status")
        self.assertEqual((status["enabled"], status["files"]["kb-viewer-server.py"]), (False, False))
        refused = self.native("admin", "viewer", "refresh", ok=False)
        self.assertEqual(refused["error"]["code"], "viewer_not_installed")

    def test_viewer_install_adds_page_server_and_launcher_and_writes_add_nothing(self):
        before = self.state()
        installed = self.native("admin", "viewer", "install")
        self.assertEqual(self.state(), before, "installing the viewer must not change the KB state")
        added = {*self.VIEWER, self.LAUNCHER}
        self.assertEqual(sorted(installed["updated"]), sorted(added))
        self.assertEqual(Path(installed["launcher"]), self.kb / self.LAUNCHER)
        self.assertEqual(self.kb_files(), {*STATE, *added}, "only this system's launcher")
        self.assertTrue((self.kb / "kb-viewer.html").read_bytes().startswith(b"<!doctype html>"))
        written = self.write({"changes": [new(title="Viewer reads the live files")]})
        self.assertEqual(written["outcome"], "committed")
        self.assertNotIn("warnings", written)
        self.assertEqual(self.kb_files(), {*STATE, *added}, "a write generates no viewer files")
        self.assertTrue(self.native("admin", "validate")["ok"])
        self.assertEqual(self.native("admin", "viewer", "refresh")["updated"], [])
        (self.kb / "kb-viewer.html").write_bytes(b"old page")
        self.assertEqual(self.native("admin", "viewer", "refresh")["updated"], ["kb-viewer.html"])
        kept = self.state()
        removed = self.native("admin", "viewer", "remove")
        self.assertEqual(sorted(removed["removed"]), sorted(added))
        self.assertEqual(self.kb_files(), set(STATE))
        self.assertEqual(self.state(), kept)

    def test_viewer_launchers_try_this_python_first_and_refresh_keeps_both(self):
        self.native("admin", "viewer", "install")
        other = "open-kb-viewer.sh" if os.name == "nt" else "open-kb-viewer.cmd"
        (self.kb / other).write_bytes(b"")  # the KB folder was also opened on the other system
        self.assertEqual(self.native("admin", "viewer", "refresh")["updated"], [other])
        script = (self.kb / "open-kb-viewer.sh").read_text("utf-8")
        self.assertTrue(script.startswith("#!/bin/sh\n") and "\r" not in script)
        self.assertIn('"$here/kb-viewer-server.py" "$@"', script)
        batch = (self.kb / "open-kb-viewer.cmd").read_bytes()
        self.assertTrue(batch.isascii() and batch.startswith(b"@echo off\r\n"), batch[:40])
        self.assertNotIn(b"\n", batch.replace(b"\r\n", b""))
        self.assertIn(b'set "FIST_KB_VIEWER=%~dp0kb-viewer-server.py"', batch)
        launcher = (self.kb / self.LAUNCHER).read_bytes().decode("utf-8")
        self.assertIn(sys.executable, launcher, "the Python running Fist KB is tried before python3/py/python")

    def serve(self, *args):
        """Start the viewer the way a user does (the launcher; on Windows its server directly)."""
        launch = ([sys.executable, "-B", self.kb / "kb-viewer-server.py"] if os.name == "nt"
                  else ["sh", self.kb / "open-kb-viewer.sh"])
        process = subprocess.Popen([*map(str, launch), "--no-browser", *args], cwd=self.host, env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")

        def stop():
            process.terminate()
            process.communicate(timeout=30)

        self.addCleanup(stop)
        line = process.stdout.readline()
        self.assertIn("http://127.0.0.1:", line, process.stderr.read() if process.poll() is not None else line)
        return process, line.split()[-1]

    def fetch(self, url, method="GET", host=None):
        import urllib.error
        import urllib.request
        request = urllib.request.Request(url, method=method, headers={"Host": host} if host else {})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, response.headers, response.read(), response.url
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read(), url

    def test_viewer_server_serves_the_kb_folder_to_this_computer_only(self):
        self.native("admin", "viewer", "install")
        original = self.project / "viewer-source.md"
        original.write_bytes(b"# Synthetic source\n\nThe viewer shows a magenta label.\n")
        self.write({"changes": [{"source": {"ref": "s", "locator": {"type": "file", "path": str(original)}}},
                                new(statement="Cites it.", sources=["$s"])]})
        prepared = self.native("prepare", "prepare", "SRC-0001", "--actor", "Synthetic regression", "--compact")
        self.assertEqual(prepared["outcome"], "committed", prepared)
        (self.project / "secret.txt").write_text("outside the KB folder\n", encoding="utf-8")
        process, url = self.serve()
        base = url.rsplit("/", 1)[0]
        status, headers, body, _ = self.fetch(url)
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"<!doctype html>"))
        self.assertEqual((headers["Content-Type"], headers["Cache-Control"]), ("text/html; charset=utf-8", "no-store"))
        for name in (*STATE, "prepared/SRC-0001.jsonl"):
            self.assertEqual(self.fetch(f"{base}/{name}")[2], (self.kb / name).read_bytes(), name)
        self.assertEqual(self.fetch(base + "/")[3], url, "the root opens the page")
        for path in ("/prepared/", "/../secret.txt", "/%2e%2e/secret.txt"):
            self.assertEqual(self.fetch(base + path)[0], 404, path)
        if os.name != "nt":
            (self.kb / "escape.txt").symlink_to(self.project / "secret.txt")
            self.assertEqual(self.fetch(base + "/escape.txt")[0], 404, "a link out of the folder is not followed")
            (self.kb / "escape.txt").unlink()
        self.assertEqual(self.fetch(url, host="attacker.example")[0], 403, "DNS rebinding: other host names refused")
        self.assertEqual(self.fetch(url, method="POST")[0], 501)
        again = subprocess.run([sys.executable, "-B", str(self.kb / "kb-viewer-server.py"), "--no-browser"],
                               cwd=self.host, env=self.env, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn(f"already running: {url}", again.stdout)
        self.assertIsNone(process.poll())

if __name__ == "__main__":
    unittest.main(verbosity=2)
