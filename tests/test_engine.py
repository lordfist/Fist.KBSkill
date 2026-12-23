"""Engine tests (operations, history, paging, revisions, faults, request IDs, tool identity, orientation, migration,
sources and guest reads) through the public fist-kb CLI.

Each test initializes a disposable KB with `fist-kb init` and calls `fist-kb --kb KB read|write|admin|prepare|guest`
as a separate process, the way a host does; requests travel on stdin. Cleanup is registered at creation.
Run with `python -m unittest discover -s tests` (set PYTHONPATH to src for a source checkout).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "fist_kb"


def temporary_parent() -> Path:
    return Path(os.environ.get("FIST_KB_TEST_TMP", Path(__file__).resolve().parent)).resolve()


class KB:
    def __init__(self, test: unittest.TestCase, init: bool = True):
        temp = tempfile.TemporaryDirectory(prefix="fist-kb-engine-", dir=temporary_parent())
        test.addCleanup(self._cleanup, temp)
        self.root = Path(temp.name) / "root"
        self.root.mkdir()
        self.kb = self.root / "KnowledgeBase"
        self.env = {**os.environ, "KB_ACTOR": "test", "PYTHONDONTWRITEBYTECODE": "1"}
        self.env.pop("SEED_KB_TEST_FAULT", None)
        self.env.pop("FIST_KB_ROOT", None)
        self.seen: int | None = None
        if init:
            result = self.run("init", self.root, "--purpose", "Synthetic test KB", "--owner", "Owner")
            assert result["ok"], result
            self.seen = 1
        else:
            self.kb.mkdir()

    @staticmethod
    def _cleanup(temp: tempfile.TemporaryDirectory) -> None:
        path = Path(temp.name)
        temp.cleanup()
        assert not path.exists()

    def run(self, *args, env: dict[str, str] | None = None, input: str | None = None) -> dict:
        process = subprocess.run([sys.executable, "-X", "utf8", "-B", "-m", "fist_kb", *map(str, args)],
                                 capture_output=True, text=True, encoding="utf-8", env=env or self.env,
                                 input=input, timeout=120)
        assert process.returncode in {0, 1}, process.stdout + process.stderr
        return json.loads(process.stdout)

    def cli(self, *args, env: dict[str, str] | None = None) -> dict:
        return self.run("--kb", self.kb, *args, env=env)

    def read(self, request: dict | None = None) -> dict:
        result = self.run("--kb", self.kb, "read", "-", input=json.dumps(request or {}))
        self.seen = result.get("revision", self.seen)
        return result

    def write(self, request: dict, env: dict[str, str] | None = None, host: bool = True) -> dict:
        """Like a host: pass the last revision returned to this caller, never simply the latest."""
        if host and self.seen is not None and "confirm" not in request:
            request = {"expect_revision": self.seen, **request}
        result = self.run("--kb", self.kb, "write", "-", env=env, input=json.dumps(request))
        if result.get("outcome") in {"committed", "preview"}:
            self.seen = result.get("revision", self.seen)
        return result

    def engine_script(self, script: str, *args: str) -> dict:
        """Run Python against this KB's engine modules in a child process (for fault and check substitution)."""
        process = subprocess.run([sys.executable, "-X", "utf8", "-B", "-c", script, *args], capture_output=True,
                                 text=True, encoding="utf-8", env={**self.env, "FIST_KB_ROOT": str(self.kb)},
                                 timeout=120)
        assert process.returncode == 0, process.stdout + process.stderr
        return json.loads(process.stdout)

    def state_bytes(self) -> dict[str, bytes]:
        return {name: (self.kb / name).read_bytes() for name in ("core.json", "records.jsonl", "journal.jsonl", "sources.json")}

    def import_state(self, file: str, data: bytes) -> None:
        """Simulate state that this version would not write: put it there directly and recommit the hash."""
        (self.kb / file).write_bytes(data)
        core = json.loads((self.kb / "core.json").read_text(encoding="utf-8"))
        core["state_files"][file.split(".")[0]] = hashlib.sha256(data).hexdigest().upper()
        (self.kb / "core.json").write_text(json.dumps(core, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def import_records(self, rows: list[dict]) -> None:
        """Simulate migrated records, which may exceed the limits."""
        self.import_state("records.jsonl", "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                                                   for row in rows).encode())

    def all_parts(self, request: dict) -> list[dict]:
        parts, result = [], self.read(request)
        while True:
            assert result["ok"], result
            parts.extend(result["results"])
            if result["complete"]:
                return parts
            result = self.read({"continue": result["continue"]})


def changed_package(test: unittest.TestCase, kb: KB, name: str = "kb_read.py") -> dict[str, str]:
    """A disposable copy of the package with one engine file changed; returns an environment that runs it."""
    temp = tempfile.TemporaryDirectory(prefix="fist-kb-package-", dir=temporary_parent())
    test.addCleanup(KB._cleanup, temp)
    copy = Path(temp.name) / "fist_kb"
    shutil.copytree(PACKAGE, copy, ignore=shutil.ignore_patterns("__pycache__"))
    with (copy / "_engine" / name).open("a", encoding="utf-8") as handle:
        handle.write("\n# changed\n")
    return {**kb.env, "PYTHONPATH": os.pathsep.join([temp.name, *filter(None, [kb.env.get("PYTHONPATH")])])}


def new(kind: str, title: str, statement: str, **fields) -> dict:
    return {"new": {"kind": kind, "title": title, "statement": statement, **fields}}


class OperationsTest(unittest.TestCase):
    """Every operation works; every refusal names its code and hint and leaves the state bytes unchanged."""

    def test_operations(self):
        kb = KB(self)
        result = kb.write({"changes": [
            new("task", "Import supplier files", "Import the September supplier CSV files.", ref="t", step="parse",
                next="map columns", stop="report to the owner"),
            new("owner_decision", "Semicolons", "Supplier files use semicolons.", ref="d", quote="They use ;",
                topics=["suppliers"]),
            new("open_question", "Encoding?", "Which encoding do the files use?", ref="q", options=["UTF-8", "CP1250"]),
            {"set": {"id": "$t", "fields": {"rules": ["$d"]}}},
            {"core": {"current_task": "$t"}},
            {"core": {"route": {"topic": "suppliers", "about": "supplier imports", "lead": ["$d"]}}},
            {"core": {"pin": ["$d"]}},
            {"log": {"id": "$t", "text": "Parsed 12 files."}},
            {"add": {"id": "$t", "field": "topics", "items": ["suppliers", "imports"]}},
        ]})
        self.assertEqual(result["outcome"], "committed", result)
        self.assertEqual(result["ids"], {"t": "TASK-0001", "d": "DEC-0001", "q": "Q-0001"})
        result = kb.write({"changes": [
            new("owner_decision", "Comma after all", "Supplier files use commas.", ref="n"),
            {"status": {"id": "DEC-0001", "status": "superseded", "by": "$n", "reason": "Owner corrected it."}},
            {"remove": {"id": "TASK-0001", "field": "topics", "items": ["imports", "absent"]}},
            {"set": {"id": "Q-0001", "fields": {"resolution": {"note": "UTF-8", "ids": ["$n"]}}}},
            {"status": {"id": "Q-0001", "status": "resolved"}},
        ]})
        self.assertEqual(result["outcome"], "committed", result)
        self.assertIn("no quote", " ".join(result["warnings"]))
        removed = [c for c in result["changes"] if c["op"] == "remove"][0]
        self.assertEqual(removed["skipped"], ["absent"])
        records = {row["id"]: row for row in kb.cli("admin", "export")["records"]}
        self.assertEqual(records["DEC-0001"]["superseded_by"], "DEC-0002")
        self.assertEqual(records["DEC-0002"]["supersedes"], ["DEC-0001"])
        self.assertEqual(records["TASK-0001"]["topics"], ["suppliers"])
        source_file = kb.root / "evidence.csv"
        source_file.write_text("a;b\n", encoding="utf-8")
        result = kb.write({"changes": [{"source": {"ref": "s", "locator": {"type": "file", "path": str(source_file)}}},
                                       new("observed_fact", "Header", "The header row is a;b.", sources=["$s"])]})
        self.assertEqual(result["ids"]["s"], "SRC-0001", result)
        self.assertEqual(len(result["changes"][0]["sha256"]), 64)
        self.assertTrue(kb.cli("admin", "validate")["ok"])
        self.assertEqual(kb.cli("admin", "validate", "--deep")["sources"]["unchanged"], ["SRC-0001"])
        source_file.write_text("a;b;c\n", encoding="utf-8")
        deep = kb.cli("admin", "validate", "--deep")
        self.assertEqual((deep["ok"], deep["sources"]["changed"]), (False, ["SRC-0001"]))
        self.assertIn("registration", kb.read({"ids": ["SRC-0001"]})["results"][0]["note"])
        fact = [row for row in kb.cli("admin", "export")["records"] if row["id"] == "FACT-0001"][0]
        self.assertEqual((fact["origin"], fact["created_by"]), ({"type": "observation"}, "test"))

    def test_refusals_leave_state_unchanged(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "A fact", "Something observed.")]})
        before = kb.state_bytes()
        cases = [
            ({"set": {"id": "FACT-0001", "fields": {"notes_20261029": "x"}}}, "field_not_allowed"),
            ({"set": {"id": "FACT-0001", "fields": {"statement": "x" * 3001}}}, "field_too_large"),
            ({"set": {"id": "FACT-0001", "fields": {"status": "open"}}}, "field_protected"),
            ({"status": {"id": "FACT-0001", "status": "open"}}, "status_not_allowed"),
            ({"set": {"id": "$nope", "fields": {"title": "x"}}}, "unknown_ref"),
            ({"log": {"id": "FACT-0002", "text": "x"}}, "unknown_id"),
            ({"frobnicate": {}}, "operation_invalid"),
            ({"set": {"id": "FACT-0001", "fields": {"related": ["DEC-0009"]}}}, "value_invalid"),
            (new("observed_fact", "No statement", ""), "value_invalid"),
            ({"core": {"schema": "x"}}, "operation_invalid"),
        ]
        for change, code in cases:
            with self.subTest(code=code):
                result = kb.write({"changes": [change]})
                self.assertEqual(result["outcome"], "not_written", result)
                self.assertEqual(result["error"]["code"], code, result)
                self.assertEqual(kb.state_bytes(), before)
        near = kb.write({"changes": [{"log": {"id": "FACT-0002", "text": "x"}}]})["error"]
        self.assertEqual(near["nearest"], ["FACT-0001"])
        hint = kb.write({"changes": [{"set": {"id": "FACT-0001", "fields": {"notes_20261029": "x"}}}]})["error"]["hint"]
        self.assertIn("log entry", hint)
        unchanged = kb.write({"changes": [{"set": {"id": "FACT-0001", "fields": {"title": "A fact"}}}]})
        self.assertEqual(unchanged["error"]["code"], "no_change")
        self.assertEqual(kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "x"}}]}, env={
            k: v for k, v in kb.env.items() if k != "KB_ACTOR"})["error"]["code"], "actor_required")


class NoSilentLossTest(unittest.TestCase):
    """Every replaced or removed value is in history, and restore returns its exact bytes."""

    def test_history_and_restore(self):
        kb = KB(self)
        first = "Long statement ✓ " + "x" * 2500
        kb.write({"changes": [new("recommendation", "Lesson", first, ref="r", action="Do A", topics=["one", "two"])]})
        result = kb.write({"changes": [{"set": {"id": "REC-0001", "fields": {"statement": first.replace("✓", "✗"),
                                                                             "action": None}}}]})
        diff = result["changes"][0]["stored"]["diff"]
        self.assertEqual((diff["removed"], diff["added"]), ("✓", "✗"))
        kb.write({"changes": [{"remove": {"id": "REC-0001", "field": "topics", "items": ["one"]}},
                              {"status": {"id": "REC-0001", "status": "historical"}}]})
        history = kb.all_parts({"ids": ["REC-0001"], "history": True})
        values = {(part["field"], json.dumps(part["value"], ensure_ascii=False)) for part in history if "history" in part}
        self.assertIn(("statement", json.dumps(first, ensure_ascii=False)), values)
        self.assertIn(("action", '"Do A"'), values)
        self.assertIn(("topics", '["one", "two"]'), values)
        self.assertIn(("status", '"active"'), values)
        number = [part["history"] for part in history if part.get("field") == "statement"][0]
        kb.write({"changes": [{"restore": {"id": "REC-0001", "history": number}}]})
        records = {row["id"]: row for row in kb.cli("admin", "export")["records"]}
        self.assertEqual(records["REC-0001"]["statement"], first)


