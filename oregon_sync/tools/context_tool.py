"""Shared Oregon team context in S3 (s3://slh-rpa-intg/migration/Oregon/context/): pull it at session start, record each
decision / finding / status change as its own append-only entry, save the few shared summaries with a guarded write.

    py -m oregon_sync.tools.context_tool pull [--person akhil]                 # SessionStart hook; never blocks the session
    py -m oregon_sync.tools.context_tool push-entry --type decision --stream documents --slug bucket-names --text "..."
    py -m oregon_sync.tools.context_tool push status.md                        # guarded: refused if changed since my pull
    py -m oregon_sync.tools.context_tool push-local                            # first push / seeding: local files not in S3
    py -m oregon_sync.tools.context_tool status                                # local changes not pushed yet
    py -m oregon_sync.tools.context_tool init --app <path to App> --person akhil   # CLAUDE.md block, hook, slash commands
    py -m oregon_sync.tools.context_tool seed --memory <memory folder> --person akhil   # one local entry per memory note

Author = --person or OREGON_CONTEXT_PERSON. Nothing is ever deleted or overwritten without a precondition: new keys go up
with IfNoneMatch "*", summaries and index.json with IfMatch on the ETag of the last pull. Our IAM user has no ListBucket,
so index.json (key -> ETag, version) is the catalogue. Every text passes the PHI / secret guard before it is uploaded."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

BUCKET, PREFIX, REGION = "slh-rpa-intg", "migration/Oregon/context/", "us-east-1"
DEFAULT_PROFILE = "slh-oregano-agent"
APP = Path(__file__).resolve().parents[2]
DEFAULT_LOCAL = APP.parent / "_context"                         # outside git
INDEX, STATE, REMOTE = "index.json", ".state.json", ".remote"
SUMMARIES = ("README.md", "rules.md", "status.md", "open-items.md")
TEMPLATES = Path(__file__).resolve().parent / "context_templates"
TOOL = "py -m oregon_sync.tools.context_tool"
BLOCK_START, BLOCK_END = "<!-- oregon-context:start -->", "<!-- oregon-context:end -->"
COMMANDS = ("context-sync.md", "context-update.md")
INDEX_TRIES = 5
PERSON_ENV = "OREGON_CONTEXT_PERSON"
TYPES = ("decision", "finding", "status", "question")
STREAMS = ("documents", "stage3", "pm", "clinical", "general")
_NAME = re.compile(r"[a-z0-9-]{1,40}")


class ContextError(Exception):
    """A refusal with a stable code (alerting and the CLI key on it) and a plain detail - never the offending text."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


# ---------- guard ----------

_AWS_KEY_ID = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_AWS_SECRET = re.compile(r"aws_secret_access_key", re.IGNORECASE)
_PASSWORD = re.compile(r"\b(?:password|passwd|pwd)\b[ \t]*[:=][ \t]*\S", re.IGNORECASE)
# standalone digit run: not touching a letter, digit or "_", and not part of 1,886,030 / 20261127.1 (a "," or "." that
# joins it to more digits); a list "100001, 100002" or a sentence-ending "123456789." still counts
_STANDALONE = r"(?<!\w)(?<!\d[,.])\d{%d,}(?!\w|[,.]\d)"
_LONG_ID = re.compile(_STANDALONE % 9)
_ID_LIKE = re.compile(_STANDALONE % 6)
_YYYYMMDD = re.compile(r"20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])")   # a date in a file name, not an id
_DATE = r"(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4})"
_DOB = re.compile(r"\b(?:dob|date of birth|birth ?date)\b[^\n]{0,20}?" + _DATE, re.IGNORECASE)


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def guard(text: str, source: Path | None = None) -> None:
    """Refuse text that looks like a secret or PHI (the detail names the line, never the match)."""
    if source is not None and any(p.lower() == "oregon_work" for p in Path(source).resolve().parts):
        raise ContextError("CONTEXT_PHI_PATH", f"{Path(source).name} is under oregon_work (patient data) - never uploaded")
    for pattern, what in ((_AWS_KEY_ID, "an AWS access key id"), (_AWS_SECRET, "an AWS secret key name"),
                          (_PASSWORD, "a password line")):
        m = pattern.search(text)
        if m:
            raise ContextError("CONTEXT_SECRET", f"line {_line(text, m.start())} looks like {what}")
    m = _LONG_ID.search(text)
    if m:
        raise ContextError("CONTEXT_PHI_IDS", f"line {_line(text, m.start())} has a 9+ digit number (patient / document id?)")
    ids = [m for m in _ID_LIKE.finditer(text) if not _YYYYMMDD.fullmatch(m.group())]
    if len(ids) >= 3:
        raise ContextError("CONTEXT_PHI_IDS", f"{len(ids)} numbers of 6+ digits from line {_line(text, ids[0].start())} "
                                              "(an id list?)")
    m = _DOB.search(text)
    if m:
        raise ContextError("CONTEXT_PHI_DOB", f"line {_line(text, m.start())} looks like a date of birth")


