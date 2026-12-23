"""Fist KB storage (Seed KB v08 engine): schema, state files, validation, tool identity and the commit protocol.

State is four files in the KnowledgeBase folder. records.jsonl holds current records only (closed schema,
small by construction); journal.jsonl holds log entries, archived values and one entry per committed write;
sources.json is the source catalog; core.json is orientation plus the hashes of the other three. core.json is
written last and is the commit marker. One write runs at a time (writing()); a read takes no lock and waits out a
commit in progress. A commit that cannot finish puts the replaced files back; one that was killed halfway leaves
the state for the owner's explicit recovery (recover()). Nothing here repeats a write request by itself.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import errno
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

from . import source_versions
from ..runtime import PackageIntegrityError, configured_root, verify_package

TOOLS_DIR = Path(__file__).resolve().parent
KB_ROOT = configured_root()
BINDING_ROOT = KB_ROOT.parent.resolve()
CORE_PATH = KB_ROOT / "core.json"
RECORDS_PATH = KB_ROOT / "records.jsonl"
JOURNAL_PATH = KB_ROOT / "journal.jsonl"
SOURCES_PATH = KB_ROOT / "sources.json"
PENDING_DIR = KB_ROOT / ".pending"
LOCK_PATH = KB_ROOT / ".commit.lock"
PREPARED_RE = re.compile(r"^(SRC-\d+)(?:\.v\d+)?\.jsonl$")
# Files that stage_file() leaves when a write is killed; other programs use names like these too.
STAGING_RE = re.compile(r"^\.((?:core|sources)\.json|(?:records|journal|SRC-\d+(?:\.v\d+)?)\.jsonl)\.[a-z0-9_]{8}\.tmp$")
# Seconds: how long a write waits for another write, a commit for programs that hold a KB file open (Windows does not
# replace such a file; antivirus, indexing and sync tools open files for moments), and a read for files that do not
# belong together when no write holds the lock.
WRITE_WAIT, FILE_WAIT, READ_WAIT = 10.0, 5.0, 1.0
SCHEMA_PATH = TOOLS_DIR / "kb_schema.json"
STATE_FILES = {"records": RECORDS_PATH, "journal": JOURNAL_PATH, "sources": SOURCES_PATH}
CORE_SCHEMA = "seed-kb-8"
CORE_KEYS = {"schema", "revision", "binding", "purpose", "owner", "current_task", "pinned", "routes",
             "state_files", "last_write", "guest_reads"}
TOPIC_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
SOURCE_ID_RE = re.compile(r"^SRC-\d{4,}$")
SHA_RE = re.compile(r"^[0-9A-F]{64}$")
# Raised when prepare.py extracts or redacts differently, so that evidence prepared before is reported as older.
PREPARER_VERSION = 4


class KBError(RuntimeError):
    """A refusal or failure with a stable code, a one-line hint and structured details for the caller."""

    def __init__(self, code: str, message: str, hint: str = "", **details: Any):
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.details = details

    def payload(self) -> dict[str, Any]:
        result = {"code": self.code, "message": str(self)}
        if self.hint:
            result["hint"] = self.hint
        result.update(self.details)
        return result


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def clip_utf8(text: str, limit: int) -> str:
    """The longest start of the text that fits the byte limit without cutting a character."""
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def shown(value: Any) -> str:
    """A caller's value for a message: whole when short, never a large or private payload."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return repr(text[:80]) + " (truncated)" if len(text) > 80 else repr(value)


def shown_names(values: Iterable[Any]) -> str:
    """The same for names in a row, without quotes when they are short."""
    values = list(values)
    return ", ".join(item if isinstance(item, str) and len(item) <= 80 else shown(item) for item in values[:5]) + \
        (f" and {len(values) - 5} more" if len(values) > 5 else "")