class ReadsNeverFailTest(unittest.TestCase):
    """Every byte of every record is reachable at small budgets, including imported over-limit records."""

    def test_large_and_imported_records(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "Big", "s" * 2900, ref="f", evidence="e" * 1900, limits="l" * 1900)]
                  + [{"log": {"id": "$f", "text": f"note {n} " + "n" * 3000}} for n in range(30)]})
        rows = kb.cli("admin", "export")["records"]
        kb.import_records([*rows, {**rows[0], "id": "FACT-0002", "statement": "H" * 100_000 + "END"}])
        self.assertTrue(kb.cli("admin", "validate")["ok"])
        self.assertTrue(any("over limit" in w for w in kb.cli("admin", "validate")["warnings"]))
        for budget in (600, 4000):
            with self.subTest(budget=budget):
                parts = kb.all_parts({"ids": ["FACT-0002"], "budget": budget})
                text = "".join(part.get("text", "") for part in parts if part.get("field") == "statement")
                whole = [part["statement"] for part in parts if "statement" in part]
                self.assertEqual((text or (whole[0] if whole else "")), "H" * 100_000 + "END")
                logs = kb.all_parts({"ids": ["FACT-0001"], "log": "all", "budget": budget})
                entries = {}
                for part in logs:
                    if "log" in part:
                        entries.setdefault(part["log"], []).append(part.get("text", ""))
                self.assertEqual(len(entries), 30)
                self.assertTrue(all("".join(chunks).endswith("n" * 3000) for chunks in entries.values()))

    @staticmethod
    def tokens(part: dict) -> int:
        """The engine's estimate: compact UTF-8 JSON bytes / 3, rounded up."""
        return (len(json.dumps(part, ensure_ascii=False, separators=(",", ":")).encode()) + 2) // 3

    @staticmethod
    def rebuilt(parts: list[dict]) -> dict:
        """One record from its split parts, the way a reader joins them."""
        record, texts, jsons = {}, {}, {}
        for part in parts:
            if part.get("split"):
                record.update({key: value for key, value in part.items() if key not in {"split", "field_index"}})
            elif "field" in part and "value" in part:
                record[part["field"]] = part["value"]
            elif "field" in part:
                (texts if "text" in part else jsons).setdefault(part["field"], []).append(part.get("text", part.get("json")))
        record.update({field: "".join(chunks) for field, chunks in texts.items()})
        record.update({field: json.loads("".join(chunks))["value"] for field, chunks in jsons.items()})
        return record

    def test_a_head_always_fits_and_a_split_record_can_be_rebuilt(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "Full title " + "t" * 189, "s" * 1500, evidence="e" * 700,
                                  limits="l", applicability="a", action="b", topics=["one", "two"],
                                  resolution={"note": "n"})]})
        rows = kb.cli("admin", "export")["records"]
        long_title = "Naslov čćž " + "č" * 989
        kb.import_records([*rows, {**rows[0], "id": "FACT-0002", "title": long_title}])
        for rid, title in (("FACT-0001", rows[0]["title"]), ("FACT-0002", long_title)):
            with self.subTest(rid=rid):
                parts = kb.all_parts({"ids": [rid], "budget": 600})
                self.assertTrue(all(self.tokens(part) < 150 for part in parts), "budget 600 less the page reserve")
                record = self.rebuilt(parts)
                stored = {**rows[0], "id": rid, "title": title}
                stored.pop("created_rev")  # Reads never show it.
                self.assertEqual(record, stored)
        for request in ({"kinds": ["observed_fact"]}, {"query": "naslov"}, {"topic": "one"}):
            self.assertTrue(kb.all_parts({**request, "budget": 600}))

    def test_every_piece_of_a_long_entry_leads_to_its_date_and_writer(self):
        kb = KB(self)
        long_name = "Writer " + "č" * 140
        kb.write({"changes": [new("observed_fact", "Fact", "s" * 1500, evidence="e" * 1500)], "by": "Writer"})
        for by in ("Writer", long_name):
            kb.write({"changes": [{"log": {"id": "FACT-0001", "text": by + "n" * 1200}},
                                  {"set": {"id": "FACT-0001", "fields": {"evidence": by + "e" * 1500, "topics": ["one"]}}}],
                      "by": by})
        parts = kb.all_parts({"ids": ["FACT-0001"], "log": "all", "history": True, "budget": 600})
        self.assertTrue(all(self.tokens(part) < 150 for part in parts))
        for kind, number, by in (("log", 1, "Writer"), ("log", 2, long_name), ("history", 1, "Writer"), ("history", 2, long_name)):
            with self.subTest(kind=kind, number=number):
                rows = [part for part in parts if part.get(kind) == number]
                chunks = [row for row in rows if "chunk" in row]
                self.assertGreater(len(chunks), 1)
                self.assertEqual("".join(row["text"] for row in chunks)[-1200:], ("n" if kind == "log" else "e") * 1200)
                known = [row for row in rows if "at" in row and row.get("by") == by]
                self.assertEqual(known, [rows[0]] if by == long_name else chunks, "a long name comes once, before the chunks")

    def test_a_quote_is_clipped_by_bytes_and_only_when_text_is_removed(self):
        kb = KB(self)
        quotes = ["č" * 1000, "a" + "č" * 800, "č" * 750, "short"]
        kb.write({"changes": [new("owner_decision", "Quote", "A long quote.", quote=quote) for quote in quotes]})
        shown = [kb.read({"ids": [f"DEC-{n:04d}"]})["results"][0] for n in range(1, 5)]
        self.assertEqual([part["quote"] for part in shown],
                         ["č" * 750 + "…", "a" + "č" * 749 + "…", quotes[2], quotes[3]])
        self.assertEqual([part.get("clipped") for part in shown], [["quote"], ["quote"], None, None])
        self.assertEqual(kb.read({"ids": ["DEC-0001"], "fields": ["quote"]})["results"][0]["quote"], quotes[0])


class RevisionSafetyTest(unittest.TestCase):
    """Stale revisions, continuations and previews refuse instead of writing or mixing revisions."""

    def test_revision_continuation_preview(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", f"Fact {n}", "x" * 900) for n in range(12)]})
        required = kb.write({"changes": [{"set": {"id": "FACT-0001", "fields": {"title": "x"}}}]}, host=False)
        self.assertEqual(required["error"]["code"], "revision_required")
        additive = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "x"}}]}, host=False)
        self.assertEqual(additive["outcome"], "committed")
        based = kb.seen
        kb.write({"changes": [{"set": {"id": "FACT-0002", "fields": {"title": "changed by another writer"}}}]})
        stale = kb.write({"changes": [{"set": {"id": "FACT-0002", "fields": {"title": "my stale edit"}}}],
                          "expect_revision": based})
        self.assertEqual(stale["error"]["code"], "stale_target")
        self.assertEqual(stale["error"]["written_since"][0]["rev"], based + 1)
        # Superseding FACT-0005 by FACT-0004 also updates FACT-0004, without an operation of its own.
        kb.write({"changes": [{"status": {"id": "FACT-0005", "status": "superseded", "by": "FACT-0004"}}],
                  "note": "FACT-0004 replaces it"})
        indirect = kb.write({"changes": [{"set": {"id": "FACT-0004", "fields": {"title": "my stale edit"}}}],
                             "expect_revision": based})
        self.assertEqual(indirect["error"]["code"], "stale_target")
        self.assertEqual([(entry["rev"], entry["note"]) for entry in indirect["error"]["written_since"]],
                         [(based + 2, "FACT-0004 replaces it")])
        unrelated = kb.write({"changes": [{"set": {"id": "FACT-0003", "fields": {"title": "fine"}}}],
                              "expect_revision": based})
        self.assertEqual(unrelated["outcome"], "committed")
        page = kb.read({"kinds": ["observed_fact"], "budget": 600})
        self.assertFalse(page["complete"])
        preview = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "previewed"}}], "preview": True})
        self.assertEqual(preview["outcome"], "preview")
        before = kb.state_bytes()
        self.assertEqual(kb.state_bytes(), before)
        other = kb.write({"changes": [{"log": {"id": "FACT-0002", "text": "intervening"}}]})
        self.assertEqual(other["outcome"], "committed")
        self.assertEqual(kb.read({"continue": page["continue"]})["error"]["code"], "revision_changed")
        self.assertEqual(kb.write({"confirm": preview["preview_id"]})["error"]["code"], "preview_stale")
        preview = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "previewed"}}], "preview": True})
        confirmed = kb.write({"confirm": preview["preview_id"]})
        self.assertEqual((confirmed["outcome"], confirmed["revision"]), ("committed", preview["would_be_revision"]))
        self.assertEqual(kb.write({"confirm": preview["preview_id"]})["error"]["code"], "preview_stale")

    def test_another_writer_who_confirms_a_preview_is_recorded(self):
        kb = KB(self)
        for confirming in ("Writer A", "Writer C"):
            preview = kb.write({"changes": [new("observed_fact", "Fact", "Synthetic")], "by": "Writer A",
                                "preview": True, "request_id": confirming})
            confirmed = kb.write({"confirm": preview["preview_id"], "by": confirming})
            self.assertEqual(confirmed["outcome"], "committed", confirmed)
        expected = [("Writer A", None), ("Writer A", "Writer C")]
        export = kb.cli("admin", "export")
        recent = next(part["recent_writes"] for part in kb.read()["results"] if "recent_writes" in part)
        asked = [kb.read({"request": writer})["results"][0] for writer in ("Writer A", "Writer C")]
        for place, writes in (("journal", [row for row in export["journal"] if row["type"] == "write"]),
                              ("orientation", recent), ("changes", kb.read({"changes_since": 1})["results"]),
                              ("request", asked)):
            with self.subTest(place=place):
                self.assertEqual([(entry["by"], entry.get("confirmed_by")) for entry in writes], expected)
        self.assertEqual([row["created_by"] for row in export["records"]], ["Writer A", "Writer A"])
        self.assertTrue(kb.cli("admin", "validate")["ok"])


class CrashOutcomeTest(unittest.TestCase):
    """Injected faults give the documented outcome; nothing retries; a broken state refuses writes."""

    def test_faults(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "A", "a")]})
        before = kb.state_bytes()
        early = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "w"}}], "request_id": "early"},
                         env={**kb.env, "SEED_KB_TEST_FAULT": "before:replace"})
        self.assertEqual(early["outcome"], "not_written", early)
        self.assertEqual(kb.state_bytes(), before)
        self.assertFalse(kb.read({"request": "early"})["found"])
        fault = {**kb.env, "SEED_KB_TEST_FAULT": "after:core"}
        result = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "x"}}]}, env=fault)
        self.assertEqual(result["outcome"], "committed_unverified", result)
        self.assertTrue(kb.read()["ok"])
        fault = {**kb.env, "SEED_KB_TEST_FAULT": "after:records,rollback"}
        result = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "y"}}], "request_id": "r-9"}, env=fault)
        self.assertEqual(result["outcome"], "uncertain", result)
        again = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "y"}}], "request_id": "r-9"})
        self.assertEqual(again["error"]["code"], "recovery_required")
        self.assertIn("Do not resend", result["next"])
        self.assertEqual(kb.read()["error"]["code"], "recovery_required")
        self.assertEqual(kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "z"}}]})["error"]["code"],
                         "recovery_required")
        left = kb.cli("admin", "recover")
        self.assertEqual((left["consistent"], left["repair"]), (False, "finish"), "the staged files are kept for the repair")
        kb.cli("admin", "recover", "--apply")
        self.assertTrue(kb.read({"request": "r-9"})["found"])