# ---------- names and entry text ----------

def check_name(value: str, what: str) -> str:
    if not _NAME.fullmatch(value or ""):
        raise ContextError("CONTEXT_BAD_NAME", f"{what} must be 1-40 of a-z, 0-9, '-'")
    return value


def entry_key(when: datetime, person: str, slug: str) -> str:
    check_name(person, "person"), check_name(slug, "slug")
    return f"entries/{when:%Y}/{when:%m}/{when:%Y-%m-%dT%H%M%S}_{person}_{slug}.md"


def entry_text(kind: str, person: str, when: datetime, stream: str, body: str, links: list[str],
               supersedes: str = "") -> str:
    if kind not in TYPES:
        raise ContextError("CONTEXT_BAD_FIELD", f"type must be one of {', '.join(TYPES)}")
    if stream not in STREAMS:
        raise ContextError("CONTEXT_BAD_FIELD", f"stream must be one of {', '.join(STREAMS)}")
    if any("\n" in x for x in [*links, supersedes]):
        raise ContextError("CONTEXT_BAD_FIELD", "links and supersedes are one line each")
    head = [f"type: {kind}", f"person: {check_name(person, 'person')}", f"time: {when.isoformat(timespec='seconds')}",
            f"stream: {stream}", f"links: {json.dumps(list(links))}"] + ([f"supersedes: {supersedes}"] if supersedes else [])
    return "---\n" + "\n".join(head) + "\n---\n\n" + body.strip("\n") + "\n"


# ---------- S3 store (Adapter over the boto3 client) ----------