def estimate_tokens(value: Any) -> int:
    # The v07 estimate: compact UTF-8 JSON bytes / 3, rounded up; not a model tokenizer.
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return max(1, (len(payload) + 2) // 3)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def _reject_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise KBError("invalid_json", f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise KBError("invalid_json", f"non-finite JSON number is not allowed: {value}")


def strict_loads(text: str, label: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_reject_pairs, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise KBError("invalid_json", f"invalid JSON in {label}: {exc}",
                      "Send one JSON object; check quoting and trailing commas.") from exc


def json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def jsonl_bytes(rows: Iterable[dict[str, Any]]) -> bytes:
    """One JSON object per line. JSON leaves three other line separators as they are; versions before 0.4.5 (Seed v09)
    split lines at them too and then could not read the file, so they are written escaped."""
    text = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n" for row in rows)
    for separator in ("\u0085", "\u2028", "\u2029"):
        text = text.replace(separator, f"\\u{ord(separator):04x}")
    return text.encode("utf-8")


def read_json_file(path: Path) -> Any:
    try:
        return strict_loads(path.read_bytes().decode("utf-8"), path.name)
    except FileNotFoundError as exc:
        raise KBError("missing_state", f"required file is missing: {path.name}",
                      "Initialize the KB with 'fist-kb init' or check the KB folder.") from exc
    except UnicodeDecodeError as exc:
        raise KBError("invalid_encoding", f"{path.name} is not UTF-8") from exc


def parse_jsonl(data: bytes, label: str) -> list[dict[str, Any]]:
    rows = []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KBError("invalid_encoding", f"{label} is not UTF-8") from exc
    for number, line in enumerate(text.split("\n"), 1):  # splitlines() would also cut inside a text
        if not line.strip():
            continue
        row = strict_loads(line, f"{label} line {number}")
        if not isinstance(row, dict):
            raise KBError("invalid_state", f"{label} line {number} is not an object")
        rows.append(row)
    return rows


def load_schema() -> dict[str, Any]:
    schema = read_json_file(SCHEMA_PATH)
    if not isinstance(schema, dict) or schema.get("format") != "seed-kb-8-schema":
        raise KBError("invalid_schema", "kb_schema.json is not a seed-kb-8 schema")
    return schema


SCHEMA = load_schema()
LIMITS = SCHEMA["limits"]
CORE_LIMITS = SCHEMA["core_limits"]
KINDS = SCHEMA["kinds"]
FIELD_TYPES = SCHEMA["field_types"]
AUTOMATIC_FIELDS = set(SCHEMA["automatic_fields"])
PREFIX_KIND = {spec["prefix"]: kind for kind, spec in KINDS.items()}
RECORD_ID_RE = re.compile(r"^(" + "|".join(sorted(PREFIX_KIND)) + r")-(\d{4,})$")


def kind_fields(kind: str) -> list[str]:
    return [*SCHEMA["common_fields"], *KINDS[kind]["fields"]]


def is_record_id(value: Any) -> bool:
    return isinstance(value, str) and bool(RECORD_ID_RE.fullmatch(value))


# ---------------------------------------------------------------------------------------------- state


@dataclasses.dataclass
class State:
    """One loaded, hash-checked revision. Derived indexes are built here, never stored."""

    core: dict[str, Any]
    records: list[dict[str, Any]]
    journal: list[dict[str, Any]]
    sources: dict[str, Any]
    file_hashes: dict[str, str]

    def __post_init__(self) -> None:
        self.by_id = {row["id"]: row for row in self.records if isinstance(row.get("id"), str)}
        self.source_ids = {row.get("source_id") for row in self.sources.get("sources", []) if isinstance(row, dict)}
        self.logs: dict[str, list[dict[str, Any]]] = {}
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.writes: list[dict[str, Any]] = []
        for entry in self.journal:
            kind = entry.get("type")
            if kind == "log":
                self.logs.setdefault(entry.get("id"), []).append(entry)
            elif kind == "history":
                self.history.setdefault(entry.get("id"), []).append(entry)
            elif kind == "write":
                self.writes.append(entry)
        self.requests = {entry["request_id"]: entry for entry in self.writes if entry.get("request_id")}

    @property
    def revision(self) -> int:
        return self.core["revision"]

    def members(self, topic: str) -> list[str]:
        """Route membership: the lead order first, then records carrying the topic by kind priority and recency."""
        route = self.core.get("routes", {}).get(topic, {})
        lead = [rid for rid in route.get("lead", []) if rid in self.by_id]
        priority = {kind: index for index, kind in enumerate(SCHEMA["kind_priority"])}
        tagged = [row for row in self.records if topic in row.get("topics", []) and row["id"] not in lead]
        tagged.sort(key=lambda row: (priority.get(row["kind"], 99), -row.get("updated_rev", 0), row["id"]))
        return [*lead, *(row["id"] for row in tagged)]

    def topics(self) -> dict[str, int]:
        names = set(self.core.get("routes", {}))
        for row in self.records:
            names.update(row.get("topics", []))
        return {name: len(self.members(name)) for name in sorted(names)}


def require_v08(core: dict[str, Any]) -> None:
    """Name the Fist KB 0.3.x (v07) layout: its other files differ, so loading it would look like damage.
    The same test as kb_format in fist_kb/api.py, which cannot import this module without a selected KB."""
    if core.get("schema") != CORE_SCHEMA and "kb_revision" in core and "schema_version" in core:
        raise KBError("v07_kb_requires_migration", "this KB uses the Fist KB 0.3.x (v07) layout, which this version "
                      "reads only through a one-time migration",
                      "An older layout, not damage. With the owner's consent, migrate it into a new, empty folder beside it "
                      f"({KB_ROOT.name}.v08): 'fist-kb --kb NEW_FOLDER admin migrate-v07 --from THIS_FOLDER --by NAME', "
                      "or setup mode 'migrate'. The old KB is only read.")


def load_state(*, check_hashes: bool = True) -> State:
    """The committed state. A commit replaces the files one after another and core.json last, so files that do not
    belong together, or cannot be opened, may only mean that one is under way: look again before calling it damage."""
    started = time.monotonic()
    while True:
        waited = time.monotonic() - started
        last = waited >= WRITE_WAIT + FILE_WAIT or (waited >= READ_WAIT and not write_under_way())
        try:
            return read_state(check_hashes)
        except KBError as exc:
            if last or exc.code != "recovery_required":
                raise
        except PermissionError as exc:
            if waited >= FILE_WAIT:
                raise in_use(exc) from exc
        time.sleep(0.05)


def read_state(check_hashes: bool) -> State:
    try:
        core_bytes = CORE_PATH.read_bytes()
    except FileNotFoundError as exc:
        raise KBError("missing_state", "required file is missing: core.json",
                      "Initialize the KB with 'fist-kb init' or check the KB folder.") from exc
    try:
        core = strict_loads(core_bytes.decode("utf-8"), "core.json")
    except UnicodeDecodeError as exc:
        raise KBError("invalid_encoding", "core.json is not UTF-8") from exc
    if not isinstance(core, dict):
        raise KBError("invalid_state", "core.json must be an object")
    require_v08(core)
    raw = {}
    for name, path in STATE_FILES.items():
        try:
            raw[name] = path.read_bytes()
        except FileNotFoundError as exc:
            raise KBError("missing_state", f"required file is missing: {path.name}") from exc
    hashes = {name: sha256_bytes(data) for name, data in raw.items()}
    expected = core.get("state_files") if isinstance(core.get("state_files"), dict) else {}
    if check_hashes:
        for name, digest in hashes.items():
            if expected.get(name) != digest:
                raise KBError("recovery_required", f"RECOVERY_REQUIRED: {STATE_FILES[name].name} does not match "
                              "the state committed by core.json",
                              "Do not write. Inspect with 'fist-kb admin recover' and report to the owner: it says "
                              "whether an interrupted write can be finished or undone.", file=name)
    sources = strict_loads(raw["sources"].decode("utf-8"), "sources.json") if raw["sources"].strip() else {}
    if not isinstance(sources, dict):
        raise KBError("invalid_state", "sources.json must be an object")
    hashes["core"] = sha256_bytes(core_bytes)
    return State(core, parse_jsonl(raw["records"], "records.jsonl"), parse_jsonl(raw["journal"], "journal.jsonl"),
                 sources, hashes)


# ----------------------------------------------------------------------------------------- validation


def field_problems(field: str, value: Any, state: State, *, kind: str) -> tuple[list[str], list[str]]:
    """Check one field value. Returns (errors, over_limit); size limits are reported separately so imported
    records may hold over-limit text while new writes may not."""
    ftype = FIELD_TYPES.get(field)
    errors: list[str] = []
    over: list[str] = []

    def size(text: str, limit_name: str) -> None:
        limit = LIMITS[limit_name]
        if utf8_len(text) > limit:
            over.append(f"{field} is {utf8_len(text):,} B; the limit is {limit:,}")

    if ftype in {"title", "statement", "text", "quote"}:
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{field} must be a nonempty string")
        else:
            size(value, ftype if ftype != "text" else "text")
    elif ftype == "topics":
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            errors.append("topics must be a list of strings")
        else:
            for item in value:
                if not TOPIC_RE.fullmatch(item) or len(item) > LIMITS["topic_name"]:
                    errors.append(f"topic {shown(item)} must be lowercase letters, digits, _ . - (at most "
                                  f"{LIMITS['topic_name']} characters)")
            if len(set(value)) != len(value):
                errors.append("topics contains duplicates")
            if len(value) > LIMITS["topics"]:
                over.append(f"topics has {len(value)} items; the limit is {LIMITS['topics']}")
    elif ftype in {"ids", "source_ids"}:
        known = state.source_ids if ftype == "source_ids" else state.by_id
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            errors.append(f"{field} must be a list of IDs")
        else:
            missing = [item for item in value if item not in known]
            if missing:
                errors.append(f"{field} names unknown IDs: {shown_names(missing)}")
            if len(set(value)) != len(value):
                errors.append(f"{field} contains duplicates")
            limit = LIMITS["rules" if field == "rules" else "ids"]
            if len(value) > limit:
                over.append(f"{field} has {len(value)} items; the limit is {limit}")
    elif ftype == "text_list":
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            errors.append(f"{field} must be a list of nonempty strings")
        else:
            if len(value) > LIMITS["options"]:
                over.append(f"{field} has {len(value)} items; the limit is {LIMITS['options']}")
            if any(utf8_len(item) > LIMITS["option"] for item in value):
                over.append(f"an item of {field} exceeds {LIMITS['option']} B")
    elif ftype == "origin":
        allowed = {"type", "by", "at", "channel", "reason"}
        if not isinstance(value, dict) or set(value) - allowed:
            errors.append("origin is an object with type, by, at and optional channel and reason")
        elif value.get("type") not in SCHEMA["origin_types"]:
            errors.append(f"origin.type must be one of {', '.join(SCHEMA['origin_types'])}")
        else:
            for key, item in value.items():
                if not isinstance(item, str) or not item.strip():
                    errors.append(f"origin.{key} must be a nonempty string")
                elif utf8_len(item) > LIMITS["text" if key == "reason" else "origin_value"]:
                    over.append(f"origin.{key} is too long")
    elif ftype == "resolution":
        if not isinstance(value, dict) or set(value) - {"note", "ids"} or not isinstance(value.get("note"), str) \
                or not value["note"].strip():
            errors.append("resolution is {\"note\": text, \"ids\": [record IDs]}")
        else:
            if utf8_len(value["note"]) > LIMITS["resolution_note"]:
                over.append(f"resolution.note is {utf8_len(value['note']):,} B; the limit is "
                            f"{LIMITS['resolution_note']:,}")
            ids = value.get("ids", [])
            if not isinstance(ids, list) or any(not isinstance(item, str) or item not in state.by_id for item in ids):
                errors.append("resolution.ids must list existing record IDs")
    else:
        errors.append(f"{field} is not a field of {kind}")
    return errors, over


def validate_record(row: dict[str, Any], state: State) -> tuple[list[str], list[str]]:
    rid = row.get("id")
    label = str(rid)
    match = RECORD_ID_RE.fullmatch(rid) if isinstance(rid, str) else None
    errors: list[str] = []
    warnings: list[str] = []
    kind = row.get("kind")
    if kind not in KINDS:
        return [f"{label}: unknown kind {kind!r}"], []
    if not match or PREFIX_KIND[match.group(1)] != kind:
        errors.append(f"{label}: ID does not match kind {kind}")
    if row.get("status") not in KINDS[kind]["statuses"]:
        errors.append(f"{label}: status {row.get('status')!r} is not a status of {kind}")
    allowed = set(kind_fields(kind)) | AUTOMATIC_FIELDS
    for field in sorted(set(row) - allowed):
        errors.append(f"{label}: {field} is not a field of {kind}")
    for field in SCHEMA["required_fields"]:
        if field not in row:
            errors.append(f"{label}: {field} is required")
    for field, value in row.items():
        if field in AUTOMATIC_FIELDS or field not in allowed:
            continue
        problems, over = field_problems(field, value, state, kind=kind)
        errors.extend(f"{label}: {item}" for item in problems)
        warnings.extend(f"{label}: over limit: {item}" for item in over)
    for field in ("created_rev", "updated_rev"):
        if not isinstance(row.get(field), int):
            errors.append(f"{label}: {field} must be an integer")
    if "created_by" in row and (not isinstance(row["created_by"], str) or not row["created_by"].strip()):
        errors.append(f"{label}: created_by must be nonempty text")
    if "superseded_by" in row and row["superseded_by"] not in state.by_id:
        errors.append(f"{label}: superseded_by names an unknown record")
    if any(item not in state.by_id for item in row.get("supersedes", [])):
        errors.append(f"{label}: supersedes names an unknown record")
    return errors, warnings


def validate_core(state: State) -> tuple[list[str], list[str]]:
    core = state.core
    errors: list[str] = []
    for key in sorted(set(core) - CORE_KEYS):
        errors.append(f"core: unknown key {key}")
    if core.get("schema") != CORE_SCHEMA:
        errors.append(f"core: schema must be {CORE_SCHEMA}")
    if not isinstance(core.get("revision"), int) or core["revision"] < 1:
        errors.append("core: revision must be a positive integer")
    binding = core.get("binding")
    if not isinstance(binding, dict) or binding.get("root") != str(BINDING_ROOT):
        errors.append("core: binding.root does not match this KB's exact parent folder; rebinding needs an assignment")
    for key in ("purpose", "owner"):
        value = core.get(key, "")
        if not isinstance(value, str) or utf8_len(value) > CORE_LIMITS[key]:
            errors.append(f"core: {key} must be text of at most {CORE_LIMITS[key]} B")
    if "guest_reads" in core and not isinstance(core["guest_reads"], bool):
        errors.append("core: guest_reads must be true or false")
    task = core.get("current_task")
    if task is not None and (task not in state.by_id or state.by_id[task]["kind"] != "task"):
        errors.append("core: current_task must name an existing task record or be null")
    pinned = core.get("pinned", [])
    if not isinstance(pinned, list) or any(item not in state.by_id for item in pinned) \
            or len(pinned) > CORE_LIMITS["pinned"] or len(set(pinned)) != len(pinned):
        errors.append(f"core: pinned must list at most {CORE_LIMITS['pinned']} distinct existing record IDs")
    routes = core.get("routes", {})
    if not isinstance(routes, dict) or len(routes) > CORE_LIMITS["routes"]:
        errors.append(f"core: routes must be an object of at most {CORE_LIMITS['routes']} topics")
    else:
        for topic, route in routes.items():
            if not TOPIC_RE.fullmatch(topic) or not isinstance(route, dict) or set(route) - {"about", "lead"}:
                errors.append(f"core: route {topic!r} must be a topic name with optional about and lead")
                continue
            about = route.get("about", "")
            if not isinstance(about, str) or utf8_len(about) > CORE_LIMITS["about"]:
                errors.append(f"core: route {topic} about must be text of at most {CORE_LIMITS['about']} B")
            lead = route.get("lead", [])
            if not isinstance(lead, list) or any(item not in state.by_id for item in lead) \
                    or len(lead) > CORE_LIMITS["lead"] or len(set(lead)) != len(lead):
                errors.append(f"core: route {topic} lead must list at most {CORE_LIMITS['lead']} existing IDs")
    files = core.get("state_files")
    if not isinstance(files, dict) or set(files) != set(STATE_FILES) \
            or any(not isinstance(value, str) or not SHA_RE.fullmatch(value) for value in files.values()):
        errors.append("core: state_files must hold SHA-256 values for records, journal and sources")
    return errors, []


def validate_journal(state: State) -> list[str]:
    errors: list[str] = []
    counters: dict[tuple[str, str], int] = {}
    revisions = [entry.get("rev") for entry in state.writes]
    if revisions != sorted(revisions) or len(set(revisions)) != len(revisions):
        errors.append("journal: write entries must have increasing, distinct revisions")
    for number, entry in enumerate(state.journal, 1):
        kind = entry.get("type")
        if kind not in {"write", "log", "history"}:
            errors.append(f"journal line {number}: unknown type {kind!r}")
            continue
        if not isinstance(entry.get("rev"), int) or entry["rev"] > state.revision:
            errors.append(f"journal line {number}: rev must be an integer not above the KB revision")
        if kind == "write":
            continue
        rid = entry.get("id")
        if rid != "core" and rid not in state.by_id:
            errors.append(f"journal line {number}: {kind} entry for unknown record {rid!r}")
        key = (kind, rid)
        counters[key] = counters.get(key, 0) + 1
        if entry.get("n") != counters[key]:
            errors.append(f"journal line {number}: {kind} entries of {rid} must be numbered 1, 2, 3, ...")
        if kind == "log" and (not isinstance(entry.get("text"), str) or not entry["text"].strip()):
            errors.append(f"journal line {number}: log text must be nonempty")
        if kind == "log" and "origin" in entry:
            problems, _ = field_problems("origin", entry["origin"], state, kind="log")
            errors.extend(f"journal line {number}: {item}" for item in problems)
        if kind == "history" and "field" not in entry:
            errors.append(f"journal line {number}: history entry needs field")
    return errors


def validate_sources(state: State) -> list[str]:
    errors: list[str] = []
    rows = state.sources.get("sources")
    if set(state.sources) - {"sources"} or not isinstance(rows, list):
        errors.append("sources.json must be {\"sources\": [...]}")
        return errors
    seen = set()
    for row in rows:
        sid = row.get("source_id") if isinstance(row, dict) else None
        if not isinstance(sid, str) or not SOURCE_ID_RE.fullmatch(sid) or sid in seen:
            errors.append(f"source {sid!r}: invalid or duplicate source_id")
            continue
        seen.add(sid)
        locator = row.get("locator")
        if not isinstance(locator, dict) or locator.get("type") not in {"file", "url"}:
            errors.append(f"{sid}: locator must be a file or url locator")
        if "sha256" in row and not (isinstance(row["sha256"], str) and SHA_RE.fullmatch(row["sha256"])):
            errors.append(f"{sid}: sha256 must be an uppercase SHA-256")
    lookup = {row["source_id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("source_id"), str)}
    errors.extend(source_versions.validate_lineage(lookup, set(state.by_id), BINDING_ROOT))
    return errors


def validate_state(state: State) -> dict[str, Any]:
    errors, warnings = validate_core(state)
    ids = [row.get("id") for row in state.records]
    for duplicate in sorted({rid for rid in ids if ids.count(rid) > 1}, key=str):
        errors.append(f"duplicate record id {duplicate}")
    for row in state.records:
        problems, over = validate_record(row, state)
        errors.extend(problems)
        warnings.extend(over)
    errors.extend(validate_journal(state))
    errors.extend(validate_sources(state))
    return {"ok": not errors, "errors": errors, "warnings": warnings}


def prepared_path(source: dict[str, Any]) -> Path | None:
    prep = source.get("preparation")
    value = prep.get("path") if isinstance(prep, dict) else None
    if not isinstance(value, str) or not value:
        return None
    candidate = (KB_ROOT / value).resolve()
    return candidate if within(candidate, KB_ROOT) else None


def unused_evidence(state: State) -> list[str]:
    """Prepared files that the catalog does not name, such as the one before an upgrade that a program held open."""
    folder = KB_ROOT / "prepared"
    used = {prepared_path(source) for source in state.sources.get("sources", [])}
    return [path.relative_to(KB_ROOT).as_posix() for path in sorted(folder.glob("SRC-*.jsonl"))
            if PREPARED_RE.fullmatch(path.name) and path.resolve() not in used] if folder.is_dir() else []


def prepared_check(source: dict[str, Any]) -> dict[str, Any]:
    """Prepared bytes against the recorded hash, and their meta row against the source; never reads the original."""
    path = prepared_path(source)
    if path is None:
        return {"status": "none"}
    if not path.is_file():
        return {"status": "missing", "path": source["preparation"]["path"]}
    data = path.read_bytes()
    prep = source["preparation"]
    first = next((line for line in data.decode("utf-8", errors="replace").split("\n") if line.strip()), "")
    try:
        meta = json.loads(first)
    except ValueError:
        meta = {}
    bound = (sha256_bytes(data) == str(prep.get("prepared_sha256", "")).upper() and meta.get("type") == "meta"
             and meta.get("source_id") == source.get("source_id")
             and str(meta.get("source_sha256", "")).upper() == str(source.get("sha256", "")).upper())
    return {"status": "ok" if bound else "changed", "path": prep["path"]}


def prepared_rows(state: State) -> Iterable[tuple[str, dict[str, Any]]]:
    """Content rows of every prepared source whose bytes still match their record; others are skipped."""
    for source in state.sources.get("sources", []):
        if prepared_check(source)["status"] != "ok":
            continue
        for row in parse_jsonl(prepared_path(source).read_bytes(), source["source_id"]):
            if row.get("type") != "meta":
                yield source["source_id"], row


def prepared_by_older_version(source: dict[str, Any]) -> bool:
    version = source["preparation"].get("preparer_version")
    return not isinstance(version, int) or version < PREPARER_VERSION


def check_sources(state: State) -> dict[str, Any]:
    """Re-hash registered file sources. A record-only write checks only that cited source IDs exist; this is the
    check of current source bytes against the hash recorded at registration."""
    report: dict[str, Any] = {"checked": 0, "unchanged": [], "changed": [], "unavailable": [], "not_checkable": [],
                              "prepared_changed": [], "prepared_by_older_version": [], "history_verified": [],
                              "history_unavailable": [], "history_failed": []}
    for row in state.sources.get("sources", []):
        locator = row.get("locator", {})
        if row.get("supersession") is not None:
            # A historical version: its file has moved on by design; check it against recorded history instead.
            try:
                checked = source_versions.verify_history(BINDING_ROOT, row)
                report["history_verified" if checked["history_verified"] else "history_unavailable"].append(row["source_id"])
            except source_versions.VersionError:
                report["history_failed"].append(row["source_id"])
            continue
        if locator.get("type") != "file" or not row.get("sha256"):
            report["not_checkable"].append(row.get("source_id"))
            continue
        report["checked"] += 1
        path = Path(locator.get("path", ""))
        if not path.is_file():
            report["unavailable"].append(row["source_id"])
        elif sha256_file(path) != row["sha256"]:
            report["changed"].append(row["source_id"])
        else:
            report["unchanged"].append(row["source_id"])
        prepared = prepared_check(row)["status"]
        if prepared in {"missing", "changed"}:
            report["prepared_changed"].append(row["source_id"])
        elif prepared == "ok" and prepared_by_older_version(row):
            report["prepared_by_older_version"].append(row["source_id"])
    return report


def require_valid(state: State) -> None:
    result = validate_state(state)
    if not result["ok"]:
        raise KBError("invalid_state", "KB state is invalid: " + "; ".join(result["errors"][:5]),
                      "Do not write. Run 'fist-kb admin validate' and report to the owner.",
                      error_count=len(result["errors"]))


# ------------------------------------------------------------------------------------------ tool identity


def tool_status() -> dict[str, Any]:
    """Compare the installed package files with the package manifest. Identity, not correctness or permission.

    The tools are the installed Python package, not files in the KB folder, so their recorded inventory is the
    manifest shipped with the package (fist_kb/_manifest.json); nothing in the KB folder is executed or recorded.
    """
    try:
        result = verify_package()
    except PackageIntegrityError as exc:
        return {"status": "mismatch", "files": ["_manifest.json"], "hint": f"The package manifest is unusable: {exc}"}
    if not result["ok"]:
        return {"status": "mismatch", "files": sorted(item["path"] for item in result["errors"]),
                "hint": "Installed package files differ from the package manifest. Reads work; writes are refused "
                        "until the reviewed package is reinstalled."}
    return {"status": "ok"}


# -------------------------------------------------------------------------------------- commit protocol


def stage_file(path: Path, payload: bytes) -> Path:
    while True:  # Not tempfile.mkstemp: on Windows it goes on trying for ever in a folder that takes no new file.
        temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        try:
            descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            break
        except FileExistsError:
            continue
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp


def write_outcome(progress: dict[str, Any], stage: str) -> dict[str, Any]:
    return {"stage": stage, "replaced_files": list(progress["replaced"]),
            "commit_completed": progress["committed"], "verification_completed": progress["verified"],
            "rollback_performed": progress.get("rolled_back", False), "cleanup_errors": list(progress["cleanup_errors"])}


def outcome_for(progress: dict[str, Any]) -> tuple[str, str]:
    """Map commit progress to the model-facing outcome and the v07-compatible stage name."""
    if progress["verified"]:
        return "committed", "commit_completed"
    if progress["committed"]:
        return "committed_unverified", "commit_completed_verification_failed"
    if progress["replaced"] or progress.get("uncertain"):
        return "uncertain", "partial_replacement" if progress["replaced"] else "replacement_uncertain"
    return "not_written", "rolled_back" if progress.get("rolled_back") else "before_replacement"


# Fault injection for tests only: name the steps at which to raise, e.g. "after:records" or "after:records,rollback",
# or end the process there without any cleanup, as a crash does, e.g. "kill:records".
FAULT_ENV = "SEED_KB_TEST_FAULT"


def _fault(step: str) -> None:
    faults = os.environ.get(FAULT_ENV, "").split(",")
    if f"kill:{step.removeprefix('after:')}" in faults:
        os._exit(70)
    if step in faults:
        raise OSError(f"injected fault {step}")


def in_use(exc: OSError) -> KBError:
    return KBError("file_in_use", f"another program keeps a KB file open, or it is protected: {exc}",
                   "Nothing was written. Close programs that use this KB folder, or make it writable, and send the "
                   "same request again.")


_holds_lock = False


@contextlib.contextmanager
def writing(*, look_only: bool = False) -> Iterator[None]:
    """One write at a time, whatever process it comes from. The operating system ends the lock with its holder, so a
    killed write leaves nothing to clean up. The empty lock file stays; only a KB that takes writes gets one. Without
    the lock a write would be unsafe, so it goes on only where the write itself will be refused anyway."""
    global _holds_lock
    try:
        core = json.loads(patiently(CORE_PATH.read_bytes))
    except PermissionError as exc:
        raise in_use(exc) from exc
    except (OSError, ValueError):
        core = None
    if isinstance(core, dict):
        require_v08(core)
    binding = core.get("binding") if isinstance(core, dict) else None
    usable = isinstance(binding, dict) and binding.get("root") == str(BINDING_ROOT)
    deadline = time.monotonic() + WRITE_WAIT
    handle = open_lock(deadline, look_only) if usable else None
    if handle is None:
        yield
        return
    with handle:
        while not lock_file(handle.fileno()):
            if time.monotonic() >= deadline:
                raise KBError("write_locked", f"another write has held this KB for more than {WRITE_WAIT:.0f} seconds",
                              "Nothing was written. Send the same request again when the other write is done.")
            time.sleep(0.02)
        _holds_lock = True
        try:
            yield
        finally:
            _holds_lock = False


def open_lock(deadline: float, look_only: bool) -> Any:
    """The lock file, for reading where it cannot be opened for writing: that is enough to lock it. None where there is
    none and none can be made, because then the folder takes no commit either, or none shall be made."""
    while True:
        for mode in ("rb",) if look_only else ("ab", "rb"):
            try:
                return open(LOCK_PATH, mode)
            except OSError as exc:
                failure = exc
        if not LOCK_PATH.exists():
            return None
        if time.monotonic() >= deadline:
            raise in_use(failure) from failure
        time.sleep(0.05)


def write_under_way() -> bool:
    """Whether another process holds the write lock right now."""
    if _holds_lock:
        return False
    try:
        with open(LOCK_PATH, "rb") as handle:
            return not lock_file(handle.fileno())
    except OSError:
        return False


def lock_file(descriptor: int) -> bool:
    """Try to lock an open file until it is closed. A file system without locks counts as locked: the check of the
    base state right before a commit still applies."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    except OSError:
        return True
    return True


def patiently(action: Any, *arguments: Any) -> Any:
    """Repeat a file operation that Windows refuses while another program has the file open."""
    deadline = time.monotonic() + FILE_WAIT
    while True:
        try:
            return action(*arguments)
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
        time.sleep(0.02)


def check_free(path: Path) -> None:
    """Fail as a replacement would while any program has the file open, however it shares it, but change nothing."""
    if os.name != "nt" or not path.exists():
        return
    if not os.access(path, os.W_OK):
        raise PermissionError(errno.EACCES, "the file is read-only", str(path))
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                   wintypes.DWORD, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80010000, 0, None, 3, 0x80, None)  # read and delete, shared with nobody
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.CloseHandle(handle)


def sync_folder(folder: Path) -> None:
    """Without this a replaced file may be the old one again after a power loss. Windows has no such call."""
    if os.name == "nt":
        return
    try:
        descriptor = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        pass


def put_back(old: dict[Path, bytes | None], progress: dict[str, Any]) -> None:
    """Undo the replacements of a commit that did not reach core.json. All old files are staged before the first one is
    put back, so that a stop at any moment leaves the complete old state for recover(). If this fails, the outcome
    stays uncertain and every staged file is kept."""
    progress["uncertain"] = True
    try:
        _fault("rollback")
        staged = {path: stage_file(path, data) for path, data in old.items() if data is not None}
        for path in reversed(old):
            if path in staged:
                patiently(os.replace, staged[path], path)
                _fault(f"after:back-{path.name}")
            else:
                patiently(path.unlink, True)
    except OSError as exc:
        raise KBError("commit_interrupted", f"a commit stopped halfway and the old files could not be put back: {exc}",
                      "Do not write. 'admin recover' says whether the write can be finished or undone.") from exc
    sync_folder(KB_ROOT)
    progress.update(replaced=[], uncertain=False, rolled_back=True)


def commit(base: State, core: dict[str, Any], records: list[dict[str, Any]], journal: list[dict[str, Any]],
           sources: dict[str, Any], progress: dict[str, Any], prepared: dict[Path, bytes] | None = None) -> State:
    """Publish one revision: stage all files, check nobody changed the base, wait until no file is held open, replace
    prepared evidence and the state files, then core last. A failure before core is replaced puts the old files back.
    Verification reloads and validates the committed state. Progress is updated in place so the caller can report an
    honest outcome whatever fails."""
    payloads = {"records": jsonl_bytes(records), "journal": jsonl_bytes(journal), "sources": json_bytes(sources)}
    core = {**core, "state_files": {name: sha256_bytes(data) for name, data in payloads.items()}}
    candidate = State(core, records, journal, sources, core["state_files"])
    require_valid(candidate)
    payloads["core"] = json_bytes(core)
    names = {**{path: path.relative_to(KB_ROOT).as_posix() for path in prepared or {}},
             **{path: name for name, path in STATE_FILES.items()}, CORE_PATH: "core"}
    data = {**(prepared or {}), **{path: payloads[name] for path, name in names.items() if name in payloads}}
    old: dict[Path, bytes | None] = {}
    staged: dict[Path, Path] = {}
    try:
        for path in data:
            staged[path] = stage_file(path, data[path])
        _fault("before:replace")
        current = {path: patiently(path.read_bytes) if path.exists() else None for path in data}
        changed = [path for path in data if data[path] != current[path]]
        for path in changed:
            patiently(check_free, path)
        # Last, after every wait: the lock keeps out every writer of this version, but not an older one.
        if any(sha256_bytes(patiently(path.read_bytes)) != base.file_hashes[name]
               for name, path in {**STATE_FILES, "core": CORE_PATH}.items()):
            raise KBError("concurrent_write", "the KB changed while this write was prepared",
                          "Nothing was written. Re-read and resend.")
        for path in changed:
            if path == CORE_PATH:
                for folder in {item.parent for item in changed}:
                    sync_folder(folder)
            old[path] = current[path]  # Before the replacement: an interrupt can come at any moment.
            patiently(os.replace, staged[path], path)
            progress["replaced"].append(names[path] if path.parent != KB_ROOT else path.name)
            if path == CORE_PATH:
                progress["committed"] = True
            _fault(f"after:{names[path]}")
        sync_folder(KB_ROOT)
    except BaseException as exc:
        # A staged file that is gone has replaced its target, whether or not the code after the replacement still ran.
        old = {path: data for path, data in old.items() if not staged[path].exists()}
        progress["committed"] = progress["committed"] or CORE_PATH in old
        if old and not progress["committed"]:
            put_back(old, progress)
        if isinstance(exc, PermissionError) and not progress["committed"]:
            raise in_use(exc) from exc
        raise
    finally:
        for temp in staged.values() if not progress.get("uncertain") else ():
            try:
                temp.unlink(missing_ok=True)
            except OSError as exc:
                progress["cleanup_errors"].append({"path": temp.name, "error": str(exc)})
    try:
        committed = load_state()
    except KBError as exc:
        raise KBError("verification_failed", f"the stored state could not be read back: {exc}",
                      "The write is committed but not verified. Do not write; report to the owner.") from exc
    clear_leftovers(3600.0)
    result = validate_state(committed)
    if not result["ok"] or committed.revision != core["revision"]:
        raise KBError("verification_failed", "post-commit verification failed",
                      "The write is committed but not verified. Do not write; report to the owner.")
    progress["verified"] = True
    return committed


def staging_files() -> list[Path]:
    return [path for folder in (KB_ROOT, KB_ROOT / "prepared") if folder.is_dir()
            for path in sorted(folder.iterdir()) if STAGING_RE.fullmatch(path.name)]


def clear_leftovers(older_than: float = 0.0) -> list[str]:
    """Remove the staging files of killed writes from a state that is whole; returns those that could not be removed.
    With an age, those of a writer that may still run, such as an older version without the lock, are left alone."""
    kept = []
    for path in staging_files():
        try:
            if time.time() - path.stat().st_mtime >= older_than:
                patiently(path.unlink, True) if not older_than else path.unlink(missing_ok=True)
        except OSError:
            kept.append(path.relative_to(KB_ROOT).as_posix())
    return kept


def interrupted_commit() -> tuple[str, dict[Path, Path]] | None:
    """What the files that an interrupted commit left can still become, as (choice, where the bytes of each file lie):
    "finish" when they hold the complete new state with its staged core.json, else "undo" when they still hold
    everything the present core.json names. None when neither is complete, or when it is not clear which write it was."""
    present = strict_loads(CORE_PATH.read_bytes().decode("utf-8"), "core.json")
    staged = staging_files()
    on_disk = {name: sha256_file(path) if path.is_file() else None for name, path in STATE_FILES.items()}

    def places_of(core_path: Path) -> dict[Path, Path] | None:
        """Where the complete state that this core.json names lies; None when a part is missing or it is not valid."""
        def lying(path: Path, digest: Any) -> Path | None:
            copies = [path, *(copy for copy in staged if copy.parent == path.parent
                              and STAGING_RE.fullmatch(copy.name)[1] == path.name)]
            return next((copy for copy in copies if copy.is_file() and sha256_file(copy) == digest), None)

        try:
            core = strict_loads(core_path.read_bytes().decode("utf-8"), core_path.name)
            hashes = core["state_files"]
            if core_path != CORE_PATH and (core["revision"] != present["revision"] + 1 or any(
                    # A file that belongs to neither state was changed by something else than this write.
                    digest not in (hashes[name], present["state_files"][name]) for name, digest in on_disk.items())):
                return None
            places = {path: lying(path, hashes[name]) for name, path in STATE_FILES.items()}
            if None in places.values():
                return None
            read = {name: places[path].read_bytes() for name, path in STATE_FILES.items()}
            state = State(core, parse_jsonl(read["records"], "records.jsonl"), parse_jsonl(read["journal"], "journal.jsonl"),
                          strict_loads(read["sources"].decode("utf-8"), "sources.json"), hashes)
            if not validate_state(state)["ok"]:
                return None
            for source in state.sources.get("sources", []):
                path = prepared_path(source)
                if path:
                    places[path] = lying(path, str(source["preparation"].get("prepared_sha256", "")).upper()) or path
        except (KBError, KeyError, TypeError, ValueError, AttributeError):
            return None
        return {**{path: place for path, place in places.items() if place != path},
                **({CORE_PATH: core_path} if core_path != CORE_PATH else {})}

    # A stopped repair leaves a second copy of the same core.json: that is still one write.
    possible = {sha256_file(path): places for path in staged
                if STAGING_RE.fullmatch(path.name)[1] == "core.json" and (places := places_of(path))}
    if possible:
        return ("finish", *possible.values()) if len(possible) == 1 else None
    undo = places_of(CORE_PATH)
    return None if undo is None else ("undo", undo)


def recover(apply: bool = False) -> dict[str, Any]:
    """Compare the files with core.json and say what an interrupted commit can still become; with apply, do that:
    finish or undo it from its own files, or remove the leftovers when the state is whole. Nothing is ever invented."""
    core = read_json_file(CORE_PATH)
    require_v08(core)
    report: dict[str, Any] = {"ok": True, "revision": core.get("revision"),
                              "staging_files": [path.relative_to(KB_ROOT).as_posix() for path in staging_files()]}
    report["files"] = {name: {"recorded": core.get("state_files", {}).get(name),
                              "actual": sha256_file(path) if path.exists() else None} for name, path in STATE_FILES.items()}
    report["consistent"] = all(item["recorded"] == item["actual"] for item in report["files"].values())
    found = None if report["consistent"] else interrupted_commit()
    report["repair"] = found[0] if found else None
    if not apply:
        advice = "The state is whole." + (" --apply removes the staging files that a stopped write left." if
                                          report["staging_files"] else "") if report["consistent"] else \
            f"An interrupted write can be {'finished' if found[0] == 'finish' else 'undone'} from the files it left. " \
            "Ask the owner, then run 'admin recover --apply'." if found else \
            "The files left do not form a complete state that a write has made. The owner can restore the whole " \
            "KnowledgeBase folder from a backup. Do not write and do not edit the hashes in core.json."
        if (KB_ROOT / ".write.lock").exists():
            advice += " A .write.lock is there too: when no process with the PID in it runs any more, delete that file. " \
                "Until then every write is refused, and --apply too."
        return {**report, "next": "Inspection only; nothing was changed. " + advice}
    if not report["consistent"]:
        if not found:
            raise KBError("not_repairable", "the files left do not form a complete state that a write has made; nothing was "
                          "changed", "The owner can restore the whole KnowledgeBase folder from a backup.")
        copies = {path: stage_file(path, place.read_bytes()) for path, place in found[1].items()}
        for path in found[1]:
            patiently(check_free, path)
        for path, copy in copies.items():  # core.json is the last one
            patiently(os.replace, copy, path)
            _fault(f"after:recover-{path.name}")
        for folder in {path.parent for path in copies}:
            sync_folder(folder)
        require_valid(load_state())
    left = clear_leftovers()
    return {**report, "applied": True, "revision": load_state().core["revision"], "consistent": True,
            **({"not_removed": left} if left else {}),
            "next": {"finish": "The interrupted write is finished: its changes are stored. Do not send it again.",
                     "undo": "The interrupted write is undone: its changes are not stored and may be sent again.",
                     None: "The state was whole; leftover staging files are removed."}[report["repair"]]}


def initial_files(purpose: str, owner: str) -> dict[Path, bytes]:
    records, journal, sources = b"", b"", json_bytes({"sources": []})
    core = {"schema": CORE_SCHEMA, "revision": 1, "binding": {"root": str(BINDING_ROOT)}, "purpose": purpose,
            "owner": owner, "current_task": None, "pinned": [], "routes": {},
            "state_files": {"records": sha256_bytes(records), "journal": sha256_bytes(journal),
                            "sources": sha256_bytes(sources)},
            "last_write": None}
    return {RECORDS_PATH: records, JOURNAL_PATH: journal, SOURCES_PATH: sources, CORE_PATH: json_bytes(core)}