class CommitSafetyTest(unittest.TestCase):
    """A commit is whole or undone, whatever interrupts it; other calls wait for it; its leftovers can be recovered."""

    def filled(self, evidence: bool = False) -> KB:
        kb = KB(self)
        changes = [new("task", "Task", "Synthetic", ref="t"), {"core": {"current_task": "$t"}}]
        if evidence:
            (kb.root / "a.md").write_text("# Heron\n\nThe heron count was seven.\n", encoding="utf-8")
            changes.append({"source": {"locator": {"type": "file", "path": str(kb.root / "a.md")}}})
        self.assertEqual(kb.write({"changes": changes})["outcome"], "committed")
        return kb

    def files(self, kb: KB) -> dict[str, bytes]:
        return {path.relative_to(kb.kb).as_posix(): path.read_bytes() for path in sorted(kb.kb.rglob("*"))
                if path.is_file() and path.name != ".commit.lock"}

    def killed(self, kb: KB, *command: str, fault: str, request: dict | None = None) -> None:
        """Run the CLI with a process that ends at the named step without any cleanup."""
        done = subprocess.run([sys.executable, "-X", "utf8", "-B", "-m", "fist_kb", "--kb", str(kb.kb), *command],
                              input=json.dumps(request) if request else None, capture_output=True, text=True, encoding="utf-8",
                              env={**kb.env, "SEED_KB_TEST_FAULT": fault})
        self.assertEqual((done.stdout, done.returncode), ("", 70), "a killed process reports nothing")

    CHANGE = {"changes": [{"set": {"id": "TASK-0001", "fields": {"step": "second č"}}}, {"core": {"purpose": "New"}}],
              "request_id": "again"}

    def test_a_failure_before_core_puts_every_file_back(self):
        kb = self.filled()
        before = self.files(kb)
        for step in ("records", "journal"):
            with self.subTest(step=step):
                result = kb.write(self.CHANGE, env={**kb.env, "SEED_KB_TEST_FAULT": f"after:{step}"})
                self.assertEqual(result["outcome"], "not_written", result)
                written = result["detail"]["write_outcome"]
                self.assertEqual((written["stage"], written["rollback_performed"], written["replaced_files"]),
                                 ("rolled_back", True, []))
                self.assertEqual(self.files(kb), before, "same bytes and no staging file")
        self.assertEqual(kb.write(self.CHANGE)["outcome"], "committed")

    def test_a_killed_commit_can_be_finished(self):
        for step in ("records", "journal"):
            with self.subTest(killed_after=step):
                kb = self.filled()
                self.killed(kb, "write", "-", fault=f"kill:{step}", request={**self.CHANGE, "expect_revision": 2})
                self.assertEqual(kb.read()["error"]["code"], "recovery_required")
                before = self.files(kb)
                report = kb.cli("admin", "recover")
                self.assertEqual((report["consistent"], report["repair"]), (False, "finish"), report)
                self.assertEqual(self.files(kb), before, "without --apply it only looks")
                other = kb.kb / ".notes.md.tmp"
                other.write_text("not ours", encoding="utf-8")
                self.killed(kb, "admin", "recover", "--apply", fault="kill:recover-journal.jsonl,kill:recover-core.json")
                applied = kb.cli("admin", "recover", "--apply")
                self.assertEqual((applied["revision"], applied["consistent"]), (3, True), applied)
                self.assertEqual(other.read_text(encoding="utf-8"), "not ours")
                other.unlink()
                self.assertTrue(kb.cli("admin", "validate")["ok"])
                self.assertEqual(kb.read({"ids": ["TASK-0001"]})["results"][0]["step"], "second č")
                self.assertTrue(kb.read({"request": "again"})["found"])
                self.assertEqual([name for name in self.files(kb) if name.endswith(".tmp")], [])
                self.assertEqual(kb.cli("admin", "recover")["repair"], None)

    def test_a_kill_while_files_are_put_back_loses_neither_state(self):
        for step in ("journal", "records"):
            with self.subTest(killed_after_putting_back=step):
                kb = self.filled()
                before = self.files(kb)
                self.killed(kb, "write", "-", fault=f"after:journal,kill:back-{step}.jsonl", request={**self.CHANGE, "expect_revision": 2})
                self.assertIn(kb.cli("admin", "recover")["repair"], ("undo", None))
                kb.cli("admin", "recover", "--apply")
                self.assertEqual(self.files(kb), before)

    def test_recovery_finishes_the_write_that_was_interrupted_and_no_other(self):
        for attempt in range(4):  # the names of staging files, and so their order, are random
            kb = self.filled()
            first = {**self.CHANGE, "expect_revision": 2, "request_id": "first"}
            self.killed(kb, "write", "-", fault="kill:before:replace", request=first)
            whole = self.files(kb)
            self.assertTrue(kb.read()["ok"], "nothing was replaced yet")
            second = {"changes": [{"log": {"id": "TASK-0001", "text": "second"}}], "request_id": "second"}
            self.killed(kb, "write", "-", fault="kill:records", request=second)
            self.assertEqual(kb.cli("admin", "recover", "--apply")["repair"], "finish")
            self.assertEqual([kb.read({"request": name})["found"] for name in ("first", "second")], [False, True])
        # The complete leftovers of an unpublished write do not explain a file that something else changed.
        for name, data in whole.items():
            (kb.kb / name).write_bytes(data)
        (kb.kb / "records.jsonl").write_bytes(whole["records.jsonl"].replace(b"Synthetic", b"By hand.."))
        self.assertIsNone(kb.cli("admin", "recover")["repair"])
        self.assertEqual(kb.cli("admin", "recover", "--apply")["error"]["code"], "not_repairable")
        self.assertIn(b"By hand..", (kb.kb / "records.jsonl").read_bytes())

    def test_an_interrupt_right_after_any_replacement_leaves_a_whole_kb(self):
        """Ctrl+C: unlike a kill it runs the cleanup, and it can come before the line after the replacement."""
        script = ("import json, os, sys\nfrom fist_kb._engine import kb_store as s, kb_write as w\n"
                  "left, real = [int(sys.argv[1])], os.replace\ndef replace(source, target):\n    real(source, target)\n"
                  "    left[0] -= 1\n    if left[0] == 0:\n        raise KeyboardInterrupt\nos.replace = replace\n"
                  "try:\n    w.write({'by': 'x', 'expect_revision': 2, 'changes': [{'set': {'id': 'TASK-0001', 'fields': "
                  "{'step': 'interrupted'}}}]})\nexcept KeyboardInterrupt:\n    print(json.dumps({'interrupted': True}))\n")
        for number, name in enumerate(("records", "journal", "core"), 1):
            with self.subTest(interrupted_after=name):
                kb = self.filled()
                before = self.files(kb)
                self.assertTrue(kb.engine_script(script, str(number))["interrupted"])
                if name == "core":
                    self.assertEqual(kb.read({"ids": ["TASK-0001"]})["results"][0]["step"], "interrupted", "it was committed")
                else:
                    self.assertEqual(self.files(kb), before)
                left = kb.cli("admin", "recover")
                self.assertEqual((left["consistent"], left["staging_files"]), (True, []))

    def test_a_folder_that_takes_no_new_file_is_refused_at_once(self):
        kb = self.filled()
        before = self.files(kb)
        result = kb.engine_script(
            "import json, os, time\nfrom fist_kb._engine import kb_store as s, kb_write as w\nreal = os.open\n"
            "def refuse(path, flags, *rest, **more):\n    if str(path).endswith('.tmp'):\n        raise PermissionError(13, 'denied')\n"
            "    return real(path, flags, *rest, **more)\nos.open = refuse\nstart = time.monotonic()\n"
            "r = w.write({'by': 'x', 'changes': [{'log': {'id': 'TASK-0001', 'text': 'x'}}]})\n"
            "print(json.dumps({**r, 'seconds': time.monotonic() - start}))\n")
        self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", "file_in_use"), result)
        self.assertLess(result["seconds"], 5)
        self.assertEqual(self.files(kb), before)

    @unittest.skipUnless(os.name == "nt", "Only Windows refuses to replace a read-only file")
    def test_a_read_only_file_is_noticed_before_anything_is_replaced(self):
        kb = self.filled()
        before = self.files(kb)
        for name in ("journal.jsonl", "core.json"):
            with self.subTest(read_only=name):
                (kb.kb / name).chmod(0o444)
                try:
                    result = kb.write({**self.CHANGE, "expect_revision": 2})
                finally:
                    (kb.kb / name).chmod(0o644)
                self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", "file_in_use"), result)
                self.assertNotIn("detail", result)
                self.assertEqual(self.files(kb), before)

    def test_recovery_refuses_a_doubtful_or_invalid_new_state(self):
        kb = self.filled()
        self.killed(kb, "write", "-", fault="kill:records", request={**self.CHANGE, "expect_revision": 2})
        staged, = kb.kb.glob(".core.json.*.tmp")
        core = json.loads(staged.read_bytes())
        self.assertEqual(kb.cli("admin", "recover")["repair"], "finish")
        other = staged.with_name(".core.json.aaaaaaaa.tmp")
        other.write_text(json.dumps({**core, "purpose": "Another write"}), encoding="utf-8")
        self.assertIsNone(kb.cli("admin", "recover")["repair"], "two different writes fit")
        other.unlink()
        staged.write_text(json.dumps({**core, "current_task": "TASK-0099"}), encoding="utf-8")
        self.assertIsNone(kb.cli("admin", "recover")["repair"], "the new state would not validate")
        self.assertEqual(kb.cli("admin", "recover", "--apply")["error"]["code"], "not_repairable")

    def test_another_writer_without_the_lock_is_noticed_at_the_last_moment(self):
        kb = self.filled()
        result = kb.engine_script(
            "import json\nfrom fist_kb._engine import kb_store as s, kb_write as w\nold = s.CORE_PATH.read_bytes()\n"
            "s.check_free = lambda path: s.CORE_PATH.write_bytes(old + b' ')\n"
            "r = w.write({'by': 'x', 'changes': [{'log': {'id': 'TASK-0001', 'text': 'x'}}]})\ns.CORE_PATH.write_bytes(old)\n"
            "print(json.dumps(r))\n")
        self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", "concurrent_write"), result)
        self.assertNotIn("detail", result, "noticed before anything was replaced")

    def test_line_separators_inside_a_text_do_not_cut_a_record(self):
        kb = self.filled(evidence=True)
        text = "one\u2028two\u2029three\u0085four"
        self.assertEqual(kb.write({"changes": [new("observed_fact", "Pasted", text), {"log": {"id": "TASK-0001", "text": text}}]})
                         ["outcome"], "committed")
        (kb.root / "a.md").write_text("# Heron\n\n" + text + " heron\n", encoding="utf-8")
        kb.write({"changes": [{"source": {"locator": {"type": "file", "path": str(kb.root / "a.md")}, "revises": "SRC-0001",
                                          "reason": "r", "record_ids": ["TASK-0001"], "history_unavailable_reason": "x"}}]})
        self.assertTrue(kb.read({"query": "three heron"})["ok"])
        self.assertEqual(kb.read({"ids": ["FACT-0001"]})["results"][0]["statement"], text)
        raw = (kb.kb / "records.jsonl").read_text(encoding="utf-8")
        self.assertEqual(len(raw.splitlines()), raw.count("\n"), "an older version reads the file too")
        # As versions before 0.4.5 wrote it, and could then not read it any more.
        records = raw.replace("\\u2028", "\u2028").replace("\\u2029", "\u2029").replace("\\u0085", "\u0085").encode()
        (kb.kb / "records.jsonl").write_bytes(records)
        core = json.loads((kb.kb / "core.json").read_text(encoding="utf-8"))
        core["state_files"]["records"] = hashlib.sha256(records).hexdigest().upper()
        (kb.kb / "core.json").write_text(json.dumps(core, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(kb.read({"ids": ["FACT-0001"]})["results"][0]["statement"], text)
        self.assertEqual(kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "x"}}]})["outcome"], "committed")
        (kb.kb / "core.json").write_text("[]", encoding="utf-8")
        self.assertEqual(kb.cli("admin", "recover")["core_error"]["code"], "invalid_state")

    def test_recovery_undoes_what_cannot_be_finished_and_invents_nothing(self):
        kb = self.filled()
        before = self.files(kb)
        records = kb.kb / "records.jsonl"
        (kb.kb / ".records.jsonl.left0001.tmp").write_bytes(before["records.jsonl"])
        records.write_bytes(before["records.jsonl"].replace(b"Synthetic", b"Tampered!"))
        self.assertEqual(kb.cli("admin", "recover")["repair"], "undo")
        self.assertIn("undone", kb.cli("admin", "recover", "--apply")["next"])
        self.assertEqual(self.files(kb), before)
        records.write_bytes(before["records.jsonl"].replace(b"Synthetic", b"Tampered!"))
        damaged = self.files(kb)
        self.assertIsNone(kb.cli("admin", "recover")["repair"])
        self.assertEqual(kb.cli("admin", "recover", "--apply")["error"]["code"], "not_repairable")
        self.assertEqual(self.files(kb), damaged)

    def test_a_failed_preparation_keeps_the_earlier_evidence(self):
        kb = self.filled(evidence=True)
        fault = {**kb.env, "SEED_KB_TEST_FAULT": "after:prepared/SRC-0001.jsonl,after:prepared/SRC-0001.v2.jsonl"}
        found = lambda: [part["evidence"] for part in kb.read({"query": "heron count"})["results"] if "evidence" in part]
        before = self.files(kb)
        failed = kb.cli("prepare", "prepare", "SRC-0001", "--actor", "test", env=fault)
        self.assertEqual(failed["outcome"], "not_written", failed)
        self.assertEqual(self.files(kb), before, "a first preparation leaves nothing behind")
        (kb.kb / "prepared").mkdir(exist_ok=True)
        (kb.kb / "prepared" / "SRC-0001.jsonl").write_text("{}\n", encoding="utf-8")  # as 0.4.4 left it
        self.assertEqual(kb.cli("prepare", "prepare", "SRC-0001", "--actor", "test")["outcome"], "committed")
        self.assertEqual(found(), ["SRC-0001"])
        before = self.files(kb)
        failed = kb.cli("prepare", "prepare", "SRC-0001", "--actor", "test", "--upgrade", env=fault)
        self.assertEqual(failed["outcome"], "not_written", failed)
        self.assertEqual(self.files(kb), before)
        self.killed(kb, "prepare", "prepare", "SRC-0001", "--actor", "test", "--upgrade", fault="kill:prepared/SRC-0001.v2.jsonl")
        self.assertEqual(found(), ["SRC-0001"], "the earlier evidence is not touched before core.json names the new one")
        self.assertTrue(kb.cli("admin", "validate", "--deep")["ok"])
        self.assertEqual(kb.cli("prepare", "prepare", "SRC-0001", "--actor", "test", "--upgrade")["outcome"], "committed")
        self.assertEqual(found(), ["SRC-0001"])
        self.assertEqual([path.name for path in (kb.kb / "prepared").glob("*.jsonl")], ["SRC-0001.v2.jsonl"])
        # What an earlier upgrade could not delete is named, and goes with the next one; other files stay.
        for name in ("SRC-0001.jsonl", "SRC-0001.copy.jsonl", "SRC-0009.jsonl"):
            (kb.kb / "prepared" / name).write_text("{}\n", encoding="utf-8")
        self.assertRegex(kb.cli("admin", "validate", "--deep")["warnings"][0], r"^2 prepared file.*SRC-0001\.jsonl, prepared/SRC-0009")
        kb.cli("prepare", "prepare", "SRC-0001", "--actor", "test", "--upgrade")
        self.assertEqual(sorted(path.name for path in (kb.kb / "prepared").glob("*.jsonl")),
                         ["SRC-0001.copy.jsonl", "SRC-0001.v3.jsonl", "SRC-0009.jsonl"])

    def test_parallel_writes_queue_up(self):
        kb = self.filled()
        engine = [sys.executable, "-X", "utf8", "-B", "-m", "fist_kb._engine.kb", "write", "-"]  # without the CLI's own lock
        public = [sys.executable, "-X", "utf8", "-B", "-m", "fist_kb", "--kb", str(kb.kb), "write", "-"]
        env = {**kb.env, "FIST_KB_ROOT": str(kb.kb)}
        running = [subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True,
                                    encoding="utf-8") for command in (engine, public) * 3]
        for number, process in enumerate(running):
            process.stdin.write(json.dumps({"changes": [{"log": {"id": "TASK-0001", "text": f"note {number}"}}]}))
            process.stdin.close()
        results = []
        for process in running:
            results.append(json.loads(process.stdout.read()))
            process.stdout.close()
            process.wait()
        self.assertEqual([result["outcome"] for result in results], ["committed"] * 6, results)
        self.assertEqual(sorted(result["revision"] for result in results), list(range(3, 9)))
        logs = kb.read({"ids": ["TASK-0001"], "log": "all"})["results"]
        self.assertEqual(sorted(part["text"] for part in logs if "log" in part), [f"note {n}" for n in range(6)])

    def test_a_lock_file_that_cannot_be_written_still_locks(self):
        kb = self.filled()
        script = ("import json, sys\nfrom fist_kb._engine import kb_write as w\nprint(json.dumps([w.write({'by': 'x', 'changes': "
                  "[{'log': {'id': 'TASK-0001', 'text': f'{sys.argv[1]}-{n}'}}]})['outcome'] for n in range(5)]))\n")
        lock = kb.kb / ".commit.lock"
        lock.chmod(0o444)
        try:
            running = [subprocess.Popen([sys.executable, "-X", "utf8", "-B", "-c", script, str(number)], stdout=subprocess.PIPE,
                                        env={**kb.env, "FIST_KB_ROOT": str(kb.kb)}, text=True) for number in range(5)]
            outcomes = [json.loads(process.communicate()[0]) for process in running]
        finally:
            lock.chmod(0o644)
        self.assertEqual(outcomes, [["committed"] * 5] * 5)
        logs = kb.all_parts({"ids": ["TASK-0001"], "log": "all"})
        self.assertEqual(len({part["text"] for part in logs if "log" in part}), 25, "every committed write is stored")

    def test_a_read_waits_for_a_commit_under_way(self):
        kb = self.filled()
        script = ("import sys, time\nfrom fist_kb._engine import kb_store as s\n"
                  "with s.writing():\n    old = s.RECORDS_PATH.read_bytes()\n    s.RECORDS_PATH.write_bytes(b'{}\\n')\n"
                  "    print('torn', flush=True)\n    time.sleep(2.5)\n    s.RECORDS_PATH.write_bytes(old)\n")
        writer = subprocess.Popen([sys.executable, "-X", "utf8", "-B", "-c", script], stdout=subprocess.PIPE, text=True,
                                  env={**kb.env, "FIST_KB_ROOT": str(kb.kb)})
        try:
            self.assertEqual(writer.stdout.readline().strip(), "torn")
            self.assertTrue(kb.read()["ok"], "files that do not belong together yet are no damage")
        finally:
            writer.wait()
            writer.stdout.close()

    def test_a_write_that_cannot_get_the_lock_says_it_can_be_sent_again(self):
        kb = self.filled()
        before = self.files(kb)
        held = kb.engine_script(
            "import json\nfrom fist_kb._engine import kb_store as s, kb_write as w\ns.WRITE_WAIT = 0.2\n"
            "with s.writing():\n    print(json.dumps(w.write({'by': 'x', 'changes': [{'log': {'id': 'TASK-0001', 'text': 'x'}}]})))\n")
        self.assertEqual((held["outcome"], held["error"]["code"]), ("not_written", "write_locked"))
        self.assertIn("Send the same request again", held["next"])
        self.assertEqual(self.files(kb), before)

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to replace a file that is open elsewhere")
    def test_a_file_held_open_by_another_program_never_tears_the_kb(self):
        kb = self.filled()
        for name in ("core.json", "records.jsonl", "journal.jsonl"):
            with self.subTest(held=name):
                before = self.files(kb)
                script = (("import json, sys, threading\nfrom fist_kb._engine import kb_store as s, kb_write as w\n"
                          "s.FILE_WAIT = float(sys.argv[2])\nhandle = open(s.KB_ROOT / sys.argv[1], 'rb')\n"
                          "threading.Timer(1.0, handle.close).start()\n"
                          if name != "journal.jsonl" else "import ctypes, json, sys, threading\n"  # shared, even for deletion
                          "from fist_kb._engine import kb_store as s, kb_write as w\ns.FILE_WAIT = float(sys.argv[2])\n"
                          "k = ctypes.WinDLL('kernel32'); k.CreateFileW.restype = ctypes.c_void_p\n"
                          "handle = ctypes.c_void_p(k.CreateFileW(str(s.KB_ROOT / sys.argv[1]), 0x80000000, 7, None, 3, 0, None))\n"
                          "threading.Timer(1.0, lambda: k.CloseHandle(handle)).start()\n") +
                          "print(json.dumps(w.write({'by': 'x', 'changes': [{'log': {'id': 'TASK-0001', 'text': 'x'}}]})))\n")
                refused = kb.engine_script(script, name, "0.3")
                self.assertEqual((refused["outcome"], refused["error"]["code"]), ("not_written", "file_in_use"), refused)
                self.assertNotIn("detail", refused, "refused before anything was replaced")
                self.assertEqual(self.files(kb), before)
                self.assertEqual(kb.engine_script(script, name, "5")["outcome"], "committed", "a short hold only delays it")
                self.assertTrue(kb.cli("admin", "validate")["ok"])


class RequestIdTest(unittest.TestCase):
    """A repeated request_id returns the first outcome and writes nothing."""

    def test_request_id(self):
        kb = KB(self)
        request = {"changes": [{"new": {"kind": "observed_fact", "title": "A", "statement": "a"}}], "request_id": "r-1"}
        first = kb.write(request)
        before = kb.state_bytes()
        again = kb.write(request)
        self.assertTrue(again["repeated"])
        self.assertEqual(again["revision"], first["revision"])
        self.assertEqual(kb.state_bytes(), before)
        self.assertTrue(kb.read({"request": "r-1"})["found"])
        different = kb.write({**request, "changes": [{"new": {"kind": "observed_fact", "title": "B", "statement": "b"}}]})
        self.assertEqual(different["error"]["code"], "request_id_conflict")
        self.assertEqual(kb.state_bytes(), before)
        self.assertFalse(kb.read({"request": "r-2"})["found"])


