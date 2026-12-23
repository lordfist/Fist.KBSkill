"""Fist KB writes (Seed KB v08 engine): one call validates, commits, verifies and echoes what was stored.

The model supplies meaning (operations and text); this module allocates IDs, resolves $refs, archives every
replaced value, builds and validates the candidate, commits it with core last and reads it back. A preview
stops before publication and returns a preview_id that commits exactly that candidate later.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
import re
import types
from pathlib import Path
from typing import Any

from . import kb_store as store
from . import source_versions
from .kb_store import KBError, KINDS, LIMITS, CORE_LIMITS, FIELD_TYPES, SCHEMA, AUTOMATIC_FIELDS, shown, shown_names, \
    utf8_len

WRITE_KEYS = {"changes", "note", "by", "expect_revision", "preview", "confirm", "request_id"}
OPS = ("new", "set", "log", "add", "remove", "status", "restore", "core", "source")
ID_FIELDS = {name for name, kind in FIELD_TYPES.items() if kind in {"ids", "source_ids"}}
ECHO_FULL_BYTES = 2000
DIFF_CONTEXT = 80
MAX_CHANGES = 200
NOTE_LIMIT = 1000
REF_RE = re.compile(r"^\$[A-Za-z][A-Za-z0-9_]{0,30}$")
PREVIEW_RE = re.compile(r"^P[0-9]+-[0-9A-F]{16}$")
CORE_TARGET = {"current_task": "current_task", "pin": "pinned", "unpin": "pinned", "route": "routes",
               "remove_route": "routes", "purpose": "purpose", "owner": "owner", "guest_reads": "guest_reads"}
DEFAULT_ORIGIN = {"owner_decision": "owner_message", "source_claim": "source", "inference": "inference"}
# Request keys that callers also try inside a change, with the value to show in a hint.
REQUEST_KEYS = {"expect_revision": "N", "by": '"<your name>"', "note": '"<why>"', "request_id": '"<token>"',
                "preview": "true"}
# Common words for names the schema spells differently. For hints only: a refused request is never repaired.
LIKELY = {
    "kind": {"observation": ["observed_fact"], "fact": ["observed_fact"], "result": ["observed_fact"],
             "finding": ["observed_fact", "inference"], "lesson": ["recommendation", "observed_fact"],
             "conclusion": ["inference"], "hypothesis": ["assumption", "inference"], "claim": ["source_claim"],
             "decision": ["owner_decision", "recommendation"], "rule": ["owner_decision", "recommendation"],
             "suggestion": ["recommendation"], "question": ["open_question"], "todo": ["task"]},
    "status": {"done": ["completed", "resolved"], "finished": ["completed", "resolved"],
               "closed": ["completed", "resolved"], "completed": ["resolved"], "resolved": ["completed"],
               "answered": ["resolved"], "open": ["active"], "started": ["active"], "in_progress": ["active"],
               "waiting": ["awaiting_owner"], "on_hold": ["paused"], "abandoned": ["cancelled"],
               "outdated": ["superseded", "historical"], "replaced": ["superseded"], "archived": ["historical"]},
    "origin": {"user": ["owner_message"], "owner": ["owner_message"], "agent": ["peer_message"],
               "peer": ["peer_message"], "file": ["source"], "web": ["source"], "document": ["source"],
               "observed": ["observation"], "inferred": ["inference"]},
}
KIND_MEANS = {"observed_fact": "something seen or checked", "inference": "a conclusion drawn from other knowledge",
              "recommendation": "advice for later work", "assumption": "taken as true without a check",
              "owner_decision": "the owner decided it"}
LIST_TAKES = {
    "topics": f"names of lowercase letters, digits, _ . - (at most {LIMITS['topic_name']} characters each)",
    "ids": "record IDs such as DEC-0001, or \"$name\" for a record created in this call",
    "source_ids": "source IDs such as SRC-0001. A file or URL needs a source operation first: {\"source\": {\"ref\": \"s\", "
                  "\"locator\": {\"type\": \"url\", \"url\": \"...\"}}}; then cite it as \"$s\"",
    "text_list": "texts, one for each option"}
ORIGIN_KEYS = {"type", "by", "at", "channel", "reason"}
# The short form: {"do": WORD, ...}, one job for one record, every argument a plain value. short_form() turns it into
# changes before anything else happens, so every rule for changes holds for it too.
SHORT_REQUEST = {"do", "by", "note", "request_id", "preview", "expect_revision"}
SHORT_UPDATE = ("step", "next", "stop", "status", "current_task")
SHORT_ORIGIN = ("type", "by", "at", "channel")
PLAIN_TYPES, LIST_TYPES = {"title", "statement", "text", "quote"}, {"topics", "ids", "source_ids"}
ORIGIN_HINT = (f"origin takes \"type\" (required, one of {', '.join(SCHEMA['origin_types'])}) and optional \"by\", "
               "\"at\", \"channel\" and \"reason\", all text; a free remark goes in \"reason\". Example: "
               "{\"type\": \"owner_message\", \"by\": \"Owner name\", \"at\": \"2026-12-21\", \"channel\": \"chat\"}")


def write(request: Any) -> dict[str, Any]:
    """The kb_write operation. Never raises; every result names its outcome."""
    progress = {"replaced": [], "committed": False, "verified": False, "cleanup_errors": []}
    try:
        with store.writing():
            return _write(request, progress)
    except KBError as exc:
        return failure(progress, exc.payload())
    except UnicodeEncodeError:
        return failure(progress, {"code": "value_invalid", "message": "a text holds half of a character (a lone surrogate)",
                                  "hint": "Send the text again as valid Unicode."})
    except Exception as exc:  # An unexpected failure still gets an honest outcome.
        return failure(progress, {"code": "internal_error", "message": f"{type(exc).__name__}: {exc}"})


def failure(progress: dict[str, Any], error: dict[str, Any]) -> dict[str, Any]:
    outcome, stage = store.outcome_for(progress)
    advice = {
        "not_written": "Nothing was written. Fix the request and send it again.",
        "committed_unverified": "The write is committed but not verified. Stop writing, run kb_read({}) and report.",
        "uncertain": "Publication cannot be established. Do not resend: check kb_read({\"request\": ID}) or "
                     "kb_read({}) and report. 'admin recover' says whether an interrupted write can be finished.",
        "committed": "The write is committed and verified; only reporting failed.",
    }[outcome]
    if outcome == "not_written" and error.get("code") in {"request_id_conflict", "preview_stale", "write_locked",
                                                          "file_in_use", "v07_kb_requires_migration"}:
        advice = error["hint"]
    elif progress.get("rolled_back"):
        advice = "Nothing was written: the commit stopped halfway and the old files were put back. Send the request again."
    result = {"ok": outcome == "committed", "outcome": outcome, "error": error, "next": advice}
    if outcome != "not_written" or progress.get("rolled_back"):
        result["detail"] = {"write_outcome": store.write_outcome(progress, stage)}
    return result


def _write(request: Any, progress: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise KBError("request_invalid", "a write request is one JSON object",
                      "Send {\"do\": \"log\", \"id\": \"TASK-0001\", \"log\": \"...\"} or {\"changes\": [...]}.")
    if "do" not in request:
        return write_changes(request, progress)
    word = request["do"]
    changes, current = short_form(request)
    try:
        return write_changes(changes, progress, current)
    except KBError as exc:
        raise in_short_words(exc, word) from exc


def short_form(request: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """The request with changes that a short call stands for, and the task that must be the current one for it. An
    argument that does not belong to the word is refused, never dropped: it may show that something else was meant."""
    def refuse(message: str, hint: str, code: str = "request_invalid") -> KBError:
        return KBError(code, message, hint)

    word = request["do"]
    if word not in ("log", "update", "new"):
        meant = {"set": "update", "status": "update", "change": "update", "progress": "update", "finish": "update",
                 "complete": "update", "note": "log", "add_log": "log", "create": "new", "record": "new"}.get(str(word).casefold())
        raise refuse(f"do must be log, update or new, not {shown(word)}", (f"Did you mean {meant}? " if meant else "") +
                     "log adds a note to a record, update changes a task or a status, new creates a record.")
    if mixed := [key for key in ("changes", "confirm") if key in request]:
        raise refuse(f"do and {mixed[0]} cannot be in one request", "Send one job with do, or everything in changes.")
    for key, advice in (("by", "Give your agent name as by."), ("note", "Leave note out when it does not apply."),
                        ("request_id", "Leave request_id out, or give this request a name of its own.")):
        if isinstance(request.get(key), str) and request[key].strip().casefold() in {"", "null"}:
            raise refuse(f"{key} is {shown(request[key]) if request[key].strip() else 'empty'}", advice, "value_invalid")
    given = {key: value for key, value in request.items() if key not in SHORT_REQUEST}
    kind = given.get("kind")
    if word == "new":
        if not isinstance(kind, str) or kind not in KINDS:
            raise refuse(f"unknown kind {shown(kind)}" if "kind" in given else "do=new needs kind, title and statement",
                         did_you_mean("kind", kind, KINDS) + f"Kinds: {', '.join(KINDS)}.",
                         "kind_invalid" if "kind" in given else "request_invalid")
        fields = [field for field in store.kind_fields(kind) if FIELD_TYPES[field] in PLAIN_TYPES | LIST_TYPES]
        allowed = ["kind", *fields, "status", "current_task", *(f"origin_{key}" for key in SHORT_ORIGIN)]
        needed = ["title", "statement"]
    else:
        allowed, needed = (["id", "log"], ["id", "log"]) if word == "log" else (["id", *SHORT_UPDATE, "log"], ["id"])
    for key in given:
        if key not in allowed:
            kind_of = store.PREFIX_KIND.get(str(given.get("id")).split("-")[0])
            raise refuse(f"do={word} takes no {shown(key)}", surplus_hint(word, key, allowed, kind_of))
    values: dict[str, Any] = {}
    for key, value in given.items():
        plain_list = key != "current_task" and FIELD_TYPES.get(key) in LIST_TYPES
        items = re.split(r"[,\s]+", value.strip()) if plain_list and isinstance(value, str) else value
        items = [item for item in items if item] if plain_list and isinstance(items, list) else [value]
        example = "" if not plain_list else ", for example \"" + {
            "topics": "imports, tests", "ids": "DEC-0001, FACT-0002", "source_ids": "SRC-0001"}[FIELD_TYPES[key]] + "\""
        placeholders = {"null", "none"} if plain_list else {"null"}
        if not items or any(not isinstance(item, str) or not item.strip() or item.strip().casefold() in placeholders for item in items):
            text = isinstance(value, str) or value is None
            raise refuse(f"{key} is {'empty' if text and not str(value or '').strip() else shown(value)}",
                         "With kind=task, current_task is the word new; otherwise leave it out." if key == "current_task" and word == "new" else
                         "The word none clears the current task; leave current_task out to keep it." if key == "current_task" else
                         "Leave that word out of the list." if len(items) > 1 else
                         f"{key} is one plain text{example}." if key in needed or not (text or value == []) else
                         f"Leave {key} out when it does not apply.", "value_invalid")
        if plain_list and any(item[0] in "[{\"'" for item in items):
            raise refuse(f"{key} is {shown(value)}", f"{key} is one plain text without brackets and quotes{example}.", "value_invalid")
        if (plain_list or key in {"id", "current_task"}) and any(item.startswith("$") for item in items):
            raise refuse(f"{key} is {shown(value)}", "A name with $ works only inside changes. Give the ID of an existing record.",
                         "value_invalid")
        values[key] = items if plain_list else value
    if missing := [key for key in needed if key not in values]:
        raise refuse(f"do={word} needs {' and '.join(missing)}", f"do={word} takes: {', '.join(allowed)}.")
    result = {key: value for key, value in request.items() if key in SHORT_REQUEST and key != "do"}
    task, current = values.pop("current_task", None), None
    if word == "log":
        return {**result, "changes": [{"log": {"id": values["id"], "text": values["log"]}}]}, None
    if word == "new":
        if task is not None and (task != "new" or kind != "task"):
            raise refuse(f"current_task is {shown(task)}", "With do=new and kind=task, current_task is the word new, which makes the "
                         "created task the current one; otherwise leave it out.", "value_invalid")
        origin = {key: values.pop(f"origin_{key}") for key in SHORT_ORIGIN if f"origin_{key}" in values}
        types = SCHEMA["origin_types"]
        if origin and origin.get("type") not in types:
            raise refuse(f"origin_type {shown(origin['type'])} is not an origin type" if "type" in origin else
                         "origin_type is missing", did_you_mean("origin", origin.get("type"), types) +
                         f"origin_type is one of {', '.join(types)}. Leave all origin_ arguments out if you do not know it.",
                         "value_invalid")
        if values.get("status") == "superseded" and "superseded" in KINDS[kind]["statuses"]:
            raise refuse("superseded needs the newer record", "Create the record without status. When a newer one exists, "
                         "supersede it with changes and the status operation.", "value_invalid")
        record = {"ref": "new", **values, **({"origin": origin} if origin else {})}
        return {**result, "changes": [{"new": record}, *([{"core": {"current_task": "$new"}}] if task else [])]}, None
    rid, fields = values["id"], {key: values[key] for key in ("step", "next", "stop") if key in values}
    if not fields and "status" not in values and task is None:
        raise refuse(f"do=update needs at least one of {', '.join(SHORT_UPDATE)}", "For a note alone use do=log.")
    if task == "new":
        raise refuse("current_task is 'new'", "The word new belongs to do=new. Here it is a task's ID, or none.", "value_invalid")
    if values.get("status") == "superseded" and "superseded" in KINDS.get(  # else the refusal lists the kind's own ones
            store.PREFIX_KIND.get(rid.split("-")[0], "inference"))["statuses"]:
        raise refuse("superseded needs the newer record", "Use changes: " + json.dumps({"changes": [{"status": {
            "id": rid, "status": "superseded", "by": "NEWER_ID"}}]}) + ", with expect_revision.", "value_invalid")
    if task is not None and task != rid:
        current = rid  # Only the task that is the current one may hand over to another one, or to none.
        task = None if task.strip().casefold() == "none" else task
    changes = [*([{"set": {"id": rid, "fields": fields}}] if fields else []),
               *([{"status": {"id": rid, "status": values["status"]}}] if "status" in values else []),
               *([{"log": {"id": rid, "text": values["log"]}}] if "log" in values else []),
               *([{"core": {"current_task": task}}] if "current_task" in given else [])]
    return {**result, "changes": changes}, current


def surplus_hint(word: str, key: str, allowed: list[str], kind: str | None) -> str:
    """Where an argument belongs that a word of the short form does not take; kind is that of the record named by id."""
    takes = f"do={word} takes: {', '.join(allowed)}."
    if word == "new":
        if key == "id":
            return "Leave id out: the KB gives the new record its ID. To change an existing record use do=update without kind."
        if key == "log":
            return "Create the record first, then add the note with do=log and the ID from the answer."
        if key in {"options", "resolution", "origin"}:
            return ("origin is given as origin_type, origin_by, origin_at and origin_channel." if key == "origin" else
                    f"{key} is no plain text: use changes with the new operation.")
        return takes
    if key == "kind":
        return "Leave kind out: a record keeps its kind. To create a record use do=new, without id."
    if key in {"title", "statement"}:
        return "To create a record use do=new, without id. To rewrite the text of a record use changes: " \
            "{\"changes\": [{\"set\": {\"id\": \"ID\", \"fields\": {\"statement\": \"...\"}}}], \"expect_revision\": N}."
    if word == "log" and key in SHORT_UPDATE:
        return f"log only adds a note. To change {key} use do=update; it takes the note too, as log."
    if key == "text":
        return "The note is given as log."
    if key in FIELD_TYPES and kind and key not in store.kind_fields(kind):
        return f"The kind {kind} has no {key}. It has: {', '.join(store.kind_fields(kind))}."
    if FIELD_TYPES.get(key) in LIST_TYPES:
        return "A list is changed with changes, which adds without replacing: " \
            f"{{\"changes\": [{{\"add\": {{\"id\": \"ID\", \"field\": \"{key}\", \"items\": [\"...\"]}}}}]}}."
    if key.startswith("origin"):
        return "Only a new record takes an origin here. For the origin of a note use changes with the log operation."
    if key in FIELD_TYPES:
        return f"To change {key} use changes: {{\"changes\": [{{\"set\": {{\"id\": \"ID\", \"fields\": {{\"{key}\": ...}}}}}}], " \
            "\"expect_revision\": N}. " + takes
    return takes


def in_short_words(exc: KBError, word: str) -> KBError:
    """The refusal of a short call without the places and shapes of changes, which its caller never wrote."""
    details = {key: value for key, value in exc.details.items() if key != "change"}
    message, hint = re.sub(r"^change \d+:? ", "", str(exc)), exc.hint
    if exc.code == "revision_required":
        message = f"do={word} replaces stored values here and needs expect_revision"
        hint = "Add expect_revision: the number that revision had in the answer where you last read this record (or the " \
            "current task). If you have not read it, read it first. Never simply take the newest one."
    elif exc.code == "unknown_id":
        hint = "Use the ID of an existing record. To create one use do=new."
    elif exc.code == "field_too_large" and "log text" in message:
        hint = "Shorten it, split it into several calls with do=log, or put the detail in a new linked record."
    elif exc.code == "value_invalid" and FIELD_TYPES.get(details.get("field")) in LIST_TYPES:
        kind = FIELD_TYPES[details["field"]]
        hint = f"{details['field']} takes " + (LIST_TAKES["topics"] if kind == "topics" else
                                               f"the {'source ' if kind == 'source_ids' else ''}IDs of existing "
                                               f"{'sources' if kind == 'source_ids' else 'records'}") + ", separated by commas."
    elif exc.code == "field_not_allowed":
        hint = "Only a task has step, next and stop. For any other record use status, or add a note with do=log."
    return KBError(exc.code, message, hint, **details)


def write_changes(request: dict[str, Any], progress: dict[str, Any], current: str | None = None) -> dict[str, Any]:
    unknown = sorted(set(request) - WRITE_KEYS)
    if unknown:
        short = " For one job with plain arguments start with do: {\"do\": \"log\", \"id\": \"TASK-0001\", \"log\": \"...\"}; do is " \
            "log, update or new." if "changes" not in request else ""
        raise KBError("request_invalid", f"unknown request keys: {shown_names(unknown)}",
                      f"Allowed keys: {', '.join(sorted(WRITE_KEYS))}.{short}")
    tools = store.tool_status()
    if tools["status"] != "ok":
        raise KBError("tools_unverified", f"tool identity is {tools['status']}", tools.get("hint", ""),
                      files=tools.get("files", []))
    state = store.load_state()
    store.require_valid(state)
    actor = request.get("by") or os.environ.get("KB_ACTOR", "")
    if not isinstance(actor, str) or not actor.strip() or utf8_len(actor) > LIMITS["origin_value"]:
        raise KBError("actor_required", "the writer is not named",
                      "Pass \"by\" (your agent name) or let the host set KB_ACTOR.")
    if request.get("confirm") is not None:
        return confirm_preview(state, request, actor, progress)
    request_id = request.get("request_id")
    if request_id is not None:
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 120:
            raise KBError("request_invalid", "request_id must be a nonempty text of at most 120 characters",
                          "Give this request a short name of its own, or leave request_id out.")
        repeated = repeat_of(state, request_id, request_digest(request.get("changes"), request.get("note"), actor))
        if repeated:
            return repeated
    expected = request.get("expect_revision")
    if expected is not None and (type(expected) is not int or not 1 <= expected <= state.revision):
        raise KBError("request_invalid", f"expect_revision {shown(expected)} is not a revision that this KB has had",
                      "It is a number without quotes. " * isinstance(expected, str) + "Give the number that revision had in the answer where you last read what you are replacing.")
    note = request.get("note")
    if note is not None and (not isinstance(note, str) or not note.strip() or utf8_len(note) > NOTE_LIMIT):
        raise KBError("request_invalid", f"note must be nonempty text of at most {NOTE_LIMIT} B",
                      "note says in a few words why. Put details in a log entry.")
    if request.get("preview") not in (None, True, False):
        raise KBError("request_invalid", f"preview is {shown(request['preview'])}", "preview is true or false, without quotes.")
    changes = request.get("changes")
    if "changes" not in request:
        raise KBError("request_invalid", "the request has neither do nor changes", "For one job with plain arguments: "
                      "{\"do\": \"log\", \"id\": \"TASK-0001\", \"log\": \"...\"}; do is log, update or new. Otherwise: "
                      "{\"changes\": [{\"log\": {\"id\": \"TASK-0001\", \"text\": \"...\"}}]}.")
    if isinstance(changes, str):
        raise KBError("request_invalid", "changes must be a JSON array, not a string",
                      'Send "changes": [...] as an array, without encoding it as quoted JSON.')
    if not isinstance(changes, list) or not changes or len(changes) > MAX_CHANGES:
        raise KBError("request_invalid", f"changes must be a list of 1 to {MAX_CHANGES} operations",
                      "Example: {\"changes\": [{\"log\": {\"id\": \"TASK-0001\", \"text\": \"...\"}}]}")
    replacing = sorted({next(iter(change)) for change in changes if isinstance(change, dict) and len(change) == 1}
                       & set(SCHEMA["replacing_ops"]))
    if replacing and expected is None:
        raise KBError("revision_required", f"{', '.join(replacing)} replaces stored values and needs expect_revision",
                      "Put it beside changes, not inside a change: {\"changes\": [...], \"expect_revision\": N}. N is the "
                      "\"revision\" in the answer where you last read the value you are replacing. If you have not read "
                      "it, read it first ({\"ids\": [...]} for a record, {} for core). Never simply take the newest one.")
    if current is not None and state.core.get("current_task") != current:
        raise KBError("value_invalid", f"{shown(current)} is not the current task, so it cannot hand over to another one",
                      "Leave current_task out to change only this task. To make a task the current one send do=update with that "
                      "task's ID as both id and current_task. The orientation (kb_read {}) names the current one.")
    at = store.utc_now()
    builder = Builder(state, actor, at, expected)
    builder.apply_all(changes)
    builder.finish(note, request_id, request_digest(changes, note, actor))
    if request.get("preview"):
        return store_preview(state, builder, changes, actor, at, note, request_id)
    return publish(state, builder, progress)


def request_digest(changes: Any, note: Any, actor: str) -> str:
    """Identity of one request: its operations, note and writer, so a reused request_id cannot hide a different
    payload."""
    return store.sha256_bytes(json.dumps({"changes": changes, "note": note, "by": actor}, ensure_ascii=False,
                                         sort_keys=True, separators=(",", ":")).encode("utf-8"))


def repeat_of(state: store.State, request_id: str, digest: str) -> dict[str, Any] | None:
    earlier = state.requests.get(request_id)
    if earlier is None:
        return None
    if earlier.get("request_sha256") != digest:
        raise KBError("request_id_conflict", f"request_id {request_id!r} was committed at revision {earlier['rev']} "
                      "with different content", "Nothing was written. Use a new request_id for a different request.")
    return {"ok": True, "outcome": "committed", "repeated": True, "revision": earlier["rev"],
            "ids": earlier.get("ids", {}), "next": "This request was already committed; nothing was written again."}


# ------------------------------------------------------------------------------------------------ hints


def likely(table: str, word: Any, allowed: Any) -> list[str]:
    """The allowed values a common word or a misspelling may stand for; empty when none is clear."""
    if not isinstance(word, str) or len(word) > 40:
        return []
    key = re.sub(r"[\s-]+", "_", word.strip().casefold())
    return [name for name in LIKELY[table].get(key, []) if name in allowed] \
        or difflib.get_close_matches(key, allowed, n=1, cutoff=0.8)


def did_you_mean(table: str, word: Any, allowed: Any) -> str:
    names = likely(table, word, allowed)
    if table == "kind" and len(names) > 1:
        names = [f"{name} ({KIND_MEANS[name]})" for name in names]
    return f"Did you mean {' or '.join(names)}? " if names else ""


def beside_changes(keys: Any) -> str:
    """For request keys written one level too deep; empty when there are none."""
    misplaced = [key for key in REQUEST_KEYS if key in keys]
    if not misplaced:
        return ""
    example = ", ".join(f'"{key}": {REQUEST_KEYS[key]}' for key in misplaced)
    return f"{', '.join(misplaced)} {'belong' if len(misplaced) > 1 else 'belongs'} beside changes, not inside a " \
        f'change: {{"changes": [...], {example}}}. '


def list_form(name: str, value: Any, field: str) -> str:
    """For a value that is no list: show it as one if every item fits the field, else say what the field takes."""
    if isinstance(value, list):
        return ""
    kind = FIELD_TYPES[field]

    def fits(item: str) -> bool:
        if kind == "text_list":
            return bool(item.strip())
        if kind == "topics":
            return bool(store.TOPIC_RE.fullmatch(item)) and len(item) <= LIMITS["topic_name"]
        return bool(REF_RE.fullmatch(item)) or (bool(store.SOURCE_ID_RE.fullmatch(item)) if kind == "source_ids" else
                                                store.is_record_id(item))

    text = value if isinstance(value, str) and utf8_len(value) <= 200 else ""
    items = [text] if kind == "text_list" else [item for item in re.split(r"[\s,;\[\]\"']+", text) if item]
    if items and all(fits(item) for item in items):
        return f"Write a list, also for a single item: {json.dumps(name)}: {json.dumps(items, ensure_ascii=False)}"
    return f"{name} takes a list of {LIST_TAKES[kind]}."


def operation_hint(change: Any) -> str:
    """Diagnose a missing wrapper from unique payload keys; never repair or execute a guessed change.

    Only known key names appear in the hint. Arbitrarily large or private payload values are not echoed.
    """
    stray = "The stray 'op' key is not a wrapper; use the operation name as the outer key. " \
        if isinstance(change, dict) and "op" in change else ""
    signatures = (({"id", "fields"}, "set"), ({"id", "text"}, "log"),
                  ({"kind", "title"}, "new"), ({"id", "status"}, "status"))
    matches = [(keys, verb) for keys, verb in signatures if isinstance(change, dict) and keys <= change.keys()]
    if len(matches) != 1:
        return stray + "No unique operation wrapper is identified. Use exactly one of the named operations, with its " \
            "payload object inside."
    keys, verb = matches[0]
    return stray + f"The supplied {', '.join(sorted(keys))} identify {verb}. Wrap the supplied object as " + \
        '{"' + verb + '": {...}}; keep its payload fields inside that wrapper.'


def publish(state: store.State, builder: "Builder", progress: dict[str, Any]) -> dict[str, Any]:
    store.commit(state, builder.core, builder.records, builder.journal, builder.sources, progress)
    clear_pending()
    result = {"ok": True, "outcome": "committed", "revision": builder.rev, "from_revision": state.revision,
              "changes": builder.echo}
    # Who saw a record at this revision or later has missed nothing that this write did not do itself.
    before = {row["id"]: row.get("updated_rev", 0) for row in state.records if row["id"] in builder.touched}
    if before:
        result["previous_revisions"] = before
    if builder.refs:
        result["ids"] = {name[1:]: rid for name, rid in builder.refs.items()}
    if builder.warnings:
        result["warnings"] = builder.warnings
    return result


# ---------------------------------------------------------------------------------------------- preview


def candidate_hash(builder: "Builder") -> str:
    parts = [store.jsonl_bytes(builder.records), store.jsonl_bytes(builder.journal), store.json_bytes(builder.sources),
             store.json_bytes(builder.core)]
    return store.sha256_bytes(b"\0".join(parts))


def store_preview(state: store.State, builder: "Builder", changes: list[Any], actor: str, at: str, note: Any,
                  request_id: Any) -> dict[str, Any]:
    pending = {"format": "seed-kb-8-pending", "base_revision": state.revision, "at": at, "by": actor, "note": note,
               "request_id": request_id, "changes": changes, "expect_revision": builder.expected,
               "request_sha256": request_digest(changes, note, actor)}
    digest = store.sha256_bytes(json.dumps(pending, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    preview_id = f"P{state.revision}-{digest[:16]}"
    pending["candidate_sha256"] = candidate_hash(builder)
    store.PENDING_DIR.mkdir(exist_ok=True)
    (store.PENDING_DIR / f"{preview_id}.json").write_bytes(store.json_bytes(pending))
    result = {"ok": True, "outcome": "preview", "preview_id": preview_id, "base_revision": state.revision,
              "would_be_revision": builder.rev, "changes": builder.echo,
              "next": f"Nothing is written yet. Commit exactly this with {{\"confirm\": \"{preview_id}\"}}."}
    if builder.refs:
        result["ids"] = {name[1:]: rid for name, rid in builder.refs.items()}
    if builder.warnings:
        result["warnings"] = builder.warnings
    return result


def confirm_preview(state: store.State, request: dict[str, Any], actor: str, progress: dict[str, Any]) -> dict[str, Any]:
    preview_id = request["confirm"]
    extra = sorted(set(request) - {"confirm", "by"})
    if extra:
        raise KBError("request_invalid", f"confirm takes no other keys: {shown_names(extra)}",
                      "Send only {\"confirm\": PREVIEW_ID}; the previewed changes are stored.")
    valid_id = isinstance(preview_id, str) and PREVIEW_RE.fullmatch(preview_id)
    path = store.PENDING_DIR / f"{preview_id}.json" if valid_id else None
    if path is None or not path.exists():
        if valid_id:
            # The ID retains its base revision after commit removes the pending file.
            # Compare decimal text without converting an untrusted, potentially huge integer.
            named_revision = preview_id[1:].split("-", 1)[0].lstrip("0") or "0"
            current_revision = str(state.revision)
            if (len(named_revision), named_revision) < (len(current_revision), current_revision):
                raise KBError("preview_stale", f"the preview ID names revision {named_revision}; "
                              f"the KB is now at revision {state.revision}",
                              "This confirmation attempt wrote nothing. Check the prior confirmation's outcome "
                              "with kb_read({\"request\": ID}) or kb_read({}) before deciding whether to create a new preview.")
        raise KBError("preview_unknown", "no such preview", "Preview again; previews end when the KB changes.")
    pending = store.read_json_file(path)
    if pending["base_revision"] != state.revision:
        raise KBError("preview_stale", f"the KB changed since the preview (revision {pending['base_revision']} -> "
                      f"{state.revision})", "Nothing was written. Preview again.")
    if pending.get("request_id") is not None:
        repeated = repeat_of(state, pending["request_id"], pending["request_sha256"])
        if repeated:
            return repeated
    builder = Builder(state, pending["by"], pending["at"], pending.get("expect_revision"))
    builder.apply_all(pending["changes"])
    entry = builder.finish(pending["note"], pending["request_id"], pending["request_sha256"])
    if candidate_hash(builder) != pending["candidate_sha256"]:
        raise KBError("preview_mismatch", "the rebuilt candidate differs from the preview",
                      "Nothing was written. Preview again.")
    if actor != pending["by"]:  # Only after the check: the preview could not know who confirms it.
        entry["confirmed_by"] = actor
    result = publish(state, builder, progress)
    result["confirmed"] = preview_id
    return result


def clear_pending() -> None:
    if store.PENDING_DIR.exists():
        for path in store.PENDING_DIR.glob("P*.json"):
            path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------------------------- builder


class Builder:
    """Applies operations to a copy of one revision; nothing touches disk until publish."""

    def __init__(self, state: store.State, actor: str, at: str, expected: int | None = None):
        self.base = state
        self.expected = expected
        self.actor, self.at = actor, at
        self.rev = state.revision + 1
        self.records = copy.deepcopy(state.records)
        self.by_id = {row["id"]: row for row in self.records}
        self.journal = list(state.journal)
        self.sources = copy.deepcopy(state.sources) or {"sources": []}
        self.sources.setdefault("sources", [])
        self.core = copy.deepcopy(state.core)
        self.counts = {(kind, rid): len(rows) for kind, index in (("log", state.logs), ("history", state.history))
                       for rid, rows in index.items()}
        self.refs: dict[str, str] = {}
        self.echo: list[dict[str, Any]] = []
        self.ops: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self.touched: set[str] = set()
        self.created: set[str] = set()

    # Allocation and references ---------------------------------------------------------------------

    def next_id(self, prefix: str, existing: set[str]) -> str:
        numbers = [int(rid.split("-", 1)[1]) for rid in existing if rid.startswith(prefix + "-")]
        return f"{prefix}-{max(numbers, default=0) + 1:04d}"

    def allocate(self, changes: list[Any]) -> None:
        record_ids = set(self.by_id)
        source_ids = {row["source_id"] for row in self.sources["sources"]}
        for index, change in enumerate(changes):
            if isinstance(change, dict) and len(change) > 1:
                # status is also a payload key: {"id": ..., "status": "completed"} is an unwrapped status change.
                wrappers = [key for key in change if key in OPS and (key != "status" or isinstance(change[key], dict))]
                if len(wrappers) == 1:
                    verb = wrappers[0]
                    extra = [key for key in change if key != verb]
                    others = " and other extra outer keys" if len(extra) > 1 else ""
                    payload = f"Use only {verb!r} at this level. Put its payload fields inside " + \
                        '{"' + verb + '": {...}}.' if set(extra) - REQUEST_KEYS.keys() else ""
                    raise KBError("operation_invalid",
                                  f"change {index} has operation {verb!r} and extra outer key {shown(extra[0])}{others}",
                                  (beside_changes(extra) + payload).strip(), change=index)
            if not isinstance(change, dict) or len(change) != 1 or next(iter(change)) not in OPS:
                # In an unwrapped status change, by names the newer record.
                stray = set(change) - ({"by"} if "status" in change else set()) if isinstance(change, dict) else ()
                raise KBError("operation_invalid", f"change {index} must be one object with one of: {', '.join(OPS)}",
                              beside_changes(stray) + operation_hint(change), change=index)
            verb, body = next(iter(change.items()))
            if verb not in {"new", "source"} or not isinstance(body, dict):
                continue
            if verb == "new":
                kind = body.get("kind")
                if not isinstance(kind, str) or kind not in KINDS:
                    raise KBError("kind_invalid", f"change {index}: unknown kind {shown(kind)}",
                                  did_you_mean("kind", kind, KINDS) + f"Kinds: {', '.join(KINDS)}.", change=index)
                rid = self.next_id(KINDS[kind]["prefix"], record_ids)
                record_ids.add(rid)
            else:
                rid = self.next_id("SRC", source_ids)
                source_ids.add(rid)
            ref = body.get("ref")
            if ref is not None:
                name = f"${ref}" if isinstance(ref, str) and not ref.startswith("$") else ref
                if not isinstance(name, str) or not REF_RE.fullmatch(name) or name in self.refs:
                    raise KBError("ref_invalid",
                                  f"change {index}: ref must be a new name matching ^[A-Za-z][A-Za-z0-9_]{{0,30}}$ "
                                  "(cited as ^\\$[A-Za-z][A-Za-z0-9_]{0,30}$, e.g. \"d\"; ASCII letters, digits and "
                                  "underscores only, no hyphens)",
                                  "Use an unused ref starting with an ASCII letter and containing only ASCII letters, "
                                  "digits or underscores (1-31 chars, e.g. \"d\" or \"task_1\"), cited as \"$d\".",
                                  change=index)
                self.refs[name] = rid
            body["_id"] = rid
        self.known = types.SimpleNamespace(by_id=record_ids, source_ids=source_ids)

    def rid(self, value: Any, index: int) -> Any:
        if isinstance(value, str) and value.startswith("$"):
            if value not in self.refs:
                raise KBError("unknown_ref", f"change {index}: {shown_names([value])} is not defined by a new or source operation "
                              "in this call", "Give the new record \"ref\": \"name\" and refer to it as \"$name\".",
                              change=index)
            return self.refs[value]
        return value

    def resolve(self, field: str, value: Any, index: int) -> Any:
        if field in ID_FIELDS and isinstance(value, list):
            return [self.rid(item, index) for item in value]
        if field == "resolution" and isinstance(value, dict) and isinstance(value.get("ids"), list):
            return {**value, "ids": [self.rid(item, index) for item in value["ids"]]}
        return value

    def record(self, value: Any, index: int) -> dict[str, Any]:
        rid = self.rid(value, index)
        if not isinstance(rid, str) or rid not in self.by_id:
            known = [item for item in self.by_id if isinstance(rid, str) and item.split("-")[0] == rid.split("-")[0]]
            raise KBError("unknown_id", f"change {index}: no record {shown(rid)} in this KB (revision {self.base.revision})",
                          "Use an existing ID, or a $ref to a record created earlier in this call.",
                          change=index, nearest=difflib.get_close_matches(str(rid)[:80], known, n=3, cutoff=0.5))
        return self.by_id[rid]

    def fresh(self, row: dict[str, Any], index: int) -> dict[str, Any]:
        """A replacing operation must be based on the target's current values: refuse a stale view. A write that only
        added log entries to the record replaced nothing, so it does not count. The write that last changed the record
        is named by its revision too: superseding another record by this one updates it without an operation of its own."""
        if row["id"] not in self.created and self.expected is not None and row.get("updated_rev", 0) > self.expected:
            # A status operation names the older record only, but it changes the newer one too.
            older = {item["id"] for item in self.base.records if item.get("superseded_by") == row["id"]} | {
                item["id"] for item in self.base.journal if item.get("type") == "history"
                and item.get("field") == "superseded_by" and item.get("value") == row["id"]}
            later = [(entry, {op.get("op") for op in entry.get("ops", []) if op.get("id") == row["id"]
                              or (op.get("op") == "status" and op.get("id") in older)})
                     for entry in self.base.writes if entry["rev"] > self.expected]
            later = [(entry, ops) for entry, ops in later if ops or entry["rev"] == row["updated_rev"]]
            if later and all(ops == {"log"} for _, ops in later):
                return row
            since = [{"rev": entry["rev"], "by": entry.get("by"), "note": entry.get("note")}
                     for entry, ops in later if ops != {"log"}][-5:]
            raise KBError("stale_target", f"change {index}: {row['id']} changed at revision {row['updated_rev']}, after "
                          f"the revision {self.expected} this change is based on", "Nothing was written. Read the "
                          "record again and resend with the new revision.", change=index, id=row["id"],
                          written_since=since)
        return row

    # Checks ------------------------------------------------------------------------------------------

    def check_protected(self, field: str, index: int) -> None:
        if field in AUTOMATIC_FIELDS:
            hint = "Use the status operation." if field in {"status", "superseded_by", "supersedes"} else \
                "This field is set by the tool."
            raise KBError("field_protected", f"change {index}: {field} cannot be written directly", hint, change=index)

    def check_field(self, kind: str, field: str, value: Any, index: int) -> None:
        allowed = store.kind_fields(kind)
        self.check_protected(field, index)
        if field not in allowed:
            close = [] if field in REQUEST_KEYS else difflib.get_close_matches(field, allowed, n=2, cutoff=0.6)
            hint = beside_changes([field]) + (f"Did you mean {' or '.join(close)}? " if close else "") + \
                f"{kind} fields: {', '.join(allowed)}. Put dated or other detail in a log entry " \
                "({\"log\": {\"id\": ..., \"text\": ...}}) or in a new linked record."
            raise KBError("field_not_allowed", f"change {index}: {kind} has no field {shown(field)}", hint,
                          change=index, field=shown_names([field]))
        errors, over = store.field_problems(field, value, self.known, kind=kind)
        if errors:
            problem, hint = errors[0], list_form(field, value, field) if field in SCHEMA["list_fields"] else ""
            if field == "origin":
                kind_of = value.get("type") if isinstance(value, dict) else None
                known = kind_of in SCHEMA["origin_types"]
                hint = ("" if known else did_you_mean("origin", kind_of, SCHEMA["origin_types"])) + ORIGIN_HINT
                if not isinstance(value, dict):
                    problem = "origin must be an object" + (", not text" if isinstance(value, str) else "")
                elif set(value) - ORIGIN_KEYS:
                    problem = "origin has unknown keys: " + ", ".join(map(shown, sorted(set(value) - ORIGIN_KEYS)[:5]))
                elif not known:
                    problem = f"origin.type {shown(kind_of)} is not an origin type" if "type" in value else \
                        "origin has no type"
            raise KBError("value_invalid", f"change {index}: {problem}", hint, change=index, field=field)
        if over:
            hint = "Shorten it to the current answer; move background to log entries (at most " \
                f"{LIMITS['log_text']:,} B each), or detail to a new linked record."
            if field in store.SCHEMA["list_fields"]:
                hint = "Split the list, or link a record that groups the items."
            raise KBError("field_too_large", f"change {index}: {over[0]}", hint, change=index, field=field)

    def status_hint(self, given: dict[str, Any], field: str, value: Any) -> str:
        """The status operation for what a set tried as a field, with the IDs as the caller gave them, and where the
        rest of that set belongs, so that following the hint loses nothing."""
        def find(rid: Any) -> dict[str, Any] | None:
            return self.by_id.get(self.refs.get(rid, rid)) if isinstance(rid, str) else None

        row, other = find(given.get("id")), value[0] if isinstance(value, list) and value else value
        own, other = given["id"] if row else "ID", other if field != "status" and find(other) else None
        target, newer = row, other or "NEWER_ID"  # The record whose status changes, and the one that replaces it.
        body = {"id": own}
        if field == "supersedes":
            target, newer, body = find(other) or row, own, {"id": other or "OLDER_ID"}
        statuses = KINDS[target["kind"]]["statuses"] if target else []
        if field != "status" and target and "superseded" not in statuses:
            link = {"add": {"id": own, "field": "related", "items": [other or "OTHER_ID"]}}
            hint = f"{target['kind']} has no status superseded. Link the records instead: {json.dumps(link)}, and end the " \
                f"older one with the status operation. Statuses of {target['kind']}: {', '.join(statuses)}."
        else:
            named = ["superseded"] if field != "status" else [value] if value in statuses else likely("status", value, statuses)
            body["status"] = named[0] if len(named) == 1 else "STATUS"
            if body["status"] == "superseded":
                body["by"] = newer
            hint = f"Use the status operation instead: {json.dumps({'status': body})}." + \
                (f" Statuses of {target['kind']}: {', '.join(statuses)}." if target else "")
        keys = [*(given["fields"] if isinstance(given.get("fields"), dict) else ()), *given]
        rest = [key for key in keys if row and key in store.kind_fields(row["kind"])]
        if rest:
            hint += f" {', '.join(rest)} {'stay' if len(rest) > 1 else 'stays'} in set, under fields, as a change of its own."
        return beside_changes(keys) + hint

    # History -----------------------------------------------------------------------------------------

    def entry(self, kind: str, rid: str, **fields: Any) -> int:
        key = (kind, rid)
        self.counts[key] = self.counts.get(key, 0) + 1
        self.journal.append({"type": kind, "rev": self.rev, "at": self.at, "by": self.actor, "id": rid,
                             "n": self.counts[key], **fields})
        return self.counts[key]

    def archive(self, rid: str, field: str, value: Any) -> dict[str, Any]:
        number = self.entry("history", rid, field=field, value=value)
        return {"history": number, "bytes": utf8_len(json.dumps(value, ensure_ascii=False))}

    def replace_field(self, row: dict[str, Any], field: str, value: Any, index: int, op: str) -> dict[str, Any]:
        old = row.get(field)
        self.check_protected(field, index)  # Before null, which would remove the field without any other check.
        if value is None:
            if field in SCHEMA["required_fields"]:
                raise KBError("value_invalid", f"change {index}: {field} is required and cannot be removed",
                              change=index, field=field)
            if field not in row:
                return {"op": op, "id": row["id"], "field": field, "unchanged": True}
            del row[field]
            self.touched.add(row["id"])
            return {"op": op, "id": row["id"], "field": field, "removed": True, "archived": self.archive(row["id"], field, old)}
        self.check_field(row["kind"], field, value, index)
        if old == value:
            return {"op": op, "id": row["id"], "field": field, "unchanged": True}
        row[field] = value
        self.touched.add(row["id"])
        echo = {"op": op, "id": row["id"], "field": field, "stored": echo_value(value, old)}
        if old is not None:
            echo["archived"] = self.archive(row["id"], field, old)
        return echo

    # Operations -------------------------------------------------------------------------------------

    def apply_all(self, changes: list[Any]) -> None:
        changes = copy.deepcopy(changes)
        self.allocate(changes)
        for index, change in enumerate(changes):
            verb, body = next(iter(change.items()))
            if not isinstance(body, dict):
                raise KBError("operation_invalid", f"change {index}: {verb} takes an object", change=index)
            getattr(self, f"op_{verb}")(body, index)

    def keys(self, body: dict[str, Any], index: int, verb: str, allowed: set[str], required: set[str]) -> None:
        extra = sorted(set(body) - allowed - {"_id"})
        missing = sorted(required - set(body))
        if extra or missing:
            problem = f"unknown keys {shown_names(extra)}" if extra else f"missing {', '.join(missing)}"
            hint = beside_changes(extra) + f"{verb} takes: {', '.join(sorted(allowed))}."
            if verb == "set" and "status" in extra:
                hint = self.status_hint(body, "status", body["status"])
            raise KBError("operation_invalid", f"change {index}: {verb} has {problem}", hint, change=index)

    def op_new(self, body: dict[str, Any], index: int) -> None:
        kind, rid = body["kind"], body["_id"]
        fields = {key: value for key, value in body.items() if key not in {"kind", "ref", "_id", "status"}}
        status = body.get("status", KINDS[kind]["default_status"])
        if status not in KINDS[kind]["statuses"]:
            raise KBError("status_not_allowed", f"change {index}: {shown(status)} is not a status of {kind}",
                          did_you_mean("status", status, KINDS[kind]["statuses"])
                          + f"Use one of {', '.join(KINDS[kind]['statuses'])}.", change=index)
        for field in SCHEMA["required_fields"]:
            if field not in fields:
                raise KBError("value_invalid", f"change {index}: new {kind} needs {field}", change=index, field=field)
        row: dict[str, Any] = {"id": rid, "kind": kind, "status": status}
        origin = fields.pop("origin", None)
        for field, value in fields.items():
            value = self.resolve(field, value, index)
            self.check_field(kind, field, value, index)
            row[field] = value
        # origin is provenance (who said or produced it, and when), never silently the recorder or the write time.
        # Only a missing origin gets the default; one in the wrong form is refused below, not dropped.
        origin = {"type": DEFAULT_ORIGIN.get(kind, "observation")} if origin is None else origin
        self.check_field(kind, "origin", origin, index)
        row["origin"] = origin
        row.update(created_at=self.at, created_by=self.actor, updated_at=self.at, created_rev=self.rev,
                   updated_rev=self.rev)
        self.records.append(row)
        self.by_id[rid] = row
        self.created.add(rid)
        if kind == "owner_decision" and "quote" not in row:
            self.warnings.append(f"{rid}: no quote; add the owner's verbatim words if you have them")
        self.ops.append({"op": "new", "id": rid})
        self.echo.append({"op": "new", "id": rid, "kind": kind, "status": status,
                          "stored": {key: echo_value(value, None) for key, value in row.items()
                                     if key not in {"id", "kind", "status", "created_at", "created_by", "updated_at",
                                                    "created_rev", "updated_rev"}}})

    def op_set(self, body: dict[str, Any], index: int) -> None:
        self.keys(body, index, "set", {"id", "fields"}, {"id", "fields"})
        row = self.fresh(self.record(body["id"], index), index)
        fields = body["fields"]
        if not isinstance(fields, dict) or not fields:
            raise KBError("operation_invalid", f"change {index}: set needs fields: {{name: value}}", change=index)
        for field, value in fields.items():
            if field in {"status", "superseded_by", "supersedes"} and value is not None:
                raise KBError("field_protected", f"change {index}: {field} cannot be written directly",
                              self.status_hint(body, field, value), change=index)
            echo = self.replace_field(row, field, self.resolve(field, value, index), index, "set")
            self.echo.append(echo)
            if not echo.get("unchanged"):
                self.ops.append({"op": "set", "id": row["id"], "field": field})

    def op_log(self, body: dict[str, Any], index: int) -> None:
        self.keys(body, index, "log", {"id", "text", "origin"}, {"id", "text"})
        row = self.record(body["id"], index)
        text = body["text"]
        if not isinstance(text, str) or not text.strip():
            raise KBError("value_invalid", f"change {index}: log text must be nonempty", change=index)
        if utf8_len(text) > LIMITS["log_text"]:
            raise KBError("field_too_large", f"change {index}: log text is {utf8_len(text):,} B; the limit is "
                          f"{LIMITS['log_text']:,}", "Shorten it, split it into several log changes (one call can hold "
                          "them all), or put the detail in a new linked record.", change=index)
        extra = {}
        if "origin" in body:
            self.check_field(row["kind"], "origin", body["origin"], index)
            extra["origin"] = body["origin"]
        number = self.entry("log", row["id"], text=text, **extra)
        self.touched.add(row["id"])
        self.ops.append({"op": "log", "id": row["id"]})
        self.echo.append({"op": "log", "id": row["id"], "entry": number, "stored": echo_value(text, None), **extra})

    def op_add(self, body: dict[str, Any], index: int, remove: bool = False) -> None:
        verb = "remove" if remove else "add"
        self.keys(body, index, verb, {"id", "field", "items"}, {"id", "field", "items"})
        row = self.record(body["id"], index)
        if remove:
            self.fresh(row, index)
        field, items = body["field"], body["items"]
        if field not in SCHEMA["list_fields"] or field not in store.kind_fields(row["kind"]):
            lists = [name for name in SCHEMA["list_fields"] if name in store.kind_fields(row["kind"])]
            raise KBError("field_not_allowed", f"change {index}: {shown(field)} is not a list field of {row['kind']}",
                          f"List fields: {', '.join(lists)}. Use set for other fields.", change=index)
        if not isinstance(items, list) or not items:
            raise KBError("operation_invalid", f"change {index}: items must be a nonempty list",
                          list_form("items", items, field), change=index)
        if any(not isinstance(item, str) for item in items):
            raise KBError("value_invalid", f"change {index}: items must be a list of texts",
                          f"items takes a list of {LIST_TAKES[FIELD_TYPES[field]]}.", change=index, field=field)
        items = self.resolve(field, items, index)
        current = list(row.get(field, []))
        if remove:
            new = [item for item in current if item not in items]
            skipped = [item for item in items if item not in current]
        else:
            new = current + [item for item in dict.fromkeys(items) if item not in current]
            skipped = [item for item in items if item in current]
        echo = self.replace_field(row, field, new if new else None, index, verb)
        echo.pop("stored", None)
        echo.update({"items": [item for item in items if item not in skipped], "count": len(new)})
        if skipped:
            echo["skipped"] = [item if len(item) <= 80 else shown(item) for item in skipped]
        self.echo.append(echo)
        if not echo.get("unchanged"):
            self.ops.append({"op": verb, "id": row["id"], "field": field})

    def op_remove(self, body: dict[str, Any], index: int) -> None:
        self.op_add(body, index, remove=True)

    def op_status(self, body: dict[str, Any], index: int) -> None:
        self.keys(body, index, "status", {"id", "status", "by", "reason"}, {"id", "status"})
        row = self.fresh(self.record(body["id"], index), index)
        status = body["status"]
        if status not in KINDS[row["kind"]]["statuses"]:
            raise KBError("status_not_allowed", f"change {index}: {shown(status)} is not a status of {row['kind']}",
                          did_you_mean("status", status, KINDS[row["kind"]]["statuses"])
                          + f"Use one of {', '.join(KINDS[row['kind']]['statuses'])}.", change=index)
        newer = None
        if status == "superseded":
            if "by" not in body:
                raise KBError("operation_invalid", f"change {index}: superseded needs \"by\": the newer record",
                              change=index)
            newer = self.record(body["by"], index)
            if newer["id"] == row["id"]:
                raise KBError("operation_invalid", f"change {index}: a record cannot supersede itself", change=index)
        elif "by" in body:
            raise KBError("operation_invalid", f"change {index}: \"by\" applies only to superseded",
                          "Inside status, by names the newer record. As the writer's name, " + beside_changes(["by"]).strip(),
                          change=index)
        old = row["status"]
        if old == status and row.get("superseded_by") == (newer or {}).get("id"):
            self.echo.append({"op": "status", "id": row["id"], "unchanged": True})
            return
        archived = self.archive(row["id"], "status", old)
        previous = row.get("superseded_by")
        if previous and (newer is None or previous != newer["id"]):
            self.archive(row["id"], "superseded_by", previous)
            other = self.by_id.get(previous)
            if other and row["id"] in other.get("supersedes", []):
                other["supersedes"] = [item for item in other["supersedes"] if item != row["id"]] or None
                if other["supersedes"] is None:
                    del other["supersedes"]
                self.touched.add(other["id"])
            row.pop("superseded_by", None)
        row["status"] = status
        if newer is not None:
            row["superseded_by"] = newer["id"]
            newer["supersedes"] = list(dict.fromkeys([*newer.get("supersedes", []), row["id"]]))
            self.touched.add(newer["id"])
        self.touched.add(row["id"])
        reason = body.get("reason")
        if reason is not None:
            if not isinstance(reason, str) or not reason.strip() or utf8_len(reason) > LIMITS["text"]:
                raise KBError("value_invalid", f"change {index}: reason must be text of at most {LIMITS['text']} B",
                              change=index)
            target = f" by {newer['id']}" if newer else ""
            self.entry("log", row["id"], text=f"Status {old} -> {status}{target}: {reason}")
        self.ops.append({"op": "status", "id": row["id"]})
        echo = {"op": "status", "id": row["id"], "from": old, "to": status, "archived": archived}
        if newer is not None:
            echo["by"] = newer["id"]
        self.echo.append(echo)

    def op_restore(self, body: dict[str, Any], index: int) -> None:
        self.keys(body, index, "restore", {"id", "field", "history"}, {"id", "history"})
        row = self.fresh(self.record(body["id"], index), index)
        number = body["history"]
        entries = [item for item in self.journal if item.get("type") == "history" and item.get("id") == row["id"]
                   and type(number) is int and item.get("n") == number]
        if not entries:
            raise KBError("history_unknown", f"change {index}: {row['id']} has no history entry {shown(number)}",
                          "Read the record with \"history\": true to see its entries.", change=index)
        entry = entries[0]
        field = body.get("field", entry["field"])
        if field != entry["field"]:
            raise KBError("operation_invalid", f"change {index}: history {number} holds {entry['field']}, not {shown_names([field])}",
                          change=index)
        if field in {"status", "superseded_by"}:
            raise KBError("field_protected", f"change {index}: restore a status with the status operation",
                          change=index)
        echo = self.replace_field(row, field, copy.deepcopy(entry["value"]), index, "restore")
        echo["restored_from"] = number
        self.echo.append(echo)
        if not echo.get("unchanged"):
            self.ops.append({"op": "restore", "id": row["id"], "field": field})

    def op_core(self, body: dict[str, Any], index: int) -> None:
        allowed = set(CORE_TARGET)
        if len(body) != 1 or next(iter(body)) not in allowed:
            raise KBError("operation_invalid", f"change {index}: core takes exactly one of {', '.join(sorted(allowed))}",
                          beside_changes(body) + "Example: {\"core\": {\"current_task\": \"TASK-0001\"}}", change=index)
        key, value = next(iter(body.items()))
        core = self.core
        target = CORE_TARGET[key]
        changed = [entry["rev"] for entry in self.base.writes if self.expected is not None and entry["rev"] > self.expected
                   and any(op.get("op") == "core" and op.get("field", "").split(".")[0] == target
                           for op in entry.get("ops", []))]
        if changed:
            raise KBError("stale_target", f"change {index}: core {key} changed at revision {changed[-1]}, after the "
                          f"revision {self.expected} this change is based on", "Nothing was written. Read again and "
                          "resend with the new revision.", change=index)
        if key == "current_task":
            if value is not None:
                task = self.record(value, index)
                if task["kind"] != "task":
                    raise KBError("value_invalid", f"change {index}: current_task must be a task record",
                                  "Give the ID of a task, such as TASK-0001.", change=index)
                value = task["id"]
            self.core_set("current_task", value, index)
        elif key in {"pin", "unpin"}:
            ids = [self.record(item, index)["id"] for item in (value if isinstance(value, list) else [value])]
            pinned = list(core.get("pinned", []))
            new = pinned + [rid for rid in ids if rid not in pinned] if key == "pin" else \
                [rid for rid in pinned if rid not in ids]
            if len(new) > CORE_LIMITS["pinned"]:
                raise KBError("field_too_large", f"change {index}: at most {CORE_LIMITS['pinned']} pinned records",
                              "Unpin one first, or put the record in a route instead.", change=index)
            self.core_set("pinned", new, index)
        elif key == "route":
            if not isinstance(value, dict) or set(value) - {"topic", "about", "lead"} or "topic" not in value:
                raise KBError("operation_invalid", f"change {index}: route is {{topic, about?, lead?}}", change=index)
            topic = value["topic"]
            if not isinstance(topic, str) or not store.TOPIC_RE.fullmatch(topic) or len(topic) > LIMITS["topic_name"]:
                raise KBError("value_invalid", f"change {index}: topic must be lowercase letters, digits, _ . -",
                              change=index)
            route = dict(core.get("routes", {}).get(topic, {}))
            if "about" in value:
                if not isinstance(value["about"], str) or utf8_len(value["about"]) > CORE_LIMITS["about"]:
                    raise KBError("field_too_large", f"change {index}: about is at most {CORE_LIMITS['about']} B",
                                  change=index)
                route["about"] = value["about"]
            if "lead" in value:
                lead = [self.record(item, index)["id"] for item in value["lead"]] if isinstance(value["lead"], list) else None
                if lead is None or len(lead) > CORE_LIMITS["lead"] or len(set(lead)) != len(lead):
                    raise KBError("value_invalid", f"change {index}: lead is a list of at most {CORE_LIMITS['lead']} "
                                  "distinct IDs", change=index)
                route["lead"] = lead
            routes = dict(core.get("routes", {}))
            if topic not in routes and len(routes) >= CORE_LIMITS["routes"]:
                raise KBError("field_too_large", f"change {index}: at most {CORE_LIMITS['routes']} routes", change=index)
            routes[topic] = route
            self.core_set("routes", routes, index, label=f"routes.{topic}")
        elif key == "guest_reads":
            if not isinstance(value, bool):
                raise KBError("value_invalid", f"change {index}: guest_reads is true or false", change=index)
            self.core_set("guest_reads", value, index)
        elif key == "remove_route":
            routes = dict(core.get("routes", {}))
            if not isinstance(value, str) or value not in routes:
                raise KBError("value_invalid", f"change {index}: no route {shown(value)}", change=index)
            del routes[value]
            self.core_set("routes", routes, index, label=f"routes.{value}")
        else:
            if not isinstance(value, str) or utf8_len(value) > CORE_LIMITS[key]:
                raise KBError("field_too_large", f"change {index}: {key} is text of at most {CORE_LIMITS[key]} B",
                              change=index)
            self.core_set(key, value, index)

    def core_set(self, key: str, value: Any, index: int, label: str | None = None) -> None:
        old = self.core.get(key)
        label = label or key
        if old == value:
            self.echo.append({"op": "core", "field": label, "unchanged": True})
            return
        self.core[key] = value
        echo = {"op": "core", "field": label, "stored": value if not label.startswith("routes.") else
                value.get(label.split(".", 1)[1])}
        if old is not None:
            echo["archived"] = self.archive("core", key, old)
        self.echo.append(echo)
        self.ops.append({"op": "core", "field": label})

    def op_source(self, body: dict[str, Any], index: int) -> None:
        if "revises" in body:
            self.revise_source(body, index)
            return
        self.keys(body, index, "source", {"ref", "locator", "title", "sha256", "size_bytes"}, {"locator"})
        locator = body["locator"]
        row: dict[str, Any] = {"source_id": body["_id"]}
        if not isinstance(locator, dict):
            raise KBError("value_invalid", f"change {index}: locator is {{type: file, path}} or {{type: url, url}}",
                          change=index)
        if locator.get("type") == "file" and set(locator) == {"type", "path"}:
            path = Path(str(locator["path"]))
            if not path.is_absolute():
                raise KBError("value_invalid", f"change {index}: a file locator needs an absolute path", change=index)
            resolved = path.resolve()
            if not store.within(resolved, store.BINDING_ROOT) or store.within(resolved, store.KB_ROOT):
                raise KBError("value_invalid", f"change {index}: a source must be inside the bound root and outside "
                              "KnowledgeBase", change=index)
            if not resolved.is_file():
                raise KBError("value_invalid", f"change {index}: no file at {shown_names([str(path)])}",
                              change=index)
            digest, size = store.sha256_file(resolved), resolved.stat().st_size
            if body.get("sha256") and str(body["sha256"]).upper() != digest:
                raise KBError("value_invalid", f"change {index}: the file's SHA-256 is {digest}, not the one given",
                              change=index)
            row.update(locator={"type": "file", "path": str(path)}, sha256=digest, size_bytes=size)
        elif locator.get("type") == "url" and set(locator) == {"type", "url"} and \
                re.fullmatch(r"https?://\S+", str(locator.get("url", ""))):
            row["locator"] = {"type": "url", "url": locator["url"]}
            digest, size = body.get("sha256"), body.get("size_bytes")
            if digest is not None:
                if not isinstance(digest, str) or not store.SHA_RE.fullmatch(digest.upper()):
                    raise KBError("value_invalid", f"change {index}: sha256 {shown(digest)} is not a SHA-256",
                                  "Give its 64 hexadecimal digits alone, without a prefix such as sha256:, or leave sha256 "
                                  "out.", change=index)
                row["sha256"] = digest.upper()
            if size is not None:
                if type(size) is not int or size < 0:
                    raise KBError("value_invalid", f"change {index}: size_bytes {shown(size)} is not a whole number, 0 or "
                                  "more", "Give the number alone, such as 2048, or leave size_bytes out.", change=index)
                row["size_bytes"] = size
        else:
            raise KBError("value_invalid", f"change {index}: locator is {{type: file, path}} or {{type: url, url}}",
                          change=index)
        for existing in self.sources["sources"]:
            if existing.get("locator") == row["locator"]:
                raise KBError("duplicate_source", f"change {index}: already registered as {existing['source_id']}",
                              "Cite the existing source ID.", change=index, source_id=existing["source_id"])
        if body.get("title") is not None:
            if not isinstance(body["title"], str) or utf8_len(body["title"]) > LIMITS["title"]:
                raise KBError("value_invalid", f"change {index}: title is text of at most {LIMITS['title']} B",
                              change=index)
            row["title"] = body["title"]
        row.update(registered_at=self.at, registered_rev=self.rev, by=self.actor)
        self.sources["sources"].append(row)
        self.ops.append({"op": "source", "id": row["source_id"]})
        self.echo.append({"op": "source", "id": row["source_id"], "locator": row["locator"],
                          "sha256": row.get("sha256"), "size_bytes": row.get("size_bytes")})

    def revise_source(self, body: dict[str, Any], index: int) -> None:
        """A changed file gets a new source version at the same path; the old one keeps its identity and hash."""
        self.keys(body, index, "source", {"ref", "revises", "reason", "record_ids", "git_commit",
                                          "history_unavailable_reason"}, {"revises", "reason", "record_ids"})
        rows = {row["source_id"]: row for row in self.sources["sources"]}
        if not isinstance(body["revises"], str):
            raise KBError("value_invalid", f"change {index}: revises is one source ID, not {shown(body['revises'])}", change=index)
        old = rows.get(body["revises"])
        if old is None:
            raise KBError("unknown_id", f"change {index}: no source {shown(body['revises'])}", change=index)
        if old.get("supersession") is not None or old.get("availability") is not None or old.get("locator", {}).get("type") != "file":
            raise KBError("value_invalid", f"change {index}: only the current version of a file source can be revised",
                          change=index)
        reason, record_ids = body["reason"], [self.rid(item, index) for item in body["record_ids"]] \
            if isinstance(body["record_ids"], list) else None
        if not isinstance(reason, str) or not reason.strip() or not record_ids \
                or any(not isinstance(item, str) or item not in self.known.by_id for item in record_ids):
            raise KBError("value_invalid", f"change {index}: revising a source needs a reason and record_ids of the "
                          "records that explain the change", change=index)
        if ("git_commit" in body) == ("history_unavailable_reason" in body):
            raise KBError("value_invalid", f"change {index}: give git_commit or history_unavailable_reason",
                          "git_commit is a full commit that holds the old bytes; otherwise say why history is "
                          "unavailable.", change=index)
        path = Path(old["locator"]["path"])
        if not path.is_file():
            raise KBError("value_invalid", f"change {index}: no file at {path}", change=index)
        digest = store.sha256_file(path)
        if digest == old.get("sha256"):
            raise KBError("no_change", f"change {index}: the file still matches {old['source_id']}",
                          "No new version is needed.", change=index)
        try:
            history = source_versions.git_history(store.BINDING_ROOT, old, body["git_commit"]) if "git_commit" in body \
                else {"kind": "unavailable", "reason": str(body["history_unavailable_reason"]).strip()}
        except source_versions.VersionError as exc:
            raise KBError("value_invalid", f"change {index}: {exc}", change=index) from exc
        if history["kind"] == "unavailable" and not history["reason"]:
            raise KBError("value_invalid", f"change {index}: history_unavailable_reason must be nonempty", change=index)
        new_id = body["_id"]
        self.archive("core", f"sources.{old['source_id']}", copy.deepcopy(old))
        old["supersession"] = {"source_id": new_id, "actor": self.actor, "reason": reason, "record_ids": record_ids,
                               "observed_at": self.at, "history": history}
        row = {"source_id": new_id, "locator": copy.deepcopy(old["locator"]), "sha256": digest,
               "size_bytes": path.stat().st_size, "supersedes": old["source_id"], "registered_at": self.at,
               "registered_rev": self.rev, "by": self.actor}
        if old.get("title"):
            row["title"] = old["title"]
        self.sources["sources"].append(row)
        self.ops.append({"op": "source", "id": new_id})
        self.echo.append({"op": "source", "id": new_id, "revises": old["source_id"], "sha256": digest,
                          "history": history["kind"]})

    # Finish ----------------------------------------------------------------------------------------

    def finish(self, note: Any, request_id: Any, digest: str) -> dict[str, Any]:
        if not self.ops:
            raise KBError("no_change", "the operations change nothing", "Nothing was written; the values are already "
                          "stored.", changes=self.echo)
        for rid in self.touched - self.created:
            if rid in self.by_id:
                self.by_id[rid].update(updated_at=self.at, updated_rev=self.rev)
        note = note or "; ".join(" ".join(part for part in (op["op"], op.get("id"), op.get("field")) if part)
                                 for op in self.ops[:6]) + (" ..." if len(self.ops) > 6 else "")
        entry = {"type": "write", "rev": self.rev, "at": self.at, "by": self.actor, "note": note, "ops": self.ops}
        if self.refs:
            entry["ids"] = {name[1:]: rid for name, rid in self.refs.items()}
        if request_id is not None:
            entry["request_id"] = request_id
            entry["request_sha256"] = digest
        self.journal.append(entry)
        self.core["revision"] = self.rev
        self.core["last_write"] = {"rev": self.rev, "at": self.at, "by": self.actor, "note": note}
        return entry


def echo_value(value: Any, old: Any) -> Any:
    """Echo short values whole; for long text show the changed span against the old value."""
    if not isinstance(value, str) or utf8_len(value) <= ECHO_FULL_BYTES:
        return value
    if isinstance(old, str):
        return {"bytes": utf8_len(value), "diff": span_diff(old, value)}
    return {"bytes": utf8_len(value), "start": value[:600] + "…"}


def span_diff(old: str, new: str) -> dict[str, Any]:
    prefix = 0
    limit = min(len(old), len(new))
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]:
        suffix += 1
    removed, added = old[prefix:len(old) - suffix], new[prefix:len(new) - suffix]

    def clip(text: str) -> str:
        return text if len(text) <= 1500 else text[:700] + f" …[{len(text) - 1400} characters]… " + text[-700:]

    return {"at": prefix, "before": old[max(0, prefix - DIFF_CONTEXT):prefix], "removed": clip(removed),
            "added": clip(added), "after": new[len(new) - suffix:len(new) - suffix + DIFF_CONTEXT]}
