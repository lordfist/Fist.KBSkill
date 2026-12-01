"""Folder setup, cancellation, preserved existing data, project isolation and 0.3.x migration."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fist_kb.api import KnowledgeBase, LegacyKnowledgeBase
from fist_kb.initialize import initialize
from fist_kb.setup import configure, status, read_binding

sys.path.insert(0, str(Path(__file__).resolve().parent))
from legacy_fixture import legacy_kb  # noqa: E402

STATE = ("core.json", "records.jsonl", "journal.jsonl", "sources.json")


class SetupTests(unittest.TestCase):
    def setUp(self):
        actor = patch.dict(os.environ, {"KB_ACTOR": "regression"})  # the host names the writer
        actor.start()
        self.addCleanup(actor.stop)
        self.fixture = tempfile.TemporaryDirectory(prefix="setup-", dir=os.environ.get("FIST_KB_TEST_TMP"))
        self.addCleanup(self.fixture.cleanup)
        self.area = Path(self.fixture.name).resolve()
        self.project = self.area / "project č"
        self.project.mkdir()
        self.storage = self.area / "data č"
        self.storage.mkdir()

    def test_create_and_recover_binding_without_environment(self):
        self.assertFalse(status(self.project)["ready"])
        result = configure(self.project, "create", str(self.storage), allow_separate_store=True)
        self.assertTrue(result["ready"])
        self.assertEqual(read_binding(self.project), self.storage / "KnowledgeBase")
        self.assertTrue(status(self.project)["ready"])
        self.assertFalse(result["migration_performed"])
        self.assertFalse((self.project / "AGENTS.md").exists())

    def test_existing_selection_does_not_change_knowledge(self):
        initialize(self.storage)
        kb = self.storage / "KnowledgeBase"
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in kb.iterdir() if p.is_file()}
        result = configure(self.project, "existing", str(kb), allow_separate_store=True)
        self.assertTrue(result["ready"])
        self.assertFalse(result["created"])
        self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in kb.iterdir() if p.is_file()})

    def test_cancel_is_a_noop(self):
        with patch("fist_kb.setup.choose_directory", return_value=None):
            result = configure(self.project, "create")
        self.assertTrue(result["cancelled"])
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertEqual(list(self.storage.iterdir()), [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "a desktop session elsewhere would open a real dialog")
    def test_without_a_desktop_the_picker_asks_for_the_folder_in_chat(self):
        headless = {key: value for key, value in os.environ.items() if key not in {"DISPLAY", "WAYLAND_DISPLAY"}}
        with patch.dict(os.environ, headless, clear=True), self.assertRaisesRegex(ValueError, "Supply the folder in chat"):
            configure(self.project, "create")
        self.assertEqual(list(self.project.iterdir()), [])

    def test_two_projects_keep_distinct_selections_and_switch_is_explicit(self):
        second = self.area / "second"
        second.mkdir()
        configure(self.project, "create", str(self.storage), allow_separate_store=True)
        configure(second, "create", str(second))
        first_binding = read_binding(self.project)
        with self.assertRaisesRegex(ValueError, "already has a KB"):
            configure(self.project, "existing", str(second))
        self.assertEqual(read_binding(self.project), first_binding)
        self.assertNotEqual(read_binding(second), first_binding)
        configure(self.project, "existing", str(second), replace=True, allow_separate_store=True)
        self.assertEqual(read_binding(self.project), read_binding(second))
        self.assertTrue(first_binding.is_dir())

    def test_create_never_replaces_existing_data(self):
        initialize(self.storage)
        with self.assertRaisesRegex(ValueError, "already exists"):
            configure(self.project, "create", str(self.storage), allow_separate_store=True)
        self.assertFalse((self.project / ".fist-kb.json").exists())

    def test_legacy_tools_are_not_silently_adopted(self):
        initialize(self.storage)
        (self.storage / "KnowledgeBase" / "tools").mkdir()
        with self.assertRaisesRegex(ValueError, "evolved Seed"):
            configure(self.project, "existing", str(self.storage), allow_separate_store=True)
        self.assertFalse((self.project / ".fist-kb.json").exists())

    def test_moved_or_damaged_binding_does_not_fall_back(self):
        configure(self.project, "create", str(self.storage), allow_separate_store=True)
        path = self.project / ".fist-kb.json"
        data = json.loads(path.read_text())
        data["project"] = str(self.storage)
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "another project"):
            status(self.project)

    def test_missing_target_can_be_replaced_explicitly(self):
        configure(self.project, "create", str(self.storage), allow_separate_store=True)
        original = self.storage / "KnowledgeBase"
        retained = self.storage / "retained"
        original.rename(retained)
        alternate = self.area / "alternate"
        alternate.mkdir()
        with self.assertRaises(OSError):
            status(self.project)
        value = configure(self.project, "create", str(alternate), replace=True, allow_separate_store=True)
        self.assertTrue(value["ready"])
        self.assertTrue(retained.is_dir())


    def test_separate_store_requires_explicit_acknowledgement(self):
        result = configure(self.project, "create", str(self.storage))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "storage_scope_confirmation_required")
        self.assertEqual(result["evidence_root"], str(self.storage))
        self.assertEqual(list(self.storage.iterdir()), [])
        self.assertFalse((self.project / ".fist-kb.json").exists())
        result = configure(self.project, "create", str(self.storage), allow_separate_store=True)
        self.assertTrue(result["memory_service_ready"])
        self.assertEqual(result["storage_mode"], "separate_store")
        self.assertEqual(result["workflow_activation"], "requires_operating_skill")
        self.assertEqual(status(self.project)["evidence_root"], str(self.storage))

    def test_project_store_reports_its_real_boundary(self):
        result = configure(self.project, "create", str(self.project))
        self.assertTrue(result["ready"])
        self.assertEqual(result["storage_mode"], "project")
        self.assertTrue(result["project_evidence_root_matches"])
        self.assertEqual(result["evidence_root"], str(self.project))

    def test_separate_store_enforces_source_registration_and_preparation_boundary(self):
        configure(self.project, "create", str(self.storage), allow_separate_store=True)
        root = read_binding(self.project)
        api = KnowledgeBase(root)
        external = self.project / "source.cs"
        inside = self.storage / "evidence.cs"
        external.write_text("// project source\n", encoding="utf-8")
        inside.write_text("// explicitly in the store evidence root\n", encoding="utf-8")
        canonical = {name: (root / name).read_bytes() for name in STATE}
        def register(path):
            return api.write({"by": "fixture", "note": "Synthetic source boundary check",
                              "changes": [{"source": {"locator": {"type": "file", "path": str(path)}}}]})
        rejected = register(external)
        self.assertEqual(rejected["outcome"], "not_written", rejected)
        self.assertEqual(canonical, {name: (root / name).read_bytes() for name in canonical})
        inspection = api.run(["prepare", "inspect", str(external), "--compact"])
        self.assertFalse(inspection.get("ok", True), inspection)
        result = register(inside)
        self.assertEqual(result["outcome"], "committed", result)
        prepared = api.run(["prepare", "prepare", "SRC-0001", "--actor", "fixture", "--compact"])
        self.assertTrue(prepared.get("ok"), prepared)
        verified = api.run(["prepare", "verify", "SRC-0001", "--compact"])
        self.assertTrue(verified.get("ok"), verified)


    def test_a_0_3_kb_is_reported_and_migrated_into_a_sibling_folder(self):
        old = legacy_kb(self.project)
        before = {path.name: path.read_bytes() for path in old.iterdir() if path.is_file()}
        reported = status(self.project)
        self.assertEqual((reported["ok"], reported["code"]), (False, "v07_kb_requires_migration"))
        self.assertEqual(reported["migration_target"], str(self.project / "KnowledgeBase.v08"))
        with self.assertRaises(LegacyKnowledgeBase):
            KnowledgeBase(old)
        existing = configure(self.project, "existing", str(self.project), replace=True)
        self.assertEqual((existing["ok"], existing["code"]), (False, "v07_kb_requires_migration"))
        with self.assertRaisesRegex(ValueError, "needs by"):
            configure(self.project, "migrate")
        migrated = configure(self.project, "migrate", by="fixture")
        self.assertTrue(migrated["ready"], migrated)
        self.assertTrue(migrated["migration_performed"])
        target = self.project / "KnowledgeBase.v08"
        self.assertEqual(read_binding(self.project), target)
        self.assertEqual(migrated["evidence_root"], str(self.project))
        self.assertTrue(status(self.project)["ready"])
        orientation = KnowledgeBase(target).read()
        core = orientation["results"][0]["core"]
        self.assertEqual((core["purpose"], core["binding"]["root"]), ("", str(self.project)))
        self.assertEqual({path.name: path.read_bytes() for path in old.iterdir() if path.is_file()}, before)
        with self.assertRaisesRegex(ValueError, "already uses the current layout"):
            configure(self.project, "migrate", str(target), by="fixture")

    def test_a_failed_migration_selects_nothing_and_leaves_no_folder(self):
        old = legacy_kb(self.project)
        records = old / "records.jsonl"
        records.write_bytes(records.read_bytes() + b"\n")
        before = (self.project / ".fist-kb.json").read_bytes()
        failed = configure(self.project, "migrate", by="fixture")
        self.assertFalse(failed["ok"], failed)
        self.assertEqual(failed["migration"]["error"]["code"], "old_kb_inconsistent")
        self.assertFalse(failed["target_left_for_inspection"])
        self.assertFalse((self.project / "KnowledgeBase.v08").exists())
        self.assertEqual((self.project / ".fist-kb.json").read_bytes(), before)

    def test_migration_never_overwrites_an_existing_target(self):
        legacy_kb(self.project)
        occupied = self.project / "KnowledgeBase.v08"
        occupied.mkdir()
        (occupied / "keep.txt").write_text("user data\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "already exists"):
            configure(self.project, "migrate", by="fixture")
        self.assertEqual((occupied / "keep.txt").read_text(encoding="utf-8"), "user data\n")


if __name__ == "__main__":
    unittest.main()