class ToolIdentityTest(unittest.TestCase):
    """Changed tools refuse writes and warn on reads."""

    def test_changed_tool(self):
        kb = KB(self)
        changed = changed_package(self, kb)
        result = kb.write({"changes": [{"new": {"kind": "observed_fact", "title": "A", "statement": "a"}}]}, env=changed)
        self.assertEqual(result["error"]["code"], "tools_unverified")
        self.assertEqual(result["error"]["files"], ["_engine/kb_read.py"])
        read = kb.run("--kb", kb.kb, "read", env=changed)
        self.assertTrue(read["ok"])
        self.assertEqual(read["tools"]["status"], "mismatch")
        self.assertFalse(kb.cli("admin", "verify-tools", env=changed)["ok"])
        self.assertTrue(kb.cli("admin", "verify-tools")["ok"])


class OrientationAndFindTest(unittest.TestCase):
    """Orientation is small and complete; topic, search, filters and changes work."""

    def test_orientation_and_find(self):
        kb = KB(self)
        words = ["zero", "one", "two", "three", "four", "five", "six", "seven"]
        changes = [new("owner_decision", f"Rule {words[n]}", f"Standing rule {words[n]} about deployments. " + "r" * 400,
                       ref=f"d{n}", topics=["rules"]) for n in range(8)]
        changes += [new("observed_fact", f"Finding {n}", f"Measured result {n} for the parser. " + "f" * 600,
                        topics=["parser"]) for n in range(50)]
        changes += [new("task", "Ship the parser", "Ship the CSV parser to staging.", ref="t", step="review",
                        next="fix the quoting bug", stop="owner approval", rules=["$d0", "$d1"]),
                    {"core": {"current_task": "$t"}}, {"core": {"pin": ["$d0", "$d1"]}},
                    {"core": {"route": {"topic": "rules", "about": "standing rules", "lead": ["$d3"]}}}]
        changes += [{"log": {"id": "$t", "text": f"progress {n}"}} for n in range(6)]
        self.assertEqual(kb.write({"changes": changes})["outcome"], "committed")
        orientation = kb.read()
        self.assertTrue(orientation["complete"])
        self.assertLessEqual(len(json.dumps(orientation, ensure_ascii=False).encode()) / 3, 3500)
        task = [part["current_task"] for part in orientation["results"] if "current_task" in part][0]
        self.assertEqual((task["step"], task["next"], task["stop"]), ("review", "fix the quoting bug", "owner approval"))
        self.assertEqual([rule["title"] for rule in task["rules"]], ["Rule zero", "Rule one"])
        self.assertEqual(len([p for p in orientation["results"] if "log" in p]), 3)
        topic = kb.read({"topic": "rules"})
        self.assertEqual(topic["results"][0]["id"], "DEC-0004")
        self.assertIn("statement", topic["results"][0])
        self.assertTrue(any(part.get("summary") for part in topic["results"]))
        search = kb.read({"query": "deployments rule five"})
        self.assertEqual(search["results"][0]["id"], "DEC-0006")
        within = kb.read({"topic": "parser", "query": "deployments"})
        self.assertEqual(within["matches"], 0)
        self.assertIn("topic parser", within["searched"])
        missing = kb.read({"topic": "parsr"})
        self.assertEqual(missing["nearest_topics"][0], "parser")
        listed = kb.read({"kinds": ["owner_decision"], "limit": 3})
        self.assertEqual((listed["matches"], listed["omitted_matches"]), (8, 5))
        changes = kb.read({"changes_since": 1})
        self.assertEqual(changes["writes"], 1)

    def test_a_query_names_the_terms_it_cannot_search(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "Section a", "The flamingo count is 41.")]})
        for query in ("a", "A b", "C++", "?!"):
            with self.subTest(query=query):
                error = kb.read({"query": query}).get("error", {})
                self.assertEqual(error.get("code"), "request_invalid")
                self.assertIn("no searchable term", error["message"])
        self.assertEqual(kb.read({"query": "a flamingo"})["matches"], 1)
        self.assertRegex(kb.read({"query": "a heron - B"})["searched"], "terms of one character are not searched: a, b$")
        self.assertRegex(kb.read({"query": "heron"})["searched"], "prepared evidence$")
        self.assertEqual(kb.read({"ids": ["FACT-0001"], "query": "a"})["mode"], "ids", "the query is not used here")

    def test_orientation_without_task_says_how_to_set_one(self):
        kb = KB(self)
        first = kb.read()["results"]
        hint = [part for part in first if "current_task" in part][0]
        self.assertIsNone(hint["current_task"])
        self.assertIn("kind", hint["hint"])

    def read_at(self, kb: KB, now: str, request: dict | None = None) -> dict:
        """One read with the engine's clock set to a fixed time."""
        return kb.engine_script(
            "import json, sys\nfrom fist_kb._engine import kb_read, kb_store\n"
            "kb_store.utc_now = lambda: sys.argv[1]\nprint(json.dumps(kb_read.read(json.loads(sys.argv[2]))))\n",
            now, json.dumps(request or {}))

    def test_reminders_name_a_finished_current_task_and_the_oldest_idle_ones(self):
        kb = KB(self)
        kb.write({"changes": [new("task", f"Task {n}", "Synthetic") for n in range(1, 10)]
                  + [{"core": {"current_task": "TASK-0001"}}]})
        rows = kb.cli("admin", "export")["records"]
        dates = ["2026-03-01T12:00:00+00:00", "2026-02-09T12:00:00+00:00", "2026-02-08T14:00:00+02:00", "2026-01-01",
                 "2025-12-01T12:00:00Z", "2026-01-31T12:00:00+00:00", "last spring", None, "2025-01-01T00:00:00+00:00"]
        for row, date in zip(rows, dates):
            row.update(created_at="2020-01-01T00:00:00+00:00", updated_at=date)  # Creation never counts.
        rows[4]["status"], rows[8]["status"] = "awaiting_owner", "cancelled"
        del rows[7]["updated_at"]
        kb.import_records(rows)
        now = "2026-03-01T12:00:00+00:00"
        first = self.read_at(kb, now)
        self.assertEqual(first["reminders"], {"stale_tasks": {
            "count": 4, "oldest": [{"id": "TASK-0005", "days": 90, "waiting_for": "owner"}, {"id": "TASK-0004", "days": 59},
                                   {"id": "TASK-0006", "days": 29}],
            "advice": "No update for 21 days or more: update, finish or cancel them. Ask the owner about those that wait "
                      "for the owner."}})
        self.assertNotIn("reminders", self.read_at(kb, "2025-12-01T12:00:00+00:00"), "a clock behind the dates is no error")
        self.assertNotIn("reminders", kb.cli("guest", "read", "{}")["result"], "a guest cannot act on them")
        rows[0]["status"], rows[4]["status"], rows[2]["status"] = "completed", "active", "awaiting_owner"
        kb.import_records(rows)
        due = self.read_at(kb, now)
        self.assertEqual(due["reminders"]["stale_tasks"]["advice"], "No update for 21 days or more: update, finish or cancel "
                         "them.", "the task that waits for the owner is not among the three named")
        self.assertRegex(due["reminders"]["current_task"], "^TASK-0001 is completed: .*core.current_task .*null")
        self.assertEqual(due["results"][0], first["results"][0], "the content of the page is unchanged")
        meta = {key: value for key, value in due.items() if key != "results"}
        self.assertLess(len(json.dumps(meta, ensure_ascii=False).encode()) / 3, 225, "half the page reserve")
        pages, page = [], self.read_at(kb, now, {"budget": 600})
        self.assertIn("reminders", page)
        while not page["complete"]:
            pages.extend(page["results"])
            page = self.read_at(kb, now, {"continue": page["continue"]})
            self.assertNotIn("reminders", page)
        self.assertGreater(len(pages + page["results"]), 3)
        self.assertNotIn("reminders", self.read_at(kb, now, {"ids": ["TASK-0002"]}))

    def test_reminders_know_every_task_status(self):
        final = KB(self).engine_script("import json\nfrom fist_kb._engine import kb_read\n"
                                       "print(json.dumps(sorted(kb_read.FINAL_TASK)))\n")
        schema = json.loads((PACKAGE / "_engine" / "kb_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(set(schema["kinds"]["task"]["statuses"]) - set(final),
                         {"active", "awaiting_owner", "blocked", "paused"}, "decide whether a new status is final")

    def test_binding_refuses_moved_kb(self):
        kb = KB(self)
        moved = kb.root.parent / "moved"
        shutil.copytree(kb.root, moved)
        self.assertEqual(kb.run("--kb", moved / "KnowledgeBase", "read")["error"]["code"], "invalid_state")


def v07_kb(folder: Path, records: list[dict], core: dict, sources: dict) -> Path:
    """Write a synthetic v07-shaped KnowledgeBase with consistent hashes."""
    folder.mkdir(parents=True)
    records_bytes = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in records).encode()
    sources_bytes = (json.dumps(sources, ensure_ascii=False, indent=2) + "\n").encode()
    (folder / "records.jsonl").write_bytes(records_bytes)
    (folder / "sources.json").write_bytes(sources_bytes)
    core = {**core, "state_files": {"records_jsonl_sha256": hashlib.sha256(records_bytes).hexdigest().upper(),
                                    "sources_json_sha256": hashlib.sha256(sources_bytes).hexdigest().upper()}}
    (folder / "core.json").write_text(json.dumps(core, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return folder


class MigrationTest(unittest.TestCase):
    """Migration is lossless and puts each kind of 0.3.x (v07) content where USAGE.md says."""

    def test_synthetic_v07(self):
        kb = KB(self, init=False)
        records = [
            {"id": "FACT-0001", "kind": "observed_fact", "status": "open", "title": "Current work state",
             "statement": "S" * 12000, "tags": ["Current Plan", "ops"], "uncertainty": "unclear",
             "resolution_notes": [{"note": "first", "observed_at": "2026-10-01"}, {"note": "second", "observed_at": "2026-10-02", "by": "x"}],
             "prior_statement_20261014": "the old statement", "phase_log_20261020": {"step": 3, "ok": True},
             "origin": {"type": "field_observation", "observed_at": "2026-10-01", "extra": "kept"},
             "related_record_ids": ["DEC-0001", "DEC-0001"], "created_at": "2026-10-01T00:00:00+00:00"},
            {"id": "DEC-0001", "kind": "owner_decision", "status": "active", "statement": "Never migrate in place.",
             "quote": "Never in place", "action": ["a", "b"], "no_compat_ever_2026_10_14": "verbatim owner rule",
             "current_resolution": {"note": "still applies", "record_ids": ["FACT-0001"]}},
            {"id": "REC-0001", "kind": "recommendation", "status": "resolved", "title": "Lesson",
             "statement": "Check the base branch.", "limitations": "Linux only", "applicability": "always"},
        ]
        core = {"schema_version": 1, "kb_revision": 7, "experiment": {"root": "/old", "purpose": "Old purpose", "owner": "Owner"},
                "routes": {"current_plan": {"record_ids": ["FACT-0001", "REC-0001"]}}, "pinned_record_ids": ["DEC-0001"],
                "owner_decision_ids": ["DEC-0001"], "next_decision_order": ["Q-0009?"]}
        old = v07_kb(kb.root.parent / "old" / "KnowledgeBase", records, core, {"catalog_revision": 3, "sources": []})
        before = {path.name: path.read_bytes() for path in old.iterdir()}
        result = kb.cli("admin", "migrate-v07", "--from", str(old), "--by", "test")
        self.assertTrue(result["ok"], result)
        report = result["report"]
        self.assertEqual(report["lossless"]["mismatch_count"], 0, report)
        self.assertGreater(report["lossless"]["checked_fields"], 20)
        self.assertEqual({path.name: path.read_bytes() for path in old.iterdir()}, before)
        self.assertIn("FACT-0001: open -> active", report["status_remapped"])
        self.assertIn("REC-0001: resolved -> historical", report["status_remapped"])
        self.assertEqual(report["imported_fields"].get("phase_log_20261020"), 1)
        self.assertEqual(report["task_candidates"], ["FACT-0001"])
        export = kb.cli("admin", "export")
        rows = {row["id"]: row for row in export["records"]}
        self.assertEqual(rows["FACT-0001"]["statement"], "S" * 12000)
        self.assertEqual(rows["FACT-0001"]["limits"], "unclear")
        self.assertEqual(rows["FACT-0001"]["topics"], ["current_plan", "ops"])
        self.assertEqual(rows["FACT-0001"]["related"], ["DEC-0001"])
        self.assertEqual(rows["DEC-0001"]["resolution"], {"note": "still applies", "ids": ["FACT-0001"]})
        self.assertEqual(rows["REC-0001"]["limits"], "Linux only")
        self.assertEqual(export["core"]["routes"]["current_plan"]["lead"], ["FACT-0001", "REC-0001"])
        self.assertEqual(export["core"]["pinned"], ["DEC-0001"])
        logs = [entry for entry in export["journal"] if entry["type"] == "log" and entry["id"] == "FACT-0001"]
        self.assertEqual([entry["text"] for entry in logs if entry["text"] in {"first", "second"}], ["first"])
        history = [entry for entry in export["journal"] if entry["type"] == "history"]
        self.assertEqual(history[0]["field"], "prior_statement_20261014")
        self.assertTrue(kb.cli("admin", "validate")["ok"])
        self.assertTrue(kb.read({"ids": ["FACT-0001"]})["ok"])
        self.assertEqual(kb.cli("admin", "migrate-v07", "--from", str(old), "--by", "test")["error"]["code"],
                         "already_initialized")
        state = kb.state_bytes()
        dry = kb.cli("admin", "migrate-v07", "--from", str(old), "--by", "test", "--dry-run")
        self.assertEqual((dry["ok"], dry["published"], dry["report"]["lossless"]["mismatch_count"]), (True, False, 0))
        self.assertEqual(kb.state_bytes(), state)
        self.assertEqual({path.name: path.read_bytes() for path in old.iterdir()}, before)
        # The migrated KB is writable at once: create the task record and point core at it.
        result = kb.write({"changes": [new("task", "Resume", "Continue the migrated work.", ref="t", rules=["DEC-0001"]),
                                       {"core": {"current_task": "$t"}}]})
        self.assertEqual(result["outcome"], "committed", result)

    def test_a_long_non_ascii_purpose_and_owner_are_cut_to_fit_and_kept_whole_in_the_log(self):
        kb = KB(self, init=False)
        experiment = {"purpose": "Čuvanje znanja o obradi računa. " + "č" * 500, "owner": "Љ" * 60}
        old = v07_kb(kb.root.parent / "old5" / "KnowledgeBase", [], {"kb_revision": 1, "experiment": experiment},
                     {"sources": []})
        result = kb.cli("admin", "migrate-v07", "--from", str(old), "--by", "test")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["report"]["navigation_changes"], {"purpose_clipped": True, "owner_clipped": True})
        export = kb.cli("admin", "export")
        for key, limit in (("purpose", 600), ("owner", 80)):
            stored = export["core"][key]
            self.assertTrue(stored.endswith("…") and experiment[key].startswith(stored[:-1]), stored)
            self.assertIn(limit - len(stored.encode()), (0, 1), "as much as fits")
        label = "imported core experiment: "
        logged = [entry["text"] for entry in export["journal"] if entry["type"] == "log" and entry["text"].startswith(label)]
        self.assertEqual([json.loads(text[len(label):]) for text in logged], [experiment])

    def test_repeated_pins_labelled_notes_and_routes_of_the_same_name_survive(self):
        kb = KB(self, init=False)
        label = "imported note: "
        notes = [{"note": label + "copied by hand", "observed_at": "2026-10-01"}, {"note": label + '{"a": 1}', "observed_at": "x"}]
        records = [{"id": f"FACT-000{n}", "kind": "observed_fact", "status": "active", "statement": "x"} for n in (1, 2, 3)]
        records[0]["notes"] = notes
        one, two, three = ("FACT-0001", "FACT-0002", "FACT-0003")
        routes = {"Ћирилица": [one, two], "Друга": [two, one], "Current Plan": [three, one], "current_plan": [two, three]}
        core = {"kb_revision": 1, "pinned_record_ids": [two, one, two],
                "routes": {name: {"record_ids": ids} for name, ids in routes.items()}}
        old = v07_kb(kb.root.parent / "old6" / "KnowledgeBase", records, core, {"sources": []})
        result = kb.cli("admin", "migrate-v07", "--from", str(old), "--by", "test")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["report"]["navigation_changes"]["route_renamed"],
                         {"Ћирилица": "untitled", "Друга": "untitled_2", "Current Plan": "current_plan_2"})
        export = kb.cli("admin", "export")
        self.assertEqual({name: route["lead"] for name, route in export["core"]["routes"].items()},
                         {"untitled": [one, two], "untitled_2": [two, one], "current_plan_2": [three, one],
                          "current_plan": [two, three]})
        self.assertEqual(export["core"]["pinned"], [two, one])
        logged = [entry["text"] for entry in export["journal"] if entry["type"] == "log" and entry["id"] == one]
        self.assertEqual([json.loads(text[len(label):]) for text in logged if text.startswith(label)], notes)

    def test_every_command_names_the_old_layout_instead_of_damage(self):
        kb = KB(self, init=False)
        kb.kb.rmdir()
        v07_kb(kb.kb, [], {"schema_version": 1, "kb_revision": 1}, {"sources": []})
        before = {path.name: path.read_bytes() for path in kb.kb.iterdir()}
        written = kb.write({"changes": [new("observed_fact", "A", "a")]})
        self.assertEqual(written["outcome"], "not_written")
        self.assertIn("migrate-v07", written["next"])
        results = [written, kb.read(), *(kb.cli("admin", name) for name in ("validate", "export", "recover")),
                   kb.cli("prepare", "verify", "SRC-0001"), kb.cli("guest", "info")["result"]]
        self.assertEqual({result["error"]["code"] for result in results}, {"v07_kb_requires_migration"})
        self.assertEqual({path.name: path.read_bytes() for path in kb.kb.iterdir()}, before)

    def test_lossless_check_blocks_publication(self):
        kb = KB(self, init=False)
        records = [{"id": "Q-0001", "kind": "open_question", "status": "open", "statement": "Which one?",
                    "odd_field": "must survive"}]
        old = v07_kb(kb.root.parent / "old2" / "KnowledgeBase", records,
                     {"kb_revision": 1, "experiment": {"purpose": "p"}}, {"sources": []})
        # Drop every imported-field log entry before the check runs: the check must refuse and publish nothing.
        script = (
            "import sys, json\nfrom fist_kb._engine import kb_migrate as m\n"
            "m.Migration.logged = lambda self, rid, key, label, value, when: None\n"
            "print(json.dumps(m.migrate(sys.argv[1], 'test')))\n")
        result = kb.engine_script(script, str(old))
        self.assertFalse(result["published"])
        self.assertEqual(result["report"]["lossless"]["mismatches"][0]["field"], "odd_field")
        self.assertFalse((kb.kb / "core.json").exists())

    def test_type_and_order_exactness(self):
        kb = KB(self, init=False)
        records = [{"id": "FACT-0001", "kind": "observed_fact", "status": "active", "statement": "x", "count": 1,
                    "flag": True, "ratio": 1.0, "nothing": None, "order": ["b", "a"], "nested": {"k": [1, {"z": 0}]}}]
        old = v07_kb(kb.root.parent / "old3" / "KnowledgeBase", records, {"kb_revision": 1}, {"sources": []})
        script = (
            "import sys, json\nfrom fist_kb._engine import kb_migrate as m\n"
            "real = m.Migration.rebuild\n"
            "def bent(self, state, rid, key, value):\n"
            "    got = real(self, state, rid, key, value)\n"
            "    return 1 if got is True else got\n"
            "if sys.argv[2] == 'bent': m.Migration.rebuild = bent\n"
            "print(json.dumps(m.migrate(sys.argv[1], 'test')))\n")
        run = lambda mode: kb.engine_script(script, str(old), mode)
        bent = run("bent")
        self.assertFalse(bent["published"])
        self.assertEqual(bent["report"]["lossless"]["mismatches"], [{"id": "FACT-0001", "field": "flag",
                                                                     "problem": "value differs"}])
        exact = run("exact")
        self.assertTrue(exact["published"], exact)

    def test_prepared_evidence_is_copied(self):
        kb = KB(self, init=False)
        original = kb.root / "evidence.txt"
        original.write_text("The heron count was 41.\n", encoding="utf-8")
        source_sha = hashlib.sha256(original.read_bytes()).hexdigest().upper()
        prepared = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in (
            {"type": "meta", "source_id": "SRC-0001", "source_sha256": source_sha, "coverage": {"text": "complete"}},
            {"type": "text", "locator": "line:1", "text": "The heron count was 41."})).encode()
        old = kb.root.parent / "old4" / "KnowledgeBase"
        sources = {"sources": [{"source_id": "SRC-0001", "locator": {"type": "file", "path": str(original)},
                                "sha256": source_sha, "preparation": {"status": "prepared", "path": "prepared/SRC-0001.jsonl",
                                "prepared_sha256": hashlib.sha256(prepared).hexdigest().upper()}},
                               {"source_id": "SRC-0002", "locator": {"type": "url", "url": "https://example.invalid/x"},
                                "preparation": {"status": "prepared", "path": "prepared/SRC-0002.jsonl",
                                                "prepared_sha256": "0" * 64}}]}
        v07_kb(old, [], {"kb_revision": 1}, sources)
        (old / "prepared").mkdir()
        (old / "prepared" / "SRC-0001.jsonl").write_bytes(prepared)
        result = kb.cli("admin", "migrate-v07", "--from", str(old), "--by", "test")
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["report"]["prepared_copied"], result["report"]["prepared_not_copied"]),
                         (["SRC-0001"], ["SRC-0002"]))
        evidence = [part for part in kb.read({"query": "heron count"})["results"] if "evidence" in part]
        self.assertEqual(evidence[0]["locator"], "line:1")