def _error(exc: ClientError) -> tuple[str, int | None]:
    return (str(exc.response.get("Error", {}).get("Code", "")),
            exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode"))


class Store:
    """Get and conditional put under one prefix. Keys are relative to the prefix; nothing here deletes or lists."""

    def __init__(self, s3: Any, bucket: str = BUCKET, prefix: str = PREFIX, denied_is_missing: bool = False) -> None:
        """denied_is_missing: the caller has no s3:ListBucket, so S3 answers a missing key with 403 AccessDenied (12/29: our
        user). Safe because every write is conditional - an existing key is still never replaced; a denied put still fails."""
        self.s3, self.bucket, self.prefix, self.denied_is_missing = s3, bucket, prefix, denied_is_missing

    def get(self, key: str) -> tuple[bytes, str] | None:
        try:
            response = self.s3.get_object(Bucket=self.bucket, Key=self.prefix + key)
            return response["Body"].read(), response["ETag"]
        except ClientError as exc:
            code, status = _error(exc)
            if code in ("NoSuchKey", "NotFound", "404") or status == 404:
                return None
            if self.denied_is_missing and (code == "AccessDenied" or status == 403):
                return None
            raise ContextError("CONTEXT_S3_FAILED", f"get {key}: {code or status}") from exc
        except BotoCoreError as exc:
            raise ContextError("CONTEXT_S3_FAILED", f"get {key}: {type(exc).__name__}") from exc

    def put_new(self, key: str, body: bytes) -> str:
        """A key that must not exist yet (IfNoneMatch "*"): an existing one is never replaced."""
        return self._put(key, body, {"IfNoneMatch": "*"}, "CONTEXT_EXISTS", f"{key} exists - entries are never replaced")

    def put_if(self, key: str, body: bytes, etag: str | None) -> str:
        """Replace only the version read at the last pull (IfMatch); etag None = the key must not exist yet."""
        condition = {"IfNoneMatch": "*"} if etag is None else {"IfMatch": etag}
        return self._put(key, body, condition, "CONTEXT_CHANGED_SINCE_PULL", f"{key} was saved by someone since your pull")

    def _put(self, key: str, body: bytes, condition: dict[str, str], refused: str, detail: str) -> str:
        try:
            response = self.s3.put_object(Bucket=self.bucket, Key=self.prefix + key, Body=body,
                                          ContentType="text/markdown; charset=utf-8" if key.endswith(".md")
                                          else "application/json", **condition)
            return response["ETag"]
        except ClientError as exc:
            code, status = _error(exc)
            if code == "PreconditionFailed" or status == 412:
                raise ContextError(refused, detail) from exc
            if code == "ConditionalRequestConflict" or status == 409:          # another conditional write in flight
                raise ContextError("CONTEXT_CHANGED_SINCE_PULL", f"{key} is being saved by someone else") from exc
            if "IfMatch" in condition and (code in ("NoSuchKey", "NotFound") or status == 404):
                raise ContextError("CONTEXT_CHANGED_SINCE_PULL", f"{key} is gone from S3 since your pull") from exc
            raise ContextError("CONTEXT_S3_FAILED", f"put {key}: {code or status}") from exc
        except BotoCoreError as exc:
            raise ContextError("CONTEXT_S3_FAILED", f"put {key}: {type(exc).__name__}") from exc


def read_index(store: Store) -> tuple[dict[str, Any], str | None]:
    found = store.get(INDEX)
    if found is None:
        return {"version": 0, "objects": {}}, None
    bad = ContextError("CONTEXT_BAD_INDEX", "index.json is not a valid index - fix it by hand, it is never rewritten")
    try:
        index = json.loads(found[0])
    except ValueError as exc:
        raise bad from exc
    if not isinstance(index, dict) or not isinstance(index.get("version"), int) or not isinstance(index.get("objects"), dict):
        raise bad
    return index, found[1]


def add_to_index(store: Store, entries: dict[str, str], sleep: Callable[[float], None] | None = None) -> int:
    """Merge key -> ETag into index.json with a guarded save; a racing writer makes us re-read and retry (bounded, with
    jittered backoff). Returns the new index version."""
    for attempt in range(INDEX_TRIES):
        index, etag = read_index(store)
        index["objects"].update(entries)
        index["version"] += 1
        body = json.dumps(index, indent=1, sort_keys=True).encode("utf-8")
        try:
            store.put_if(INDEX, body, etag)
            return index["version"]
        except ContextError as exc:
            if exc.code != "CONTEXT_CHANGED_SINCE_PULL":
                raise
            if attempt < INDEX_TRIES - 1:
                (sleep or time.sleep)(min(2.0, 0.1 * 2 ** attempt) * random.uniform(0.5, 1.5))
    raise ContextError("CONTEXT_INDEX_BUSY", f"index.json changed under us {INDEX_TRIES} times - push again shortly")


# ---------- local copy + state ----------

_ENTRY_KEY = re.compile(r"entries/\d{4}/\d{2}/\d{4}-\d{2}-\d{2}T\d{6}_[a-z0-9-]{1,40}_[a-z0-9-]{1,40}\.md")
_HISTORY_KEY = re.compile(r"history/(?:README|rules|status|open-items)/\d{4}-\d{2}-\d{2}T\d{6}_[a-z0-9-]{1,40}\.md")


def _valid_key(key: str) -> bool:
    """Only the layout's keys are written locally (an odd index entry can never write outside the folder)."""
    return key in SUMMARIES or bool(_ENTRY_KEY.fullmatch(key) or _HISTORY_KEY.fullmatch(key))


def _person_of(key: str) -> str:
    return key.rsplit("/", 1)[1].split("_")[1]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    part.replace(path)


def _load_state(local: Path) -> dict[str, Any]:
    path = local / STATE
    try:
        state = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except ValueError as exc:
        raise ContextError("CONTEXT_BAD_STATE", f"{path} is not readable - fix or move it (a pull rebuilds it)") from exc
    if not isinstance(state, dict):
        raise ContextError("CONTEXT_BAD_STATE", f"{path} is not a state file - fix or move it (a pull rebuilds it)")
    for name, empty in (("etags", {}), ("hashes", {}), ("pulled_version", 0), ("pushed_version", 0), ("unindexed", [])):
        state.setdefault(name, empty)
    return state


def _save_state(local: Path, state: dict[str, Any]) -> None:
    _write(local / STATE, json.dumps(state, indent=1, sort_keys=True).encode("utf-8"))


def _record(state: dict[str, Any], key: str, etag: str, data: bytes, unindexed: bool = False) -> None:
    state["etags"][key], state["hashes"][key] = etag, _sha(data)
    if unindexed and key not in state["unindexed"]:
        state["unindexed"].append(key)


def _index_pending(store: Store, local: Path, state: dict[str, Any]) -> None:
    """Add the pushed-but-unindexed keys to index.json; if S3 is busy or down they stay queued for the next push."""
    pending = {k: state["etags"][k] for k in state["unindexed"]}
    if not pending:
        return
    try:
        version = add_to_index(store, pending)
    except ContextError as exc:
        if exc.code not in ("CONTEXT_INDEX_BUSY", "CONTEXT_S3_FAILED"):
            raise
        return
    state["unindexed"] = [k for k in state["unindexed"] if k not in pending]
    state["pushed_version"] = version
    _save_state(local, state)


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ContextError("CONTEXT_BAD_FIELD", f"{path.name} is not UTF-8 text") from exc


# ---------- pull ----------

@dataclass
class PullReport:
    new_entries: list[str]                       # entries not seen before, other people's first
    changed: list[str]                           # summaries that changed since the last pull
    version: int                                 # index version now on disk
    conflicts: list[str] = field(default_factory=list)   # local edit kept, remote copy saved next to it as <name>.remote
    skipped: list[str] = field(default_factory=list)     # index keys outside the layout (never written)
    missing: list[str] = field(default_factory=list)     # in the index but not in S3 (retried at the next pull)


def pull(store: Store, local: Path, person: str) -> PullReport:
    """Download every index key whose ETag differs from the last pull. Everything is fetched before anything is written,
    so a pull that fails half way leaves the local copy as it was. A local file edited since the last pull is never
    overwritten: the remote version goes next to it as <name>.remote for a merge."""
    index, _ = read_index(store)
    state = _load_state(local)
    fetched: dict[str, tuple[bytes, str]] = {}
    report = PullReport([], [], index["version"])
    for key, etag in sorted(index["objects"].items()):
        if not _valid_key(key):
            report.skipped.append(key)
        elif state["etags"].get(key) != etag:
            got = store.get(key)
            if got is None:
                report.missing.append(key)
            else:
                fetched[key] = got
    for key, (data, etag) in fetched.items():
        path, remote = local / key, _sha(data)
        if path.is_file() and _sha(path.read_bytes()) not in (remote, state["hashes"].get(key)):
            _write(path.with_name(path.name + REMOTE), data)
            report.conflicts.append(key)
        else:
            _write(path, data)
        if key.startswith("entries/") and key not in state["etags"]:
            report.new_entries.append(key)
        elif key in SUMMARIES:
            report.changed.append(key)
        _record(state, key, etag, data)
    report.new_entries.sort(key=lambda k: (_person_of(k) == person, k))
    state["pulled_version"] = index["version"]
    _save_state(local, state)
    return report


# ---------- push ----------

def push_entry(store: Store, local: Path, person: str, kind: str, stream: str, slug: str, body: str,
               links: Iterable[str] = (), supersedes: str = "", now: datetime | None = None,
               source: Path | None = None) -> str:
    """A new append-only entry (IfNoneMatch "*"), the same file locally, then the index (queued if that step fails)."""
    when = (now or datetime.now()).replace(microsecond=0)
    key = entry_key(when, person, slug)
    text = entry_text(kind, person, when, stream, body, list(links), supersedes)
    guard(text, source)
    data = text.encode("utf-8")
    state = _load_state(local)
    etag = store.put_new(key, data)
    _write(local / key, data)
    _record(state, key, etag, data, unindexed=True)
    _save_state(local, state)
    _index_pending(store, local, state)
    return key


def push_summary(store: Store, local: Path, person: str, name: str, now: datetime | None = None) -> str:
    """Save a summary only over the version of the last pull (IfMatch); then an immutable history copy, then the index."""
    if name not in SUMMARIES:
        raise ContextError("CONTEXT_BAD_FIELD", f"summary must be one of {', '.join(SUMMARIES)}")
    check_name(person, "person")
    path = local / name
    if not path.is_file():
        raise ContextError("CONTEXT_NO_FILE", f"no {name} in {local}")
    if path.with_name(name + REMOTE).exists():
        raise ContextError("CONTEXT_MERGE_PENDING", f"merge {name + REMOTE} into {name}, delete the {REMOTE} file, push again")
    guard(_text(path), path)
    data = path.read_bytes()
    when = (now or datetime.now()).replace(microsecond=0)
    history = f"history/{name[:-3]}/{when:%Y-%m-%dT%H%M%S}_{person}.md"
    state = _load_state(local)
    _record(state, name, store.put_if(name, data, state["etags"].get(name)), data, unindexed=True)
    _save_state(local, state)
    _record(state, history, store.put_new(history, data), data, unindexed=True)
    _write(local / history, data)
    _save_state(local, state)
    _index_pending(store, local, state)
    return name


def push_local(store: Store, local: Path, person: str) -> list[str]:
    """First push / seeding: local entries and summaries that are not in the index. Every file is guarded before the
    first upload, so one refused file stops the whole push with nothing sent."""
    state = _load_state(local)
    _index_pending(store, local, state)
    index, _ = read_index(store)
    known = set(index["objects"]) | set(state["unindexed"])
    entries = [p for p in sorted((local / "entries").rglob("*.md")) if p.relative_to(local).as_posix() not in known] \
        if (local / "entries").is_dir() else []
    summaries = [local / n for n in SUMMARIES if n not in known and (local / n).is_file()]
    for path in entries:
        if not _ENTRY_KEY.fullmatch(path.relative_to(local).as_posix()):
            raise ContextError("CONTEXT_BAD_NAME", f"{path.relative_to(local).as_posix()} is not an entry name")
    for path in entries + summaries:
        guard(_text(path), path)
    pushed = []
    for path in entries:
        key, data = path.relative_to(local).as_posix(), path.read_bytes()
        try:
            etag = store.put_new(key, data)
        except ContextError as exc:
            got = store.get(key) if exc.code == "CONTEXT_EXISTS" else None
            if got is None or got[0] != data:                    # someone else's different file under this name
                raise
            etag = got[1]
        _record(state, key, etag, data, unindexed=True)
        _save_state(local, state)
        pushed.append(key)
    _index_pending(store, local, state)
    for path in summaries:
        pushed.append(push_summary(store, local, person, path.name))
    return pushed


def local_version(local: Path) -> int:
    """The overall context number (index.json version) this copy last pulled or pushed; 0 = never synced."""
    state = _load_state(local)
    return max(state["pulled_version"], state["pushed_version"])


def status(local: Path) -> list[str]:
    """Local changes not in S3 yet: edited or new summaries, entries never pushed, pushed keys not in the index."""
    state = _load_state(local)
    out = set(state["unindexed"])
    out.update(n for n in SUMMARIES if (local / n).is_file() and _sha((local / n).read_bytes()) != state["hashes"].get(n))
    if (local / "entries").is_dir():
        out.update(k for k in (p.relative_to(local).as_posix() for p in (local / "entries").rglob("*.md"))
                   if k not in state["etags"])
    return sorted(out)


# ---------- init (CLAUDE.md block, SessionStart hook, slash commands) ----------

def render(name: str, **values: str) -> str:
    text = (TEMPLATES / name).read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    if "{{" in text:
        raise ContextError("CONTEXT_BAD_TEMPLATE", f"{name} has a placeholder with no value")
    return text


def hook_command(app: Path, person: str) -> str:
    folder = str(app).replace("'", "''")                     # PowerShell single-quoted string
    return f"powershell -NoProfile -Command \"Set-Location '{folder}'; {TOOL} pull --person {person}\""


def _with_block(old: str, block: str) -> str:
    """The marked block replaced in place, or appended after a blank line; the rest of the file is kept byte for byte."""
    start = old.find(BLOCK_START)
    end = old.find(BLOCK_END, start + 1) if start >= 0 else -1
    if start >= 0 and end >= 0:
        return old[:start] + block + old[end + len(BLOCK_END):]
    gap = "" if not old or old.endswith("\n\n") else "\n" if old.endswith("\n") else "\n\n"
    return old + gap + block + "\n"


def _with_hook(path: Path, command: str) -> bytes | None:
    """settings.json with one SessionStart entry for the pull (an older pull entry is updated, not doubled); None when it
    already has it. Other keys and hooks are kept."""
    bad = ContextError("CONTEXT_BAD_SETTINGS", f"{path} is not a settings file we can merge into - fix it by hand")
    try:
        settings = json.loads(path.read_bytes().decode("utf-8")) if path.is_file() else {}
    except ValueError as exc:                                    # UnicodeDecodeError is a ValueError too
        raise bad from exc
    original = json.loads(json.dumps(settings)) if path.is_file() else None
    hooks_map = settings.setdefault("hooks", {}) if isinstance(settings, dict) else None
    groups = hooks_map.setdefault("SessionStart", []) if isinstance(hooks_map, dict) else None
    if not isinstance(groups, list) or not all(isinstance(g, dict) and isinstance(g.get("hooks", []), list) for g in groups):
        raise bad
    hooks = [h for g in groups for h in g.get("hooks", []) if isinstance(h, dict)]
    ours = [h for h in hooks if f"{TOOL.split()[-1]} pull" in str(h.get("command", ""))]
    if ours:
        ours[0]["command"] = command
    else:
        groups.append({"hooks": [{"type": "command", "command": command}]})
    return None if settings == original else (json.dumps(settings, indent=2) + "\n").encode("utf-8")


def init(app: Path, person: str, start: Path, confirm: Callable[[str], bool]) -> list[Path]:
    """Wire the folder Claude is started from: the CLAUDE.md block, the SessionStart pull hook and /context-sync,
    /context-update. Shows every planned change and writes only if confirm(text) says yes; a second run changes nothing."""
    check_name(person, "person")
    app, start = Path(app), Path(start)
    values = {"person": person, "app": str(app), "local": str(app.parent / "_context"), "tool": TOOL}
    planned: dict[Path, bytes] = {}
    claude = start / "CLAUDE.md"
    old = claude.read_bytes().decode("utf-8") if claude.is_file() else ""
    block = BLOCK_START + "\n" + render("claude_block.md", **values).strip("\n") + "\n" + BLOCK_END
    if _with_block(old, block) != old:
        planned[claude] = _with_block(old, block).encode("utf-8")
    settings = start / ".claude" / "settings.json"
    new_settings = _with_hook(settings, hook_command(app, person))
    if new_settings is not None:
        planned[settings] = new_settings
    for name in COMMANDS:
        path, data = start / ".claude" / "commands" / name, render(name, **values).encode("utf-8")
        if not path.is_file() or path.read_bytes() != data:
            planned[path] = data
    if not planned:
        return []
    full = planned.get(settings, b"").decode("utf-8")
    shown = {claude: f"marked block:\n{block}\n", settings: f"SessionStart hook: {hook_command(app, person)}\nfull file:\n{full}"}
    text = "\n".join(f"== {p} ({'update' if p.exists() else 'new'}) ==\n"
                     + (shown.get(p) or planned[p].decode("utf-8")) for p in planned)
    if not confirm(text):
        return []
    for path, data in planned.items():
        _write(path, data)
    return list(planned)


# ---------- seed (one time, local only) ----------

@dataclass
class SeedReport:
    written: list[Path]                          # local files made (entries, README.md); nothing is uploaded
    refused: list[tuple[str, str]]               # (note file name, guard / name code) - left out, fix and seed again


def _without_front_matter(text: str) -> str:
    return text.split("\n---\n", 1)[1].lstrip("\n") if text.startswith("---\n") and "\n---\n" in text else text


def readme_text() -> str:
    """The shared README: layout, commands and the two prompts (rendered for any person) for pasting."""
    values = {"person": "<your name>", "app": "<App folder>", "local": "_context", "tool": TOOL}
    prompts = {f"{n[len('context-'):-3]}_prompt": _without_front_matter(render(n, **values)).strip("\n") for n in COMMANDS}
    return render("README.md", **prompts)


def seed(memory: Path, local: Path, person: str) -> SeedReport:
    """One local finding entry per memory note (MEMORY.md excepted), dated by the note's file time, slug from its name,
    every one through the guard; plus README.md if there is none. Upload later with push-local, after review."""
    check_name(person, "person")
    report = SeedReport([], [])
    for note in sorted(Path(memory).glob("*.md"), key=lambda p: p.name.lower()):
        if note.name == "MEMORY.md":
            continue
        try:
            when = datetime.fromtimestamp(note.stat().st_mtime).replace(microsecond=0)
            slug = re.sub(r"[^a-z0-9-]+", "-", note.stem.lower()).strip("-")[:40].strip("-") or "note"
            key = entry_key(when, person, slug)
            data = entry_text("finding", person, when, "general", _text(note), []).encode("utf-8")
            guard(data.decode("utf-8"), note)
            path = local / key
            if path.is_file():
                if path.read_bytes() != data:
                    raise ContextError("CONTEXT_EXISTS", f"{key} exists with other text")
                continue
        except ContextError as exc:
            report.refused.append((note.name, exc.code))
            continue
        _write(path, data)
        report.written.append(path)
    readme = local / "README.md"
    if not readme.exists():
        _write(readme, readme_text().encode("utf-8"))
        report.written.append(readme)
    return report


# ---------- command line ----------

def _store(profile: str | None) -> Store:
    import boto3
    from botocore.config import Config
    session = boto3.session.Session(profile_name=profile, region_name=REGION)
    config = Config(connect_timeout=10, read_timeout=60, retries={"mode": "standard", "total_max_attempts": 3})
    return Store(session.client("s3", config=config), denied_is_missing=True)     # no ListBucket on our user


def _person(value: str | None) -> str:
    person = value or os.environ.get(PERSON_ENV, "")
    if not person:
        raise ContextError("CONTEXT_NO_PERSON", f"give --person or set {PERSON_ENV} once on this machine")
    return check_name(person, "person")


def _title(path: Path) -> str:
    """The first heading (else the first text line) after the front matter - names and titles only in the pull report."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if lines[:1] == ["---"] and "---" in lines[1:]:
        lines = lines[lines.index("---", 1) + 1:]
    text = [x.strip() for x in lines if x.strip() and x.strip() != "---"]
    heading = next((x for x in text if x.startswith("#")), text[0] if text else "")
    return heading.lstrip("#").strip()[:100]


def _confirm(text: str, yes: bool) -> bool:
    print(text)
    if yes:
        return True
    try:
        return input("Write these files? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _pull_lines(report: PullReport, local: Path) -> list[str]:
    if not (report.new_entries or report.changed or report.conflicts or report.skipped or report.missing):
        if report.version == 0:
            return [f"context: no shared index in S3 yet (or no read access) - working from the local copy {local}"]
        return [f"context: up to date (index v{report.version}) - {local}"]
    lines = [f"context: pulled index v{report.version} into {local}"]
    if report.new_entries:
        lines.append(f"new entries ({len(report.new_entries)}):")
        lines += [f"  {k}  - {_title(local / k)}" for k in report.new_entries]
    if report.changed:
        lines.append("summaries changed: " + ", ".join(report.changed))
    lines += [f"MERGE NEEDED: {k} - your local edit is kept; the other version is in {k}{REMOTE}" for k in report.conflicts]
    lines += [f"skipped (not a context key): {k}" for k in report.skipped]
    lines += [f"missing in S3 (retried next pull): {k}" for k in report.missing]
    return lines


def _cli_pull(a: argparse.Namespace) -> int:
    """Never blocks a session: no AWS, no profile, a refusal - one warning line and exit 0, local copy untouched."""
    try:
        report = pull(_store(a.profile), a.local, a.person or os.environ.get(PERSON_ENV, ""))
    except (ContextError, BotoCoreError) as exc:
        code = exc.code if isinstance(exc, ContextError) else type(exc).__name__
        print(f"context: pull skipped ({code}) - working from the local copy")
        return 0
    print(*_pull_lines(report, a.local), sep="\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--local", type=Path, default=DEFAULT_LOCAL, help=f"local copy (default {DEFAULT_LOCAL})")
    common.add_argument("--person", default=None, help=f"author (default: env {PERSON_ENV})")
    common.add_argument("--profile", default=DEFAULT_PROFILE, help=f"AWS profile (default {DEFAULT_PROFILE})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("pull", "push-local", "status"):
        sub.add_parser(name, parents=[common])
    pe = sub.add_parser("push-entry", parents=[common])
    pe.add_argument("--type", required=True, help=" | ".join(TYPES))
    pe.add_argument("--stream", required=True, help=" | ".join(STREAMS))
    pe.add_argument("--slug", required=True, help="short name, a-z 0-9 -")
    body = pe.add_mutually_exclusive_group(required=True)
    body.add_argument("--file", type=Path)
    body.add_argument("--text")
    pe.add_argument("--link", action="append", default=[], help="commit, sheet cell, file path (repeatable)")
    pe.add_argument("--supersedes", default="", help="the entry key this one corrects")
    ps = sub.add_parser("push", parents=[common])
    ps.add_argument("name", help=" | ".join(SUMMARIES))
    it = sub.add_parser("init", parents=[common])
    it.add_argument("--app", type=Path, required=True, help="the App repo folder on this machine")
    it.add_argument("--start", type=Path, default=Path.cwd(), help="the folder Claude is started from (default: here)")
    it.add_argument("--yes", action="store_true", help="write without asking (the change is still printed)")
    sd = sub.add_parser("seed", parents=[common])
    sd.add_argument("--memory", type=Path, required=True, help="the Claude memory folder holding the notes")
    a = ap.parse_args(argv)
    if a.cmd == "pull":
        return _cli_pull(a)
    try:
        if a.cmd == "status":
            pending = status(a.local)
            print(f"context: local copy at v{local_version(a.local)}")
            print(*(f"not pushed: {k}" for k in pending), sep="\n") if pending else print("context: nothing to push")
            return 1 if pending else 0
        person = _person(a.person)
        if a.cmd == "init":
            written = init(a.app.resolve(), person, a.start.resolve(), lambda text: _confirm(text, a.yes))
            print(*(f"wrote {p}" for p in written), sep="\n") if written else print("context: init changed nothing")
            return 0
        if a.cmd == "seed":
            done = seed(a.memory, a.local, person)
            print(*(f"wrote {p}" for p in done.written), *(f"REFUSED {n} ({c})" for n, c in done.refused), sep="\n")
            print(f"context: {len(done.written)} local files, {len(done.refused)} refused - review {a.local}, then push-local")
            return 0
        if a.cmd == "push-entry":
            text = _text(a.file) if a.file else a.text
            key = push_entry(_store(a.profile), a.local, person, a.type, a.stream, a.slug, text, a.link, a.supersedes,
                             source=a.file)
            print(f"pushed {key}")
        elif a.cmd == "push":
            push_summary(_store(a.profile), a.local, person, a.name)
            print(f"pushed {a.name} (history copy kept)")
        elif a.cmd == "push-local":
            done = push_local(_store(a.profile), a.local, person)
            print(*(f"pushed {k}" for k in done), sep="\n") if done else print("context: nothing new to push")
        print(f"context: now v{local_version(a.local)}")
        queued = _load_state(a.local)["unindexed"]
        if queued:
            print(f"WARNING: {len(queued)} pushed file(s) not in index.json yet - the next push adds them", file=sys.stderr)
    except ContextError as exc:
        print(f"ERROR {exc.code}: {exc.detail}", file=sys.stderr)
        if exc.code == "CONTEXT_CHANGED_SINCE_PULL":
            print("  run pull: your file is kept and the other version is saved as <name>.remote; merge, delete the "
                  ".remote file, push again", file=sys.stderr)
        return 2
    except BotoCoreError as exc:
        print(f"ERROR CONTEXT_S3_FAILED: {type(exc).__name__}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