class PrepareTest(unittest.TestCase):
    """Source preparation publishes prepared evidence as one revision; search and deep validation use it."""

    def prepare(self, kb: KB, *args: str) -> dict:
        return kb.cli("prepare", *args, "--compact")

    def test_prepare_search_verify(self):
        kb = KB(self)
        data = kb.root / "suppliers.csv"
        data.write_text("supplier;delimiter\nAcme;semicolon\nBeta;comma\n", encoding="utf-8")
        page = kb.root / "notes.html"
        page.write_text("<html><body><p>The quarterly flamingo audit passed.</p><script>alert(1)</script></body></html>",
                        encoding="utf-8")
        result = kb.write({"changes": [{"source": {"locator": {"type": "file", "path": str(data)}}},
                                       {"source": {"locator": {"type": "file", "path": str(page)}}}]})
        self.assertEqual(result["outcome"], "committed", result)
        prepared = self.prepare(kb, "prepare", "SRC-0001", "SRC-0002", "--actor", "test")
        self.assertEqual(prepared["outcome"], "committed", prepared)
        self.assertEqual({row["source_id"] for row in prepared["prepared"]}, {"SRC-0001", "SRC-0002"})
        self.assertEqual(self.prepare(kb, "prepare", "SRC-0001", "--actor", "test")["status"], "NO-OP")
        found = kb.read({"query": "flamingo audit"})
        evidence = [part for part in found["results"] if "evidence" in part]
        self.assertEqual(evidence[0]["evidence"], "SRC-0002", found)
        self.assertNotIn("alert", json.dumps(found))
        self.assertTrue(self.prepare(kb, "verify", "SRC-0001")["ok"])
        self.assertTrue(kb.cli("admin", "validate", "--deep")["ok"])
        changes = kb.read({"changes_since": 2})
        self.assertEqual(changes["results"][0]["ops"][0]["op"], "prepare")
        prepared_file = kb.kb / "prepared" / "SRC-0002.jsonl"
        prepared_file.write_bytes(prepared_file.read_bytes() + b"\n")
        self.assertEqual([part for part in kb.read({"query": "flamingo"})["results"] if "evidence" in part], [])
        deep = kb.cli("admin", "validate", "--deep")
        self.assertEqual((deep["ok"], deep["sources"]["prepared_changed"]), (False, ["SRC-0002"]))
        self.assertFalse(self.prepare(kb, "verify", "SRC-0002")["ok"])
        data.write_text("changed\n", encoding="utf-8")
        refused = self.prepare(kb, "prepare", "SRC-0001", "--actor", "test", "--upgrade")
        self.assertEqual((refused["outcome"], refused["error"]["code"]), ("not_written", "prepare_failed"))


class LineageAndRankingTest(unittest.TestCase):
    """Source revisions keep the old identity and are checked against history; superseded records rank lower."""

    def test_revise_source_with_and_without_git(self):
        kb = KB(self)
        data = kb.root / "measure.txt"
        data.write_text("value 1\n", encoding="utf-8")
        git = shutil.which("git")
        commit = None
        if git:
            run = lambda *args: subprocess.run([git, *args], cwd=kb.root, capture_output=True, text=True, timeout=60)
            run("init", "-q")
            run("add", "measure.txt")
            run("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "fixture")
            commit = run("rev-parse", "HEAD").stdout.strip()
        kb.write({"changes": [{"source": {"locator": {"type": "file", "path": str(data)}}},
                              new("owner_decision", "Remeasure", "The owner asked for a remeasurement.", ref="d")]})
        same = kb.write({"changes": [{"source": {"revises": "SRC-0001", "reason": "remeasured", "record_ids": ["DEC-0001"],
                                                 "history_unavailable_reason": "no copy"}}]})
        self.assertEqual(same["error"]["code"], "no_change")
        data.write_text("value 2\n", encoding="utf-8")
        history = {"git_commit": commit} if commit else {"history_unavailable_reason": "git not installed"}
        revised = kb.write({"changes": [{"source": {"ref": "s", "revises": "SRC-0001", "reason": "remeasured",
                                                    "record_ids": ["DEC-0001"], **history}}]})
        self.assertEqual(revised["ids"], {"s": "SRC-0002"}, revised)
        deep = kb.cli("admin", "validate", "--deep")
        self.assertTrue(deep["ok"], deep)
        self.assertEqual(deep["sources"]["unchanged"], ["SRC-0002"])
        self.assertEqual(deep["sources"]["history_verified" if commit else "history_unavailable"], ["SRC-0001"])
        again = kb.write({"changes": [{"source": {"revises": "SRC-0001", "reason": "x", "record_ids": ["DEC-0001"],
                                                  "history_unavailable_reason": "x"}}]})
        self.assertEqual(again["error"]["code"], "value_invalid")
        guest = kb.cli("guest", "read", json.dumps({"ids": ["SRC-0001"]}))
        self.assertEqual(guest["result"]["results"][0]["source"]["supersession"]["source_id"], "SRC-0002")

    def test_equal_scores_follow_route_lead_order(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "Alpha", "Unrelated text.", ref="a", topics=["build_method"]),
                              new("recommendation", "Beta", "Other unrelated text.", ref="b", topics=["build_method"]),
                              {"core": {"route": {"topic": "build_method", "lead": ["$b", "$a"]}}}]})
        results = kb.read({"query": "build method"})["results"]
        self.assertEqual([part["id"] for part in results], ["REC-0001", "FACT-0001"])

    def test_word_forms_use_the_boundaries_of_whole_words(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "Reader", "Semicolons separate the columns.", topics=["csv_import"]),
                              new("observed_fact", "Nightly job", "The job name is re-import.", topics=["jobs"]),
                              new("observed_fact", "Version tag", "Tagged as import2.", topics=["tags"])]})
        for query in ("import", "importing", "imports"):
            with self.subTest(query=query):
                found = [part["id"] for part in kb.read({"query": query})["results"]]
                self.assertEqual(found[:2], ["FACT-0001", "FACT-0002"], "the topic outranks the statement")
        self.assertEqual(kb.read({"query": "importing"})["matches"], 2)

    def test_only_a_form_of_the_word_counts_in_full(self):
        kb = KB(self)
        kb.write({"changes": [
            new("observed_fact", "Beta", "The statement is final. The status is green. The panel is static."),
            new("observed_fact", "Alpha", "The station is open on Monday.")]})
        results = kb.read({"query": "station"})["results"]
        self.assertEqual([part["id"] for part in results], ["FACT-0002", "FACT-0001"], "still found, but last")
        self.assertGreater(results[0]["score"], results[1]["score"])
        forms = [("importing", "importer"), ("queries", "query"), ("verified", "verification"), ("commits", "committed"),
                 ("creation", "creators"), ("deployed", "deployments"), ("approved", "approval"), ("takes", "taken"),
                 ("mentions", "mentioned"), ("notes", "noted")]
        others = [("station", "statement"), ("station", "status"), ("importing", "importance"), ("reads", "readme"),
                  ("port", "import")]  # The last one is the lowest strength: inside a word.
        strengths = kb.engine_script("import json, sys\nfrom fist_kb._engine.kb_read import match_strength\n"
                                     "print(json.dumps([match_strength(*pair) for pair in json.loads(sys.argv[1])]))",
                                     json.dumps(forms + others))
        self.assertEqual(strengths[:len(forms)], [1.0] * len(forms))
        self.assertEqual(strengths[len(forms):], [strengths[-1]] * len(others))
        self.assertTrue(0 < strengths[-1] < 0.5)

    def test_many_matching_log_entries_do_not_swamp(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "Phase log", "Daily notes.", ref="p"),
                              new("observed_fact", "Flamingo count", "The flamingo count is 41.")]})
        for _ in range(2):
            kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "checked the flamingo pen"}}] * 150})
        results = kb.read({"query": "flamingo"})["results"]
        self.assertEqual([part["id"] for part in results][:2], ["FACT-0002", "FACT-0001"])
        self.assertEqual(results[1]["more_places"], 297)

    def test_superseded_records_rank_lower(self):
        kb = KB(self)
        kb.write({"changes": [new("recommendation", "Old lesson", "Retry the import with semicolons."),
                              new("recommendation", "New lesson", "Retry the import with commas, not semicolons.", ref="n")]})
        kb.write({"changes": [{"status": {"id": "REC-0001", "status": "superseded", "by": "REC-0002"}}]})
        results = kb.read({"query": "retry import semicolons"})["results"]
        self.assertEqual([part["id"] for part in results], ["REC-0002", "REC-0001"])
        self.assertEqual(results[1]["superseded_by"], "REC-0002")


class GuestTest(unittest.TestCase):
    """The guest reader checks its dependencies, returns fingerprints, writes nothing and honours guest_reads."""

    def guest(self, kb: KB, *args: str, env: dict[str, str] | None = None) -> dict:
        return kb.cli("guest", *args, env=env)

    def test_guest_reads(self):
        kb = KB(self)
        kb.write({"changes": [new("owner_decision", "Ownership", "Each agent owns its KB.", topics=["rules"])]})
        before = kb.state_bytes()
        listing = sorted(str(path) for path in kb.kb.rglob("*"))
        info = self.guest(kb, "info")
        self.assertTrue(info["ok"], info)
        self.assertEqual((info["interface_version"], info["owner"], info["kb_revision"]), (2, "Owner", 2))
        read = self.guest(kb, "read", json.dumps({"query": "owns"}))
        self.assertEqual(read["result"]["results"][0]["id"], "DEC-0001")
        self.assertEqual(len(read["record_fingerprints"]["DEC-0001"]), 64)
        self.assertEqual(kb.state_bytes(), before)
        self.assertEqual(sorted(str(path) for path in kb.kb.rglob("*")), listing)
        self.assertFalse(self.guest(kb, "write", "{}")["ok"])
        kb.write({"changes": [{"core": {"guest_reads": False}}]})
        self.assertEqual(self.guest(kb, "read", "{}")["result"]["error"]["code"], "guest_access_disabled")
        changed = changed_package(self, kb)
        self.assertEqual(self.guest(kb, "info", env=changed)["result"]["error"]["code"], "reader_dependency_changed")
        self.assertEqual(sorted(str(path) for path in kb.kb.rglob("*")), listing)


class DiagnosticRegressionTests(unittest.TestCase):
    def test_true_and_false_are_not_numbers(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "Fact", "One")]})
        kb.write({"changes": [{"set": {"id": "FACT-0001", "fields": {"title": "Changed"}}}]})
        before = kb.state_bytes()
        for request in ({"kinds": ["observed_fact"], "limit": True}, {"ids": ["FACT-0001"], "log": True},
                        {"ids": ["FACT-0001"], "log": {"from": True}}, {"ids": ["FACT-0001"], "log": {"to": False}},
                        {"changes_since": True}, {"changes_since": False}, {"budget": True}):
            with self.subTest(request=request):
                self.assertEqual(kb.read(request).get("error", {}).get("code"), "request_invalid")
        self.assertEqual(len(kb.read({"ids": ["FACT-0001"], "log": False})["results"]), 1, "false asks for no log")
        change = {"log": {"id": "FACT-0001", "text": "x"}}
        self.assertEqual(kb.write({"changes": [change], "expect_revision": True})["error"]["code"], "request_invalid")
        restore = {"restore": {"id": "FACT-0001", "history": True}}
        self.assertEqual(kb.write({"changes": [restore], "expect_revision": 3})["error"]["code"], "history_unknown")
        self.assertEqual(kb.state_bytes(), before)

    def test_log_origin_paging_retains_metadata(self):
        kb = KB(self)
        kb.write({"changes": [new("task", "Task", "Synthetic", ref="t"),
                              {"core": {"current_task": "$t"}}]})
        origins = [{"type": "peer_message", "by": "Source author", "reason": "source"},
                   {"type": "observation", "reason": "r" * 2000}]
        texts = ["long log " + "x" * 1000, "Short text with a large origin"]
        for text, origin in zip(texts, origins):
            self.assertEqual(kb.write({"changes": [{"log": {"id": "TASK-0001", "text": text,
                                                              "origin": origin}}]})["outcome"], "committed")
        before = kb.state_bytes()

        def check(parts):
            for number, (text, origin) in enumerate(zip(texts, origins), 1):
                rows = [row for row in parts if row.get("log") == number]
                self.assertGreater(len(rows), 1, "The regression must force fragmentation")
                self.assertTrue(all("json" in row for row in rows), "All log metadata must survive chunks")
                whole = json.loads("".join(row["json"] for row in rows))
                self.assertEqual((whole["text"], whole["origin"], whole["by"]), (text, origin, "test"))
                self.assertIn("at", whole)

        check(kb.all_parts({"ids": ["TASK-0001"], "log": "all", "budget": 600}))
        check(kb.all_parts({"budget": 600}))
        request = {"ids": ["TASK-0001"], "log": "all", "budget": 600}
        guest_parts = []
        while True:
            result = kb.cli("guest", "read", json.dumps(request))
            self.assertTrue(result["ok"], result)
            guest_parts.extend(result["result"]["results"])
            if result["result"]["complete"]:
                break
            request = {"continue": result["result"]["continue"]}
        check(guest_parts)
        self.assertEqual(kb.state_bytes(), before)
        kb.write({"changes": [{"log": {"id": "TASK-0001", "text": "z" * 1000}}]})
        legacy = [row for row in kb.all_parts({"ids": ["TASK-0001"], "log": {"from": 3, "to": 3}, "budget": 600})
                  if row.get("log") == 3]
        self.assertGreater(len(legacy), 1)
        self.assertEqual("".join(row["text"] for row in legacy), "z" * 1000)
        self.assertTrue(all("json" not in row and "origin" not in row for row in legacy))

    def test_log_origin_returned(self):
        kb = KB(self)
        kb.write({"changes": [new("task", "Task", "Synthetic task", ref="t"),
                              {"core": {"current_task": "$t"}}]})
        origin = {"type": "peer_message", "by": "Source author", "at": "2026-01-01",
                  "channel": "Example source", "reason": "Original report, not the recorder"}
        result = kb.write({"changes": [{"log": {"id": "TASK-0001", "text": "Finding", "origin": origin}}]})
        journal = [json.loads(line) for line in (kb.kb / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(row.get("origin") == origin for row in journal))
        self.assertEqual(result["changes"][0].get("origin"), origin)
        before = kb.state_bytes()
        for request in ({"ids": ["TASK-0001"], "log": "all"}, {},
                        {"ids": ["TASK-0001"], "log": {"from": 1, "to": 1}, "budget": 600}):
            rows = kb.all_parts(request)
            self.assertEqual(next(row for row in rows if row.get("log") == 1).get("origin"), origin)
        guest = kb.cli("guest", "read", json.dumps({"ids": ["TASK-0001"], "log": "all"}))
        self.assertTrue(guest["ok"], guest)
        self.assertEqual(next(row for row in guest["result"]["results"] if row.get("log") == 1).get("origin"), origin)
        self.assertEqual(kb.state_bytes(), before)
        plain = kb.write({"changes": [{"log": {"id": "TASK-0001", "text": "No supplied origin"}}]})
        self.assertNotIn("origin", plain["changes"][0])
        self.assertNotIn("origin", next(row for row in kb.all_parts({"ids": ["TASK-0001"], "log": "all"}) if row.get("log") == 2))

    def test_stale_preview_diagnostic_and_reconfirmation(self):
        kb = KB(self)
        kb.write({"changes": [new("observed_fact", "Fact", "Synthetic")]})
        preview = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "Previewed"}}], "preview": True})
        self.assertEqual(preview["outcome"], "preview")
        kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "Another write"}}]})
        self.assertFalse(list((kb.kb / ".pending").glob("P*.json")))
        before = kb.state_bytes()
        stale = kb.write({"confirm": preview["preview_id"]})
        self.assertEqual((stale["outcome"], stale["error"]["code"]), ("not_written", "preview_stale"))
        self.assertIn(str(preview["base_revision"]), stale["error"]["message"])
        self.assertIn(str(kb.seen), stale["error"]["message"])
        self.assertIn("ID", stale["error"]["message"])
        for bad in ("not-a-preview", "../outside", "P\u0662-0000000000000000", f"P{kb.seen}-0000000000000000", f"P{kb.seen+1}-0000000000000000"):
            self.assertEqual(kb.write({"confirm": bad})["error"]["code"], "preview_unknown")
        # A fabricated digest on an old revision is also obsolete, but must not be represented as an issued preview.
        fabricated = kb.write({"confirm": f"P{preview['base_revision']}-0000000000000000"})
        self.assertEqual(fabricated["error"]["code"], "preview_stale")
        self.assertIn("ID", fabricated["error"]["message"])
        self.assertEqual(kb.state_bytes(), before)
        fresh = kb.write({"changes": [{"log": {"id": "FACT-0001", "text": "Fresh"}}], "preview": True})
        self.assertEqual(kb.write({"confirm": fresh["preview_id"]})["outcome"], "committed")
        committed = kb.state_bytes()
        consumed = kb.write({"confirm": fresh["preview_id"]})
        self.assertEqual(consumed["error"]["code"], "preview_stale")
        self.assertEqual(consumed["next"], consumed["error"]["hint"])
        self.assertIn("prior confirmation's outcome", consumed["next"])
        self.assertEqual(kb.state_bytes(), committed)

    def test_request_id_conflict_advice_and_replay(self):
        kb = KB(self)
        request = {"changes": [new("observed_fact", "First", "One")], "request_id": "same-id"}
        first = kb.write(request)
        before = kb.state_bytes()
        different = {**request, "changes": [new("observed_fact", "Second", "Two")]}
        conflict = kb.write(different)
        self.assertEqual((conflict["outcome"], conflict["error"]["code"]), ("not_written", "request_id_conflict"))
        self.assertEqual(conflict["next"], conflict["error"]["hint"])
        self.assertIn("new request_id", conflict["next"])
        self.assertEqual(kb.state_bytes(), before)
        again = kb.write(request)
        self.assertTrue(again["repeated"])
        self.assertEqual(again["revision"], first["revision"])
        self.assertEqual(kb.state_bytes(), before)
        self.assertEqual(kb.write({**different, "request_id": "new-id"})["outcome"], "committed")


class OperationShapeHintTest(unittest.TestCase):
    """Diagnostic wrappers never execute or rewrite the caller's malformed request."""

    def test_unique_and_ambiguous_shapes_are_bounded_diagnostics_only(self):
        kb = KB(self)
        kb.write({"changes": [new("task", "Existing task", "Retain its state.")]})
        before = kb.state_bytes()
        cases = [
            ({"id": "TASK-0001", "fields": {"next": "Wait"}}, "set"),
            ({"id": "TASK-0001", "text": "PRIVATE_PAYLOAD" * 4000}, "log"),
            ({"kind": "task", "title": "Title", "statement": "Statement"}, "new"),
            ({"id": "TASK-0001", "status": "completed"}, "status"),
            ({"op": "log", "id": "TASK-0001", "fields": {"next": "Still set"}}, "set"),
            ({"id": "TASK-0001", "fields": {"next": "Wait"}, "text": "Ambiguous"}, None),
            ({"kind": "task", "title": "New?", "id": "TASK-0001", "status": "completed"}, None),
            ({"op": "set"}, None), ({"new": {}, "log": {}}, None), ({"frobnicate": {}}, None), ([], None),
        ]
        signatures = {"set": ("id", "fields"), "log": ("id", "text"),
                      "new": ("kind", "title"), "status": ("id", "status")}
        for change, verb in cases:
            with self.subTest(verb=verb):
                result = kb.write({"changes": [new("observed_fact", "Prefix", "Must not publish."), change],
                                   "request_id": "shape-retry"})
                self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", "operation_invalid"), result)
                hint = result["error"]["hint"]
                if verb is None:
                    self.assertIn("No unique operation wrapper", hint)
                    self.assertNotIn('{"log":', hint)
                else:
                    self.assertIn('{"' + verb + '":', hint)
                    for key in signatures[verb]:
                        self.assertIn(key, hint)
                if isinstance(change, dict) and "op" in change:
                    self.assertIn("stray 'op'", hint)
                self.assertNotIn("PRIVATE_PAYLOAD", hint)
                self.assertLess(len(hint.encode("utf-8")), 512)
                self.assertLess(len(json.dumps(result).encode("utf-8")), 2048)
                self.assertEqual(kb.state_bytes(), before)
        corrected = {"changes": [{"log": {"id": "TASK-0001", "text": "Explicit correction by caller."}}],
                     "request_id": "shape-retry"}
        first = kb.write(corrected)
        self.assertEqual(first["outcome"], "committed", first)
        committed = kb.state_bytes()
        repeated = kb.write(corrected)
        self.assertTrue(repeated["repeated"], repeated)
        self.assertEqual(repeated["revision"], first["revision"])
        self.assertEqual(kb.state_bytes(), committed)

    def test_stringified_changes_array_is_not_parsed_or_executed(self):
        kb = KB(self)
        before = kb.state_bytes()
        for changes in (json.dumps([new("task", "Not created", "Encoded as a string.")]), "not JSON"):
            result = kb.write({"changes": changes})
            self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", "request_invalid"), result)
            self.assertEqual(result["error"]["message"], "changes must be a JSON array, not a string")
            self.assertEqual(kb.state_bytes(), before)

    def test_a_request_key_inside_a_change_is_sent_beside_changes(self):
        kb = KB(self)
        kb.write({"changes": [new("task", "Task", "Synthetic")]})
        before = kb.state_bytes()
        change = {"set": {"id": "TASK-0001", "fields": {"next": "x"}}}
        cases = [({**change, "expect_revision": 2}, "operation_invalid", "expect_revision"),
                 ({"log": {"id": "TASK-0001", "text": "x", "by": "Agent"}}, "operation_invalid", "by"),
                 ({"core": {"current_task": "TASK-0001", "preview": True}}, "operation_invalid", "preview"),
                 (new("observed_fact", "A", "a", request_id="r"), "field_not_allowed", "request_id"),
                 (new("owner_decision", "A", "a", note="why"), "field_not_allowed", "note"),
                 ({"status": {"id": "TASK-0001", "status": "completed", "by": "Agent"}}, "operation_invalid", "by")]
        for change, code, key in cases:
            with self.subTest(change=change):
                error = kb.write({"changes": [change]})["error"]
                self.assertEqual(error["code"], code)
                self.assertRegex(error["hint"], key + r' belongs beside changes, .*\{"changes": \[\.\.\.\], "' + key + '": ')
                self.assertNotIn("Did you mean", error["hint"], "note is no slip for quote")
        unwrapped = {"id": "TASK-0001", "status": "completed", "by": "TASK-0002"}
        self.assertNotIn("beside changes", kb.write({"changes": [unwrapped]})["error"]["hint"], "by belongs to status")
        self.assertEqual(kb.state_bytes(), before)


class ShortFormTest(unittest.TestCase):
    """{"do": WORD, ...}: one job per call with plain values; the same commit as the changes it stands for."""

    def call(self, kb: KB, **request) -> dict:
        return kb.write(request, host=False)  # The caller gives expect_revision itself, as over MCP.

    def refused(self, kb: KB, code: str, hint: str, **request) -> dict:
        before = kb.state_bytes()
        result = self.call(kb, **request)
        self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", code), result)
        self.assertRegex(result["error"]["hint"], hint)
        self.assertNotRegex(json.dumps(result), r"change \d", "the caller wrote no list of changes")
        self.assertEqual(kb.state_bytes(), before)
        return result["error"]

    def committed(self, kb: KB, **request) -> dict:
        result = self.call(kb, **request)
        self.assertEqual(result["outcome"], "committed", result)
        return result

    def filled(self) -> KB:
        kb = KB(self)
        self.committed(kb, do="new", kind="task", title="First", statement="Synthetic", step="a", next="b",
                       current_task="new", expect_revision=1)
        return kb

    def test_each_job_is_one_write_with_exactly_what_was_given(self):
        kb = self.filled()
        self.assertEqual(kb.cli("admin", "export")["core"]["current_task"], "TASK-0001")
        self.committed(kb, do="log", id="TASK-0001", log="A note č")
        self.committed(kb, do="update", id="TASK-0001", expect_revision=3, step="two", next="three", log="Moved on")
        created = self.committed(kb, do="new", kind="owner_decision", title="Semicolons", statement="Use them.", quote="Use ;",
                                 topics="imports, csv_import tests", related="TASK-0001", origin_type="owner_message",
                                 origin_by="Owner", note="why")
        self.assertEqual(created["ids"], {"new": "DEC-0001"})
        second = self.committed(kb, do="new", kind="task", title="Second", statement="Synthetic")
        self.committed(kb, do="update", id="TASK-0001", expect_revision=second["revision"], status="completed",
                       current_task="TASK-0002", log="Done")
        export = kb.cli("admin", "export")
        rows = {row["id"]: row for row in export["records"]}
        self.assertEqual([rows["TASK-0001"][key] for key in ("status", "step", "next")], ["completed", "two", "three"])
        self.assertEqual({key: rows["DEC-0001"][key] for key in ("topics", "related", "origin", "quote")},
                         {"topics": ["imports", "csv_import", "tests"], "related": ["TASK-0001"], "quote": "Use ;",
                          "origin": {"type": "owner_message", "by": "Owner"}})
        self.assertEqual([entry["text"] for entry in export["journal"] if entry["type"] == "log"],
                         ["A note č", "Moved on", "Done"])
        self.assertEqual((export["core"]["current_task"], export["core"]["revision"]), ("TASK-0002", 7))
        self.committed(kb, do="update", id="TASK-0002", expect_revision=7, status="cancelled", current_task="none")
        self.assertIsNone(kb.cli("admin", "export")["core"]["current_task"])
        self.committed(kb, do="update", id="TASK-0001", expect_revision=8, current_task="TASK-0001")
        self.assertEqual(kb.cli("admin", "export")["core"]["current_task"], "TASK-0001")

    def test_a_surplus_argument_is_refused_and_told_where_it_belongs(self):
        kb = self.filled()
        cases = [
            ({"do": "log", "id": "TASK-0001", "log": "x", "step": "y"}, "do=update"),
            ({"do": "log", "id": "TASK-0001", "log": "x", "title": "y"}, "do=new, without id"),
            ({"do": "log", "id": "TASK-0001", "log": "x", "origin_type": "source"}, "Only a new record"),
            ({"do": "log", "id": "TASK-0001", "text": "x"}, "given as log"),
            ({"do": "update", "id": "TASK-0001", "title": "x", "statement": "y", "expect_revision": 2}, "do=new, without id"),
            ({"do": "update", "id": "TASK-0001", "topics": "x", "expect_revision": 2}, "adds without replacing"),
            ({"do": "update", "id": "TASK-0001", "limits": "x", "expect_revision": 2}, "use changes"),
            ({"do": "new", "id": "TASK-0001", "kind": "task", "title": "x", "statement": "y"}, "Leave id out"),
            ({"do": "new", "kind": "task", "title": "x", "statement": "y", "log": "z"}, "do=log"),
            ({"do": "new", "kind": "observed_fact", "title": "x", "statement": "y", "step": "z"}, "do=new takes: .*evidence"),
            ({"do": "new", "kind": "open_question", "title": "x", "statement": "y", "options": "a, b"}, "no plain text"),
            ({"do": "log", "id": "TASK-0001", "log": "x", "changes": []}, "one job with do"),
            ({"do": "log", "id": "TASK-0001"}, "takes: id, log"), ({"do": "update", "id": "TASK-0001", "log": "x"}, "do=log"),
            ({"do": "new", "title": "x", "statement": "y"}, "^Kinds: "), ({"do": "finish", "id": "TASK-0001"}, "mean update"),
            ({"id": "TASK-0001", "log": "x"}, "start with do"), ({}, "do is log, update or new"),
        ]
        for request, hint in cases:
            with self.subTest(request=request):
                self.refused(kb, "request_invalid", hint, **request)
        self.refused(kb, "kind_invalid", "mean observed_fact", do="new", kind="fact", title="x", statement="y")
        self.refused(kb, "request_invalid", "^The kind task has no evidence. It has: .*step", do="update", id="TASK-0001",
                     expect_revision=2, evidence="x")
        for field in ("topics", "related", "sources", "rules"):  # following the hint must not replace a stored list
            hint = self.refused(kb, "request_invalid", "adds without", do="update", id="TASK-0001", expect_revision=2, **{field: "x"})["hint"]
            self.assertIn(f'{{"add": {{"id": "ID", "field": "{field}"', hint)
        self.refused(kb, "request_invalid", "^Leave kind out", do="update", id="TASK-0001", expect_revision=2, step="x", kind="task")

    def test_a_refusal_says_what_works_instead(self):
        kb = self.filled()
        new = {"do": "new", "kind": "task", "title": "x", "statement": "y"}
        self.refused(kb, "value_invalid", 'without brackets and quotes, for example "imports, tests"', **new, topics='["a", "b"]')
        self.refused(kb, "value_invalid", 'for example "DEC-0001, FACT-0002"', **new, related={"id": "TASK-0001"})
        self.refused(kb, "value_invalid", "names of lowercase letters", **new, topics="Uvoz č")
        self.refused(kb, "value_invalid", "IDs of existing records", **new, related="TASK-0099")
        self.refused(kb, "value_invalid", "ID of an existing record", **new, related="$new")
        self.refused(kb, "value_invalid", "ID of an existing record", do="log", id="$new", log="x")
        self.refused(kb, "value_invalid", "without status", **{**new, "kind": "observed_fact"}, status="superseded")
        self.refused(kb, "status_not_allowed", "Use one of active, awaiting_owner", do="update", id="TASK-0001", expect_revision=2,
                     status="superseded")
        self.refused(kb, "field_too_large", "several calls with do=log", do="log", id="TASK-0001", log="x" * 4001)
        self.refused(kb, "request_invalid", "without quotes", do="update", id="TASK-0001", step="x", expect_revision="2")
        self.refused(kb, "request_invalid", "without quotes", do="log", id="TASK-0001", log="x", preview="false")
        self.committed(kb, **new)
        self.refused(kb, "value_invalid", "both id and current_task", do="update", id="TASK-0002", current_task="TASK-0001",
                     expect_revision=3)

    def test_blank_and_null_are_never_stored(self):
        kb = self.filled()
        for value in ("", "  ", "null", " NULL ", None):
            with self.subTest(value=value):
                for key in ("step", "next", "stop", "status", "log"):
                    request = {"step": "x", key: value}
                    self.refused(kb, "value_invalid", f"Leave {key} out", do="update", id="TASK-0001", expect_revision=2, **request)
                self.refused(kb, "value_invalid", "The word none", do="update", id="TASK-0001", expect_revision=2, current_task=value)
                self.refused(kb, "value_invalid", "Leave topics out", do="new", kind="task", title="x", statement="y", topics=value)
        self.refused(kb, "value_invalid", "one plain text", do="log", id="TASK-0001", log={"text": "x"})
        for value in ("", " ", "null"):
            self.refused(kb, "value_invalid", "log is one plain text", do="log", id="TASK-0001", log=value)
            self.refused(kb, "value_invalid", "title is one plain text", do="new", kind="task", title=value, statement="y")
            self.refused(kb, "value_invalid", "the word new", do="new", kind="task", title="x", statement="y", current_task=value)
            for key, hint in (("by", "agent name"), ("note", "Leave note out"), ("request_id", "Leave request_id out")):
                self.refused(kb, "value_invalid", hint, **{"do": "log", "id": "TASK-0001", "log": "x", key: value})
        self.refused(kb, "value_invalid", "Leave topics out", do="new", kind="task", title="x", statement="y", topics="none")
        self.refused(kb, "value_invalid", "out of the list", do="new", kind="task", title="x", statement="y", topics="a, null")

    def test_only_the_current_task_hands_over(self):
        kb = self.filled()
        self.committed(kb, do="new", kind="task", title="Second", statement="Synthetic")
        for target in ("none", "TASK-0001"):
            self.refused(kb, "value_invalid", "Leave current_task out", do="update", id="TASK-0002", expect_revision=3,
                         status="completed", current_task=target)
        self.refused(kb, "value_invalid", "belongs to do=new", do="update", id="TASK-0001", expect_revision=3, current_task="new")
        for kind, target in (("task", "TASK-0001"), ("task", "none"), ("observed_fact", "new")):
            self.refused(kb, "value_invalid", "the word new", do="new", kind=kind, title="x", statement="y",
                         current_task=target, expect_revision=3)

    def test_what_replaces_needs_the_revision_that_was_read(self):
        kb = self.filled()
        for request in ({"do": "update", "id": "TASK-0001", "step": "x"},
                        {"do": "new", "kind": "task", "title": "x", "statement": "y", "current_task": "new"}):
            error = self.refused(kb, "revision_required", "Never simply take the newest", **request)
            self.assertNotIn("changes", error["hint"])
        for number in (99, 0, True, "2"):
            error = self.refused(kb, "request_invalid", "last read", do="update", id="TASK-0001", step="x", expect_revision=number)
            self.assertNotRegex(json.dumps(error), r"\b2 *(?:is the|\.)|to 2\b", "the newest revision is not given away")
        logged = self.committed(kb, do="log", id="TASK-0001", log="My own note")
        self.assertEqual(logged["previous_revisions"], {"TASK-0001": 2})
        own = self.committed(kb, do="update", id="TASK-0001", step="second", expect_revision=2)  # A log replaced nothing.
        self.committed(kb, do="update", id="TASK-0001", next="own answer", expect_revision=own["revision"], preview=False)
        error = self.refused(kb, "stale_target", "Read the record again", do="update", id="TASK-0001", step="third", expect_revision=2)
        self.assertEqual([entry["rev"] for entry in error["written_since"]], [4, 5])
        self.refused(kb, "stale_target", "Read again", do="new", kind="task", title="x", statement="y", current_task="new",
                     expect_revision=1)

    def test_a_supersession_counts_as_a_change_of_the_newer_record_even_with_a_log(self):
        kb = KB(self)
        for title in ("Old", "New"):
            self.committed(kb, do="new", kind="owner_decision", title=title, statement="Synthetic")
        self.committed(kb, by="B", expect_revision=3, changes=[
            {"status": {"id": "DEC-0001", "status": "superseded", "by": "DEC-0002"}},
            {"log": {"id": "DEC-0002", "text": "Replaces DEC-0001"}}])
        self.committed(kb, by="B", do="log", id="DEC-0002", log="Another note")
        error = self.refused(kb, "stale_target", "Read the record again", do="update", id="DEC-0002", status="historical", expect_revision=3)
        self.assertEqual([entry["rev"] for entry in error["written_since"]], [4])
        self.committed(kb, by="B", expect_revision=5, do="update", id="DEC-0001", status="historical")  # undoes the link
        self.refused(kb, "stale_target", "Read the record again", do="update", id="DEC-0002", status="historical", expect_revision=5)

    def test_a_resend_preview_and_changes_mean_the_same(self):
        kb = self.filled()
        request = {"do": "update", "id": "TASK-0001", "expect_revision": 2, "status": "completed", "current_task": "none",
                   "log": "Done", "request_id": "r-1"}
        preview = self.call(kb, **request, preview=True)
        self.assertEqual(preview["outcome"], "preview", preview)
        self.assertEqual(self.call(kb, confirm=preview["preview_id"])["outcome"], "committed")
        after = kb.state_bytes()
        again = self.call(kb, **request)
        self.assertEqual((again["repeated"], again["revision"]), (True, 3), "found before the task is seen to be no longer current")
        long = {"expect_revision": 2, "request_id": "r-1", "changes": [
            {"status": {"id": "TASK-0001", "status": "completed"}}, {"log": {"id": "TASK-0001", "text": "Done"}},
            {"core": {"current_task": None}}]}
        self.assertTrue(self.call(kb, **long)["repeated"], "both forms are one request")
        self.assertEqual(self.call(kb, **{**request, "log": "Other"})["error"]["code"], "request_id_conflict")
        self.assertEqual(kb.state_bytes(), after)


class RefusalHintTest(unittest.TestCase):
    """A refusal alone is enough for the next call to succeed, and never names what the schema does not have."""

    def refused(self, kb: KB, change: dict, code: str) -> str:
        before = kb.state_bytes()
        result = kb.write({"changes": [change]})
        self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", code), result)
        self.assertEqual(kb.state_bytes(), before)
        return result["error"].get("hint", "")

    def committed(self, kb: KB, change: dict) -> dict:
        result = kb.write({"changes": [change]})
        self.assertEqual(result["outcome"], "committed", result)
        return result

    def test_every_suggested_name_exists_in_the_schema(self):
        words = KB(self).engine_script(
            "import json\nfrom fist_kb._engine import kb_write as w\n"
            "print(json.dumps([w.LIKELY, w.KIND_MEANS, sorted(w.ORIGIN_KEYS)]))\n")
        table, means, origin_keys = words
        schema = json.loads((PACKAGE / "_engine" / "kb_schema.json").read_text(encoding="utf-8"))
        statuses = {status for spec in schema["kinds"].values() for status in spec["statuses"]}
        for name, allowed in (("kind", set(schema["kinds"])), ("status", statuses), ("origin", set(schema["origin_types"]))):
            self.assertEqual({target for targets in table[name].values() for target in targets} - allowed, set(), name)
        self.assertEqual(set(table), {"kind", "status", "origin"})
        self.assertEqual(set(means) - set(schema["kinds"]), set())
        self.assertEqual({kind for kinds in table["kind"].values() if len(kinds) > 1 for kind in kinds} - set(means), set())
        for spec in schema["kinds"].values():
            for word, targets in table["status"].items():
                self.assertLessEqual(len(set(targets) & set(spec["statuses"])), 2, word)
        self.assertEqual(origin_keys, ["at", "by", "channel", "reason", "type"])

    def test_null_removes_no_field_that_the_tool_sets(self):
        kb = KB(self)
        self.committed(kb, new("owner_decision", "Old", "a"))
        self.committed(kb, new("owner_decision", "New", "b"))
        self.committed(kb, {"status": {"id": "DEC-0001", "status": "superseded", "by": "DEC-0002"}})
        for field in json.loads((PACKAGE / "_engine" / "kb_schema.json").read_text(encoding="utf-8"))["automatic_fields"]:
            with self.subTest(field=field):
                self.refused(kb, {"set": {"id": "DEC-0001", "fields": {field: None}}}, "field_protected")
        self.refused(kb, {"new": {"kind": ["observed_fact"], "title": "A", "statement": "a"}}, "kind_invalid")

    def test_origin_in_any_wrong_form_is_answered_with_a_complete_example(self):
        kb = KB(self)
        for origin, likely in (("The owner, chat", None), ({"type": "user", "by": "Owner"}, "owner_message"),
                               ({"by": "Owner"}, None), ({"type": "source", "date": "2026-12-21"}, None)):
            with self.subTest(origin=origin):
                hint = self.refused(kb, new("observed_fact", "A", "a", origin=origin), "value_invalid")
                self.assertEqual(re.findall(r"Did you mean (\w+)", hint), [likely] if likely else [])
                example = json.loads(hint.split("Example: ")[1])
                stored = self.committed(kb, new("observed_fact", "A", "a", origin=example))["changes"][0]["stored"]
                self.assertEqual(stored["origin"], example)
        self.assertEqual(self.committed(kb, new("inference", "A", "a"))["changes"][0]["stored"]["origin"],
                         {"type": "inference"}, "a missing origin still gets the kind's usual type")

    def test_near_misses_name_the_word_place_or_form_that_works(self):
        kb = KB(self)
        kb.write({"changes": [new("task", "Task", "Synthetic"), new("inference", "Conclusion", "Synthetic")]})
        self.assertIn("Did you mean observed_fact? ", self.refused(kb, new("observation", "A", "a"), "kind_invalid"))
        both = self.refused(kb, new("finding", "A", "a"), "kind_invalid")
        self.assertRegex(both, r"observed_fact \(.+\) or inference \(.+\)\? Kinds: ")
        self.assertRegex(self.refused(kb, new("banana", "A", "a"), "kind_invalid"), "^Kinds: ")
        self.assertRegex(self.refused(kb, {"status": {"id": "TASK-0001", "status": "done"}}, "status_not_allowed"),
                         "^Did you mean completed\\? Use one of active, ")
        self.assertRegex(self.refused(kb, {"status": {"id": "INF-0001", "status": "verified"}}, "status_not_allowed"),
                         "^Use one of provisional, ")
        listed = self.refused(kb, {"set": {"id": "INF-0001", "fields": {"basis": "TASK-0001"}}}, "value_invalid")
        self.committed(kb, {"set": {"id": "INF-0001", "fields": json.loads("{" + listed.split(": ", 1)[1] + "}")}})
        for tried in ({"fields": {"status": "completed"}}, {"fields": {"status": "done"}}, {"status": "finished"}):
            code = "field_protected" if "fields" in tried else "operation_invalid"
            hint = self.refused(kb, {"set": {"id": "TASK-0001", **tried}}, code)
            shown = json.loads(re.search(r"\{.*\}", hint).group())
            self.assertEqual(shown, {"status": {"id": "TASK-0001", "status": "completed"}})
        self.committed(kb, shown)

    def test_a_malformed_hash_or_size_of_a_url_source_is_a_request_error(self):
        kb = KB(self)
        locator = {"type": "url", "url": "https://example.com/data"}
        for field, values in (("sha256", ("abc", "", "sha256:" + "a" * 64, 5, ["a" * 64])),
                              ("size_bytes", (-1, True, 1.5, "12", {"any": "object"}))):
            for number, value in enumerate(values):
                with self.subTest(field=field, value=value):
                    before = kb.state_bytes()
                    given = {"locator": {"type": "url", "url": f"https://example.com/{field}/{number}"}, field: value}
                    result = kb.write({"changes": [new("observed_fact", "A", "a"), {"source": given}]})
                    self.assertEqual(result["outcome"], "not_written", result)
                    self.assertEqual((result["error"]["code"], result["error"]["change"]), ("value_invalid", 1))
                    self.assertIn(field, result["error"]["message"])
                    self.assertIn(f"or leave {field} out", result["error"]["hint"])
                    self.assertEqual(kb.state_bytes(), before)
        stored = self.committed(kb, {"source": {"locator": locator, "sha256": "ab" * 32, "size_bytes": 0}})
        stored = stored["changes"][0]
        self.assertEqual((stored["sha256"], stored["size_bytes"]), ("AB" * 32, 0))
        # A KB in which an earlier version stored such a size stays valid and writable.
        sources = json.loads(kb.state_bytes()["sources.json"])
        sources["sources"][0]["size_bytes"] = {"any": "object"}
        kb.import_state("sources.json", json.dumps(sources).encode())
        self.assertTrue(kb.cli("admin", "validate")["ok"])
        self.committed(kb, new("observed_fact", "A", "a", sources=["SRC-0001"]))
        self.assertEqual(kb.read({"ids": ["SRC-0001"]})["results"][0]["source"]["size_bytes"], {"any": "object"})

    def test_a_list_is_suggested_only_when_every_item_fits(self):
        kb = KB(self)
        kb.write({"changes": [new("open_question", "Question", "Synthetic")]})
        for field, value, suggested in (
                ("topics", "release, ci", ["release", "ci"]), ("topics", "Release Plan", None), ("topics", "t" * 41, None),
                ("related", "DEC-0001; $new", ["DEC-0001", "$new"]), ("related", "see DEC-0001 for this", None),
                ("sources", "SRC-0001", ["SRC-0001"]), ("sources", "https://example.org/a,b", None), ("related", 5, None),
                ("options", "Keep it, or [drop] it", ["Keep it, or [drop] it"])):
            for change, name in (({"set": {"id": "Q-0001", "fields": {field: value}}}, field),
                                 ({"add": {"id": "Q-0001", "field": field, "items": value}}, "items")):
                with self.subTest(field=field, value=value, name=name):
                    hint = self.refused(kb, change, "value_invalid" if name == field else "operation_invalid")
                    if suggested:
                        self.assertEqual(json.loads("{" + hint.split(": ", 1)[1] + "}"), {name: suggested})
                    else:
                        self.assertRegex(hint, f"^{name} takes a list of ")
                    self.assertEqual('{"source": {' in hint, field == "sources" and not suggested)

    def test_the_status_hint_fits_the_kind_and_loses_nothing(self):
        kb = KB(self)
        kb.write({"changes": [*[new("task", f"Task {n}", "Synthetic") for n in (1, 2)],
                              *[new("owner_decision", f"Decision {n}", "Synthetic") for n in (1, 2)]]})
        first = lambda text, start: json.JSONDecoder().raw_decode(text[text.index(start):])[0]
        hint = self.refused(kb, {"set": {"id": "TASK-0001", "expect_revision": 2, "status": "done",
                                         "fields": {"title": "New", "next": "x"}}}, "operation_invalid")
        self.assertIn("expect_revision belongs beside changes", hint)
        self.assertEqual(hint, self.refused(kb, {"set": {"id": "TASK-0001", "fields": {
            "title": "New", "next": "x", "status": "done", "expect_revision": 2}}}, "field_protected"))
        self.assertIn("title, next stay in set, under fields, as a change of its own.", hint)
        self.committed(kb, first(hint, '{"status"'))
        # Both sides of a replacement lead to the same operation; a kind without that status gets a link instead.
        for rid, field, value in (("DEC-0001", "superseded_by", "DEC-0002"), ("DEC-0002", "supersedes", ["DEC-0001"])):
            shown = first(self.refused(kb, {"set": {"id": rid, "fields": {field: value}}}, "field_protected"), "{")
            self.assertEqual(shown, {"status": {"id": "DEC-0001", "status": "superseded", "by": "DEC-0002"}})
        for field, value in (("superseded_by", "TASK-0002"), ("supersedes", ["TASK-0002"])):
            hint = self.refused(kb, {"set": {"id": "TASK-0001", "fields": {field: value}}}, "field_protected")
            self.assertRegex(hint, "^task has no status superseded.*Statuses of task: active, ")
            self.assertEqual(first(hint, "{"), {"add": {"id": "TASK-0001", "field": "related", "items": ["TASK-0002"]}})
        for change in (shown, first(hint, "{")):
            self.committed(kb, change)

    def test_a_value_of_an_odd_type_is_a_refusal_not_a_failure(self):
        kb = KB(self)
        (kb.root / "a.txt").write_text("a", encoding="utf-8")
        kb.write({"changes": [new("task", "Task", "Synthetic"),
                              {"source": {"locator": {"type": "file", "path": str(kb.root / "a.txt")}}}]})
        revise = {"revises": "SRC-0001", "reason": "r", "record_ids": ["TASK-0001"], "history_unavailable_reason": "x"}
        for change in ({"core": {"remove_route": ["x"]}}, {"add": {"id": "TASK-0001", "field": "topics", "items": [["x"]]}},
                       {"set": {"id": "TASK-0001", "fields": {"resolution": {"note": "n", "ids": [{"a": 1}]}}}},
                       {"source": {**revise, "revises": ["x"]}}, {"source": {**revise, "record_ids": [["x"]]}}):
            with self.subTest(change=change):
                self.refused(kb, change, "value_invalid")
        for request in ({"changes_since": None}, {"query": "task", "scope": []}):
            self.assertEqual(kb.read(request)["error"]["code"], "request_invalid")

    def test_a_missing_revision_is_explained_without_naming_the_current_one(self):
        kb = KB(self)
        kb.write({"changes": [new("task", "Task", "Synthetic")]})
        error = kb.write({"changes": [{"core": {"current_task": "TASK-0001"}}]}, host=False)["error"]
        self.assertEqual(error["code"], "revision_required")
        self.assertIn('beside changes, not inside a change: {"changes": [...], "expect_revision": N}', error["hint"])
        self.assertIn("read it first", error["hint"])
        self.assertNotRegex(json.dumps(error), r"\d")

    def test_refusals_never_repeat_a_large_value(self):
        kb = KB(self)
        kb.write({"changes": [new("task", "Task", "Synthetic")]})
        large = "PRIVATE" * 2000
        in_set = lambda **fields: {"set": {"id": "TASK-0001", "fields": fields}}
        for change, code in ((new(large, "A", "a"), "kind_invalid"),
                             (new("observed_fact", "A", "a", origin=large), "value_invalid"),
                             (new("observed_fact", "A", "a", origin={"type": large}), "value_invalid"),
                             (new("observed_fact", "A", "a", origin={"type": "source", large: "x"}), "value_invalid"),
                             (new("observed_fact", "A", "a", related=large), "value_invalid"),
                             ({"set": {"id": "TASK-0001", "fields": {"status": large}}}, "field_protected"),
                             ({"set": {"id": large, "status": "completed"}}, "operation_invalid"),
                             ({"status": {"id": "TASK-0001", "status": large}}, "status_not_allowed"),
                             ({"log": {}, large: "x"}, "operation_invalid"),
                             (in_set(related=[large]), "value_invalid"), (in_set(topics=[large]), "value_invalid"),
                             (in_set(resolution={"note": "n", "ids": [large]}), "value_invalid"),
                             (in_set(**{large: "x"}), "field_not_allowed"),
                             ({"log": {"id": large, "text": "x"}}, "unknown_id"),
                             ({"log": {"id": "$" + large, "text": "x"}}, "unknown_ref"),
                             ({"log": {"id": "TASK-0001", "text": "x", large: "x"}}, "operation_invalid"),
                             ({"add": {"id": "TASK-0001", "field": large, "items": ["x"]}}, "field_not_allowed"),
                             ({"remove": {"id": "TASK-0001", "field": "topics", "items": [large]}}, "no_change"),
                             ({"restore": {"id": "TASK-0001", "history": large}}, "history_unknown"),
                             ({"core": {"remove_route": large}}, "value_invalid"),
                             ({"core": {"current_task": large}}, "unknown_id"),
                             ({"source": {"revises": large, "reason": "r", "record_ids": ["TASK-0001"]}}, "unknown_id"),
                             ({"source": {"locator": {"type": "file", "path": str(kb.root / large)}}}, "value_invalid"),
                             ({"log": {"id": "TASK-0001", "text": large}}, "field_too_large")):
            with self.subTest(code=code):
                result = kb.write({"changes": [change]})
                self.assertEqual((result["outcome"], result["error"]["code"]), ("not_written", code), result)
                self.assertNotIn("PRIVATE", result["error"].get("hint", ""))
                self.assertLess(len(json.dumps(result).encode()), 1024)
        for result in (kb.write({"changes": [{"log": {"id": "TASK-0001", "text": "x"}}], large: "x"}),
                       kb.write({"confirm": "P1", large: "x"}), kb.read({large: "x"}), kb.read({"kinds": [large]})):
            self.assertEqual(result["error"]["code"], "request_invalid")
            self.assertLess(len(json.dumps(result).encode()), 1024)


class ContractTest(unittest.TestCase):
    """docs/USAGE.md must match the schema file and name every error code the package can return."""

    def test_usage_matches_schema_and_codes(self):
        text = (ROOT / "docs" / "USAGE.md").read_text(encoding="utf-8")
        schema = json.loads((PACKAGE / "_engine" / "kb_schema.json").read_text(encoding="utf-8"))
        rows = {match.group(1): [cell.strip() for cell in match.group(2).split("|")]
                for match in re.finditer(r"^\| `(\w+)` \| (.+) \|$", text, re.M)}
        for kind, spec in schema["kinds"].items():
            with self.subTest(kind=kind):
                self.assertIn(kind, rows)
                prefix, statuses, fields = rows[kind][:3]
                self.assertEqual(prefix, spec["prefix"])
                self.assertEqual([item.strip() for item in statuses.split(",")], spec["statuses"])
                self.assertEqual([item.strip() for item in fields.split(",")], spec["fields"])
        codes = set()
        for path in [*PACKAGE.glob("*.py"), *(PACKAGE / "_engine").glob("*.py")]:
            source = path.read_text(encoding="utf-8")
            codes.update(re.findall(r'KBError\(\s*"(\w+)"', source))
            codes.update(re.findall(r'failure\(operation, "(\w+)"', source))
            codes.update(re.findall(r'"code": "(\w+)"', source))
            codes.update(re.findall(r'^\s+code = "(\w+)"', source, re.M))
        undocumented = sorted(code for code in codes if f"`{code}`" not in text)
        self.assertEqual(undocumented, [])
        self.assertIn(f"at most {schema['limits']['statement']:,} B", text)
        self.assertIn(f"at most {schema['limits']['log_text']:,} B", text)

    def test_every_place_names_the_same_version(self):
        def load(name: str) -> dict:
            text = (ROOT / name).read_text(encoding="utf-8")
            return json.loads(text) if name.endswith(".json") else tomllib.loads(text)

        project = load("pyproject.toml")["project"]
        versions = {name: load(name)["version"] for name in (
            "plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "src/fist_kb/_manifest.json")}
        versions["uv.lock"] = next(row["version"] for row in load("uv.lock")["package"] if row["name"] == project["name"])
        versions["PROVENANCE.json"] = load("PROVENANCE.json")["patch_releases"][-1]["version"]
        versions["__init__.py"] = re.search(r'^__version__ = "(.+)"$', (PACKAGE / "__init__.py").read_text("utf-8"), re.M)[1]
        versions["CHANGELOG.md"] = re.search(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text("utf-8"), re.M)[1]
        versions[".claude-plugin/marketplace.json"] = load(".claude-plugin/marketplace.json")["plugins"][0]["version"]
        # The Codex marketplace names no version today; if it gets one, it must agree too.
        versions[".agents/plugins/marketplace.json"] = load(".agents/plugins/marketplace.json")["plugins"][0].get(
            "version", project["version"])
        self.assertEqual(versions, dict.fromkeys(versions, project["version"]))

    def test_the_source_distribution_carries_what_the_readme_links_to(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        included = [name.strip("/") for name in project["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]]
        links = re.findall(r"\]\((?!\w+:|#)([^)#\s]+)", (ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertIn("VALIDATION.md", links)
        self.assertEqual([link for link in links if link not in included and link.split("/")[0] not in included], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
