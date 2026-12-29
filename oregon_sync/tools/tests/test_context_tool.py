"""Unit tests for oregon_sync/tools/context_tool.py: PHI / secret guard, entry names and text, the S3 store adapter with
conditional writes, the guarded index, pull / push / status, init and seeding. Synthetic text only; S3 is an in-memory fake.
   py -m pytest oregon_sync/tools/tests/test_context_tool.py -q"""
from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from oregon_sync.tools import context_tool as tool

NOW = datetime(2026, 12, 29, 10, 15, 0)
INDEX = tool.PREFIX + tool.INDEX


def _client_error(code: str, status: int, op: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, op)


class FakeS3:
    """In-memory S3 with ETags (quoted md5) and the PutObject IfMatch / IfNoneMatch preconditions. fail_puts[key] = n refuses
    the next n puts of key with 412; before_put[key] runs once just before the next put of key (another writer racing)."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.fail_puts: dict[str, int] = {}
        self.before_put: dict[str, Callable[[], None]] = {}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise _client_error("NoSuchKey", 404, "GetObject")
        body, etag = self.objects[Key]
        return {"Body": io.BytesIO(body), "ETag": etag}

    def put_object(self, Bucket: str, Key: str, Body: bytes, IfMatch: str | None = None, IfNoneMatch: str | None = None,
                   **_: Any) -> dict[str, Any]:
        hook = self.before_put.pop(Key, None)
        if hook:
            hook()
        if self.fail_puts.get(Key, 0) > 0:
            self.fail_puts[Key] -= 1
            raise _client_error("PreconditionFailed", 412, "PutObject")
        current = self.objects.get(Key)
        if IfNoneMatch == "*" and current is not None:
            raise _client_error("PreconditionFailed", 412, "PutObject")
        if IfMatch is not None:
            if current is None:
                raise _client_error("NoSuchKey", 404, "PutObject")
            if current[1] != IfMatch:
                raise _client_error("PreconditionFailed", 412, "PutObject")
        etag = '"' + hashlib.md5(Body).hexdigest() + '"'
        self.objects[Key] = (bytes(Body), etag)
        return {"ETag": etag}

    def index(self) -> dict[str, Any]:
        return json.loads(self.objects[INDEX][0])


class OfflineS3:
    def get_object(self, **_: Any) -> dict[str, Any]:
        raise EndpointConnectionError(endpoint_url="https://s3.example.invalid")

    put_object = get_object


def _no_sleep(_: float) -> None:
    return None


def _code(exc_info: pytest.ExceptionInfo) -> str:
    return exc_info.value.code


# ---------- Task 1: guard, names, entry text ----------

def test_guard_refuses_aws_key_id():
    with pytest.raises(tool.ContextError) as e:
        tool.guard("profile key " + "AKIA" + "Z" * 16 + " found")
    assert _code(e) == "CONTEXT_SECRET"


def test_guard_refuses_password_line():
    with pytest.raises(tool.ContextError) as e:
        tool.guard("notes\nPassword: hunter2\n")
    assert _code(e) == "CONTEXT_SECRET"
    with pytest.raises(tool.ContextError):
        tool.guard("aws_secret_access_key is in the box file")


def test_guard_refuses_long_id():
    with pytest.raises(tool.ContextError) as e:
        tool.guard("chart 123456789 needs a look")
    assert _code(e) == "CONTEXT_PHI_IDS"


def test_guard_refuses_id_list():
    for text in ("ids 100001 100002 100003", "ids 100001, 100002, 100003.", "rows:\n555111\n555222\n555333\n"):
        with pytest.raises(tool.ContextError) as e:
            tool.guard(text)
        assert _code(e) == "CONTEXT_PHI_IDS"
    tool.guard("two ids 100001 and 100002 only")                # fewer than 3 is fine


def test_guard_refuses_dob():
    for text in ("DOB: 01/02/1980", "date of birth was 1980-01-02", "birthdate 1/2/80"):
        with pytest.raises(tool.ContextError) as e:
            tool.guard(text)
        assert _code(e) == "CONTEXT_PHI_DOB"
    tool.guard("the DOB column comes from PM")


def test_guard_refuses_file_under_oregon_work(tmp_path: Path):
    with pytest.raises(tool.ContextError) as e:
        tool.guard("plain text", source=tmp_path / "oregon_work" / "query_results" / "note.md")
    assert _code(e) == "CONTEXT_PHI_PATH"
    tool.guard("plain text", source=tmp_path / "Plans" / "note.md")


def test_guard_passes_project_text():
    tool.guard("PM holds 1,886,030 rows (1,000,000-row ceiling); cutoff 12/28/2026, go-live 01/19/2027.\n"
               "Fixed in commit e3b0c44298fc1c149afbf4c8996fb92427ae41e4 (short 3f2a9c1e7b4d).\n"
               "Result file Q39_20261228_203837.csv, pack 20261127.1, agent 3.7.0, entry 2026-12-29T101500.\n"
               "Patient files are saved only under oregon_work, never in the repo. 140,607 files / 98.8 GB.\n")


def test_guard_passes_yyyymmdd_dates_in_file_names():
    tool.guard("query_results/20261228, client-call-answers-20261126.md, Q39_20261228_203837.csv, run 20261229.\n")


def test_guard_still_refuses_eight_digit_ids_that_are_not_dates():
    with pytest.raises(tool.ContextError) as e:
        tool.guard("ids 12345678, 23456789, 34567890\n")
    assert _code(e) == "CONTEXT_PHI_IDS"


def test_entry_key_layout():
    assert tool.entry_key(NOW, "akhil", "q40-findings") == "entries/2026/12/2026-12-29T101500_akhil_q40-findings.md"


def test_entry_key_bad_name():
    for person, slug in (("Akhil", "x"), ("akhil", "has space"), ("akhil", "a" * 41), ("", "x"), ("akhil", "../x")):
        with pytest.raises(tool.ContextError) as e:
            tool.entry_key(NOW, person, slug)
        assert _code(e) == "CONTEXT_BAD_NAME"


def test_entry_text_front_matter():
    text = tool.entry_text("decision", "akhil", NOW, "documents", "Use bucket names.", ["commit abc1234", "sheet B7"])
    assert text == ('---\ntype: decision\nperson: akhil\ntime: 2026-12-29T10:15:00\nstream: documents\n'
                    'links: ["commit abc1234", "sheet B7"]\n---\n\nUse bucket names.\n')
    text = tool.entry_text("finding", "sam", NOW, "stage3", "Fix.\n", [], supersedes="entries/2026/12/x.md")
    assert "links: []\nsupersedes: entries/2026/12/x.md\n---\n\nFix.\n" in text


def test_entry_text_bad_type():
    with pytest.raises(tool.ContextError) as e:
        tool.entry_text("opinion", "akhil", NOW, "documents", "x", [])
    assert _code(e) == "CONTEXT_BAD_FIELD"
    with pytest.raises(tool.ContextError) as e:
        tool.entry_text("decision", "akhil", NOW, "billing", "x", [])
    assert _code(e) == "CONTEXT_BAD_FIELD"


# ---------- Task 2: store adapter + index ----------

def test_put_new_refuses_existing_key():
    store = tool.Store(FakeS3())
    etag = store.put_new("entries/2026/12/a.md", b"one")
    assert store.get("entries/2026/12/a.md") == (b"one", etag)
    with pytest.raises(tool.ContextError) as e:
        store.put_new("entries/2026/12/a.md", b"two")
    assert _code(e) == "CONTEXT_EXISTS"
    assert store.get("entries/2026/12/a.md") == (b"one", etag)
    assert store.get("missing.md") is None


def test_put_if_refuses_stale_etag():
    s3 = FakeS3()
    store = tool.Store(s3)
    first = store.put_if("status.md", b"v1", None)
    second = store.put_if("status.md", b"v2", first)
    for etag in (first, None):                                   # stale, and "must not exist" on an existing key
        with pytest.raises(tool.ContextError) as e:
            store.put_if("status.md", b"v3", etag)
        assert _code(e) == "CONTEXT_CHANGED_SINCE_PULL"
    assert store.get("status.md") == (b"v2", second)
    with pytest.raises(tool.ContextError) as e:                  # IfMatch on a key that is gone
        store.put_if("rules.md", b"x", '"abc"')
    assert _code(e) == "CONTEXT_CHANGED_SINCE_PULL"


def test_put_if_conflict_409_is_changed_since_pull():
    class Conflict(FakeS3):
        def put_object(self, **kw: Any) -> dict[str, Any]:
            raise _client_error("ConditionalRequestConflict", 409, "PutObject")
    with pytest.raises(tool.ContextError) as e:
        tool.Store(Conflict()).put_if("status.md", b"x", None)
    assert _code(e) == "CONTEXT_CHANGED_SINCE_PULL"


def test_add_to_index_retries_after_race():
    s3 = FakeS3()
    store, other = tool.Store(s3), tool.Store(s3)
    assert tool.add_to_index(store, {"entries/2026/12/a.md": '"1"'}, sleep=_no_sleep) == 1
    s3.before_put[INDEX] = lambda: tool.add_to_index(other, {"entries/2026/12/b.md": '"2"'}, sleep=_no_sleep)
    assert tool.add_to_index(store, {"entries/2026/12/c.md": '"3"'}, sleep=_no_sleep) == 3
    assert s3.index() == {"version": 3, "objects": {"entries/2026/12/a.md": '"1"', "entries/2026/12/b.md": '"2"',
                                                    "entries/2026/12/c.md": '"3"'}}


def test_add_to_index_gives_up_after_five():
    s3 = FakeS3()
    store = tool.Store(s3)
    s3.fail_puts[INDEX] = 4
    assert tool.add_to_index(store, {"entries/2026/12/a.md": '"1"'}, sleep=_no_sleep) == 1   # 5th try wins
    s3.fail_puts[INDEX] = 5
    with pytest.raises(tool.ContextError) as e:
        tool.add_to_index(store, {"entries/2026/12/b.md": '"2"'}, sleep=_no_sleep)
    assert _code(e) == "CONTEXT_INDEX_BUSY"
    assert s3.index()["objects"] == {"entries/2026/12/a.md": '"1"'}


class NoListS3(FakeS3):
    """Our IAM user has no s3:ListBucket: S3 answers a missing key with 403 AccessDenied, not 404."""

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if Key not in self.objects:
            raise _client_error("AccessDenied", 403, "GetObject")
        return super().get_object(Bucket=Bucket, Key=Key)


def test_denied_read_counts_as_missing_without_list_permission():
    s3 = NoListS3()
    store = tool.Store(s3, denied_is_missing=True)
    assert store.get("index.json") is None
    store.put_new("entries/2026/12/a.md", b"x")
    assert store.get("entries/2026/12/a.md")[0] == b"x"
    with pytest.raises(tool.ContextError) as e:                 # an existing key is still never replaced
        store.put_if("entries/2026/12/a.md", b"y", None)
    assert _code(e) == "CONTEXT_CHANGED_SINCE_PULL"


def test_denied_read_is_an_error_by_default():
    with pytest.raises(tool.ContextError) as e:
        tool.Store(NoListS3()).get("index.json")
    assert _code(e) == "CONTEXT_S3_FAILED"


def test_cli_store_treats_denied_as_missing(monkeypatch):
    class Session:
        def __init__(self, **_: Any) -> None: ...
        def client(self, *a: Any, **k: Any) -> NoListS3: return NoListS3()
    monkeypatch.setattr("boto3.session.Session", Session)
    assert tool._store("p").denied_is_missing is True


def test_s3_fault_is_context_s3_failed():
    with pytest.raises(tool.ContextError) as e:
        tool.Store(OfflineS3()).get("index.json")
    assert _code(e) == "CONTEXT_S3_FAILED" and isinstance(e.value.__cause__, EndpointConnectionError)

    class Denied(FakeS3):
        def put_object(self, **kw: Any) -> dict[str, Any]:
            raise _client_error("AccessDenied", 403, "PutObject")
    with pytest.raises(tool.ContextError) as e:
        tool.Store(Denied()).put_new("entries/2026/12/a.md", b"x")
    assert _code(e) == "CONTEXT_S3_FAILED" and isinstance(e.value.__cause__, ClientError)


# ---------- Task 3: pull, push-entry, push (summary), push-local, status ----------

def _state(local: Path) -> dict[str, Any]:
    return json.loads((local / tool.STATE).read_text(encoding="utf-8"))


def test_pull_downloads_new_and_reports_others_first(tmp_path: Path):
    s3 = FakeS3()
    store, mine, theirs = tool.Store(s3), tmp_path / "mine", tmp_path / "theirs"
    own = tool.push_entry(store, theirs, "akhil", "decision", "documents", "early", "# Mine\nfrom the other laptop",
                          now=datetime(2026, 12, 29, 9, 0))
    other = tool.push_entry(store, theirs, "sam", "finding", "stage3", "late", "# Theirs\nsynthetic finding", now=NOW)
    (theirs / "status.md").write_bytes(b"# Status\nall green\n")
    tool.push_summary(store, theirs, "sam", "status.md", now=NOW)
    report = tool.pull(store, mine, "akhil")
    assert report.new_entries == [other, own]
    assert report.changed == ["status.md"]
    assert report.version == 3                                   # summary + its history copy: one index save
    assert (mine / other).read_bytes() == (theirs / other).read_bytes()
    assert (mine / "status.md").read_text(encoding="utf-8") == "# Status\nall green\n"
    assert (mine / "history" / "status" / "2026-12-29T101500_sam.md").is_file()
    assert _state(mine)["pulled_version"] == 3


def test_pull_twice_reports_nothing_new(tmp_path: Path):
    store = tool.Store(FakeS3())
    tool.push_entry(store, tmp_path / "b", "sam", "status", "pm", "one", "synthetic", now=NOW)
    first = tool.pull(store, tmp_path / "a", "akhil")
    again = tool.pull(store, tmp_path / "a", "akhil")
    assert len(first.new_entries) == 1
    assert (again.new_entries, again.changed, again.version) == ([], [], first.version)


def test_pull_empty_bucket_is_version_zero(tmp_path: Path):
    report = tool.pull(tool.Store(FakeS3()), tmp_path / "a", "akhil")
    assert (report.new_entries, report.changed, report.version) == ([], [], 0)


def test_pull_with_no_index_says_so(tmp_path: Path):
    report = tool.pull(tool.Store(FakeS3()), tmp_path / "a", "akhil")
    (line,) = tool._pull_lines(report, tmp_path / "a")
    assert "no shared index in S3 yet (or no read access)" in line and "up to date" not in line


def test_pull_keeps_local_edit_and_saves_remote_copy(tmp_path: Path):
    store, a, b = tool.Store(FakeS3()), tmp_path / "a", tmp_path / "b"
    (b / "status.md").parent.mkdir(parents=True)
    (b / "status.md").write_bytes(b"v1\n")
    tool.push_summary(store, b, "sam", "status.md", now=NOW)
    tool.pull(store, a, "akhil")
    (a / "status.md").write_bytes(b"v1 plus my edit\n")
    (b / "status.md").write_bytes(b"v2 from sam\n")
    tool.push_summary(store, b, "sam", "status.md", now=datetime(2026, 12, 29, 11, 0))
    report = tool.pull(store, a, "akhil")
    assert report.conflicts == ["status.md"]
    assert (a / "status.md").read_text(encoding="utf-8") == "v1 plus my edit\n"
    assert (a / "status.md.remote").read_text(encoding="utf-8") == "v2 from sam\n"
    with pytest.raises(tool.ContextError) as e:                  # merge first
        tool.push_summary(store, a, "akhil", "status.md", now=datetime(2026, 12, 29, 12, 0))
    assert _code(e) == "CONTEXT_MERGE_PENDING"
    (a / "status.md").write_bytes(b"v2 from sam\nplus my edit\n")
    (a / "status.md.remote").unlink()
    tool.push_summary(store, a, "akhil", "status.md", now=datetime(2026, 12, 29, 12, 0))
    assert store.get("status.md")[0] == b"v2 from sam\nplus my edit\n"


def test_pull_skips_keys_outside_the_layout(tmp_path: Path):
    s3 = FakeS3()
    store = tool.Store(s3)
    store.put_new("../escape.md", b"x")
    tool.add_to_index(store, {"../escape.md": s3.objects[tool.PREFIX + "../escape.md"][1]})
    report = tool.pull(store, tmp_path / "a", "akhil")
    assert report.skipped == ["../escape.md"]
    assert not (tmp_path / "escape.md").exists()


def test_push_entry_writes_and_indexes(tmp_path: Path):
    s3 = FakeS3()
    key = tool.push_entry(tool.Store(s3), tmp_path, "akhil", "decision", "documents", "bucket-names",
                          "Identity Name = bucket name.", links=["sheet B7"], now=NOW)
    assert key == "entries/2026/12/2026-12-29T101500_akhil_bucket-names.md"
    body, etag = s3.objects[tool.PREFIX + key]
    assert (tmp_path / key).read_bytes() == body
    assert b"type: decision" in body and b"Identity Name = bucket name." in body
    assert s3.index() == {"version": 1, "objects": {key: etag}}
    state = _state(tmp_path)
    assert state["etags"][key] == etag and state["pushed_version"] == 1 and state["unindexed"] == []


def test_push_entry_guard_blocks_upload(tmp_path: Path):
    s3 = FakeS3()
    with pytest.raises(tool.ContextError) as e:
        tool.push_entry(tool.Store(s3), tmp_path, "akhil", "finding", "pm", "ids", "charts 100001 100002 100003", now=NOW)
    assert _code(e) == "CONTEXT_PHI_IDS"
    assert s3.objects == {}
    assert not (tmp_path / "entries").exists()


def test_push_entry_index_failure_queues_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(tool.time, "sleep", _no_sleep)
    s3 = FakeS3()
    store = tool.Store(s3)
    s3.fail_puts[INDEX] = tool.INDEX_TRIES
    first = tool.push_entry(store, tmp_path, "akhil", "status", "pm", "one", "synthetic one", now=NOW)
    assert tool.PREFIX + first in s3.objects and INDEX not in s3.objects
    assert _state(tmp_path)["unindexed"] == [first]
    second = tool.push_entry(store, tmp_path, "akhil", "status", "pm", "two", "synthetic two", now=NOW)
    assert set(s3.index()["objects"]) == {first, second}
    assert _state(tmp_path)["unindexed"] == []


def test_push_summary_guarded_and_history_copy(tmp_path: Path):
    s3 = FakeS3()
    store = tool.Store(s3)
    (tmp_path / "rules.md").write_bytes(b"# Rules\nno PHI\n")
    assert tool.push_summary(store, tmp_path, "akhil", "rules.md", now=NOW) == "rules.md"
    history = "history/rules/2026-12-29T101500_akhil.md"
    assert s3.objects[tool.PREFIX + "rules.md"][0] == s3.objects[tool.PREFIX + history][0] == b"# Rules\nno PHI\n"
    assert set(s3.index()["objects"]) == {"rules.md", history}
    assert (tmp_path / history).is_file()
    before = dict(s3.objects)
    (tmp_path / "rules.md").write_bytes(b"# Rules\npwd = letmein\n")
    with pytest.raises(tool.ContextError) as e:
        tool.push_summary(store, tmp_path, "akhil", "rules.md", now=datetime(2026, 12, 29, 11, 0))
    assert _code(e) == "CONTEXT_SECRET"
    assert s3.objects == before
    with pytest.raises(tool.ContextError) as e:
        tool.push_summary(store, tmp_path, "akhil", "notes.md", now=NOW)
    assert _code(e) == "CONTEXT_BAD_FIELD"


def test_push_summary_stale_writes_nothing(tmp_path: Path):
    s3 = FakeS3()
    store, a, b = tool.Store(s3), tmp_path / "a", tmp_path / "b"
    b.mkdir()
    (b / "status.md").write_bytes(b"v1\n")
    tool.push_summary(store, b, "sam", "status.md", now=NOW)
    tool.pull(store, a, "akhil")
    (b / "status.md").write_bytes(b"v2\n")
    tool.push_summary(store, b, "sam", "status.md", now=datetime(2026, 12, 29, 11, 0))
    (a / "status.md").write_bytes(b"v1 and mine\n")
    before = dict(s3.objects)
    with pytest.raises(tool.ContextError) as e:
        tool.push_summary(store, a, "akhil", "status.md", now=datetime(2026, 12, 29, 12, 0))
    assert _code(e) == "CONTEXT_CHANGED_SINCE_PULL"
    assert s3.objects == before                                  # no summary, no history copy, no index change
    assert (a / "status.md").read_text(encoding="utf-8") == "v1 and mine\n"


def _stamp_key(s3: FakeS3, summary: str) -> str:
    (name,) = [k.rsplit("/", 1)[1] for k in s3.objects if k.startswith(f"{tool.PREFIX}history/{summary}/")]
    return name


def test_push_local_seeds_once(tmp_path: Path):
    s3 = FakeS3()
    store = tool.Store(s3)
    key = tool.entry_key(NOW, "akhil", "seeded")
    (tmp_path / key).parent.mkdir(parents=True)
    (tmp_path / key).write_bytes(tool.entry_text("finding", "akhil", NOW, "general", "synthetic", []).encode())
    (tmp_path / "open-items.md").write_bytes(b"# Open items\n")
    assert tool.push_local(store, tmp_path, "akhil") == [key, "open-items.md"]
    assert set(s3.index()["objects"]) == {key, "open-items.md", "history/open-items/" + _stamp_key(s3, "open-items")}
    assert tool.push_local(store, tmp_path, "akhil") == []


def test_push_local_guard_blocks_bad_seed(tmp_path: Path):
    s3 = FakeS3()
    key = tool.entry_key(NOW, "akhil", "bad")
    (tmp_path / key).parent.mkdir(parents=True)
    (tmp_path / key).write_bytes(b"DOB: 01/02/1980\n")
    with pytest.raises(tool.ContextError) as e:
        tool.push_local(tool.Store(s3), tmp_path, "akhil")
    assert _code(e) == "CONTEXT_PHI_DOB"
    assert s3.objects == {}


def test_status_lists_unpushed_edits(tmp_path: Path):
    store = tool.Store(FakeS3())
    (tmp_path / "status.md").write_bytes(b"v1\n")
    (tmp_path / "rules.md").write_bytes(b"r1\n")
    tool.push_summary(store, tmp_path, "akhil", "status.md", now=NOW)
    tool.push_summary(store, tmp_path, "akhil", "rules.md", now=NOW)
    pushed = tool.push_entry(store, tmp_path, "akhil", "status", "pm", "pushed", "synthetic", now=NOW)
    assert tool.status(tmp_path) == []
    (tmp_path / "status.md").write_bytes(b"v1 edited\n")
    loose = tool.entry_key(NOW, "akhil", "loose")
    (tmp_path / loose).write_bytes(b"synthetic\n")
    (tmp_path / "open-items.md").write_bytes(b"new\n")
    assert tool.status(tmp_path) == [loose, "open-items.md", "status.md"]
    assert pushed not in tool.status(tmp_path)


def test_cli_pull_offline_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    from botocore.exceptions import ProfileNotFound
    local = tmp_path / "ctx"
    monkeypatch.setattr(tool, "_store", lambda profile: tool.Store(OfflineS3()))
    assert tool.main(["pull", "--local", str(local), "--person", "akhil"]) == 0
    assert "context: pull skipped (CONTEXT_S3_FAILED) - working from the local copy" in capsys.readouterr().out
    assert not local.exists()

    def missing(profile: str) -> tool.Store:
        raise ProfileNotFound(profile=profile)
    monkeypatch.setattr(tool, "_store", missing)
    assert tool.main(["pull", "--local", str(local)]) == 0
    assert "pull skipped (ProfileNotFound)" in capsys.readouterr().out


def test_cli_push_without_person(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    monkeypatch.delenv(tool.PERSON_ENV, raising=False)
    monkeypatch.setattr(tool, "_store", lambda profile: pytest.fail("no S3 call without a person"))
    argv = ["push-entry", "--local", str(tmp_path), "--type", "decision", "--stream", "pm", "--slug", "x", "--text", "y"]
    assert tool.main(argv) == 2
    assert "ERROR CONTEXT_NO_PERSON:" in capsys.readouterr().err


def test_cli_push_entry_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    s3 = FakeS3()
    monkeypatch.setenv(tool.PERSON_ENV, "akhil")
    monkeypatch.setattr(tool, "_store", lambda profile: tool.Store(s3))
    note = tmp_path / "note.md"
    note.write_bytes(b"synthetic decision text\n")
    argv = ["push-entry", "--local", str(tmp_path / "ctx"), "--type", "decision", "--stream", "pm", "--slug", "x",
            "--file", str(note)]
    assert tool.main(argv) == 0
    assert "pushed entries/" in capsys.readouterr().out
    assert tool.main(["status", "--local", str(tmp_path / "ctx")]) == 0
    assert "nothing to push" in capsys.readouterr().out


def test_local_version_follows_pushes_and_pulls(tmp_path: Path):
    store = tool.Store(FakeS3())
    assert tool.local_version(tmp_path / "a") == 0
    tool.push_entry(store, tmp_path / "a", "akhil", "status", "pm", "one", "synthetic", now=NOW)
    tool.push_entry(store, tmp_path / "a", "akhil", "status", "pm", "two", "synthetic", now=NOW)
    assert tool.local_version(tmp_path / "a") == 2
    tool.pull(store, tmp_path / "b", "praveen")
    assert tool.local_version(tmp_path / "b") == 2


def test_cli_shows_context_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    monkeypatch.setenv(tool.PERSON_ENV, "akhil")
    monkeypatch.setattr(tool, "_store", lambda profile: tool.Store(FakeS3()))
    ctx = str(tmp_path / "ctx")
    assert tool.main(["push-entry", "--local", ctx, "--type", "status", "--stream", "pm", "--slug", "x", "--text", "y"]) == 0
    assert "context: now v1" in capsys.readouterr().out
    assert tool.main(["status", "--local", ctx]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "context: local copy at v1"


# ---------- Task 4: init + templates ----------

def _init(tmp_path: Path, confirm: Callable[[str], bool] = lambda text: True) -> list[Path]:
    return tool.init(tmp_path / "App", "akhil", tmp_path / "start", confirm)


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_init_writes_block_hook_and_commands(tmp_path: Path):
    shown: list[str] = []
    written = _init(tmp_path, lambda text: shown.append(text) or True)
    start = tmp_path / "start"
    assert sorted(p.relative_to(start).as_posix() for p in written) == [
        ".claude/commands/context-sync.md", ".claude/commands/context-update.md", ".claude/settings.json", "CLAUDE.md"]
    claude = (start / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude.count(tool.BLOCK_START) == claude.count(tool.BLOCK_END) == 1
    assert "akhil" in claude and str(tmp_path / "_context") in claude and "{{" not in claude
    command = (f"powershell -NoProfile -Command \"Set-Location '{tmp_path / 'App'}'; "
               "py -m oregon_sync.tools.context_tool pull --person akhil\"")
    settings = json.loads((start / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings == {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}
    sync = (start / ".claude" / "commands" / "context-sync.md").read_text(encoding="utf-8")
    update = (start / ".claude" / "commands" / "context-update.md").read_text(encoding="utf-8")
    assert "pull" in sync and "PEND" in sync and "conflict" in sync.lower()
    assert "push-entry" in update and "confirm" in update.lower() and "{{" not in sync + update
    assert len(shown) == 1 and command in shown[0] and "CLAUDE.md" in shown[0]


def test_init_twice_is_unchanged(tmp_path: Path):
    _init(tmp_path)
    before = _files(tmp_path / "start")
    calls: list[str] = []
    assert _init(tmp_path, lambda text: calls.append(text) or True) == []
    assert calls == [] and _files(tmp_path / "start") == before


def test_init_keeps_existing_content(tmp_path: Path):
    start = tmp_path / "start"
    (start / ".claude").mkdir(parents=True)
    (start / "CLAUDE.md").write_bytes(b"# My own notes\nkeep me\n")
    other_hook = {"hooks": [{"type": "command", "command": "echo hello"}]}
    (start / ".claude" / "settings.json").write_text(json.dumps(
        {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"SessionStart": [other_hook], "Stop": []}}), encoding="utf-8")
    _init(tmp_path)
    claude = (start / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude.startswith("# My own notes\nkeep me\n") and tool.BLOCK_START in claude
    settings = json.loads((start / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["permissions"] == {"allow": ["Bash(ls)"]} and settings["hooks"]["Stop"] == []
    assert settings["hooks"]["SessionStart"][0] == other_hook and len(settings["hooks"]["SessionStart"]) == 2
    old_block = claude[claude.index(tool.BLOCK_START):claude.index(tool.BLOCK_END)]
    (start / "CLAUDE.md").write_text(claude.replace(old_block, tool.BLOCK_START + "\nstale text\n") + "after\n",
                                     encoding="utf-8")
    _init(tmp_path)                                              # the marked block is replaced, nothing else
    claude = (start / "CLAUDE.md").read_text(encoding="utf-8")
    assert "stale text" not in claude and claude.count(tool.BLOCK_START) == 1 and claude.endswith("after\n")
    assert claude.startswith("# My own notes\nkeep me\n")


def test_init_declined_writes_nothing(tmp_path: Path):
    assert _init(tmp_path, lambda text: False) == []
    assert not (tmp_path / "start").exists()


def test_init_refuses_unreadable_settings(tmp_path: Path):
    start = tmp_path / "start"
    (start / ".claude").mkdir(parents=True)
    (start / ".claude" / "settings.json").write_bytes(b"{not json")
    with pytest.raises(tool.ContextError) as e:
        _init(tmp_path)
    assert _code(e) == "CONTEXT_BAD_SETTINGS"
    assert (start / ".claude" / "settings.json").read_bytes() == b"{not json" and not (start / "CLAUDE.md").exists()


# ---------- Task 5: seed ----------

def _note(folder: Path, name: str, text: str, when: datetime) -> Path:
    import os
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(text.encode("utf-8"))
    os.utime(path, (when.timestamp(), when.timestamp()))
    return path


def test_seed_one_entry_per_note(tmp_path: Path):
    memory, local = tmp_path / "memory", tmp_path / "ctx"
    _note(memory, "MEMORY.md", "- index line\n", NOW)
    _note(memory, "bucket-names.md", "---\nname: bucket\n---\nIdentity Name = bucket name.\n", datetime(2026, 12, 28, 9, 30))
    _note(memory, "Go_Live Date.md", "Go-live 01/19/2027.\n", datetime(2026, 12, 20, 8, 0))
    report = tool.seed(memory, local, "akhil")
    first = local / "entries/2026/12/2026-12-28T093000_akhil_bucket-names.md"
    second = local / "entries/2026/12/2026-12-20T080000_akhil_go-live-date.md"
    assert report.written == [first, second, local / "README.md"]
    assert report.refused == []
    text = first.read_text(encoding="utf-8")
    assert text.startswith("---\ntype: finding\nperson: akhil\ntime: 2026-12-28T09:30:00\nstream: general\n")
    assert text.endswith("Identity Name = bucket name.\n")
    readme = (local / "README.md").read_text(encoding="utf-8")
    assert "/context-sync" in readme and "Pull and sync" in readme and "{{" not in readme and "description:" not in readme
    assert tool.status(local) == sorted(p.relative_to(local).as_posix() for p in report.written)
    again = tool.seed(memory, local, "akhil")                    # nothing rewritten
    assert again.written == [] and again.refused == []


def test_seed_skips_guarded_note(tmp_path: Path):
    memory, local = tmp_path / "memory", tmp_path / "ctx"
    _note(memory, "ok-note.md", "plain synthetic fact\n", NOW)
    _note(memory, "bad-note.md", "box login\npassword: synthetic\n", NOW)
    report = tool.seed(memory, local, "akhil")
    assert report.refused == [("bad-note.md", "CONTEXT_SECRET")]
    assert [p.name for p in report.written] == ["2026-12-29T101500_akhil_ok-note.md", "README.md"]
    assert not list(local.rglob("*bad-note*"))


def test_corrupt_state_is_typed_and_pull_still_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         capsys: pytest.CaptureFixture):
    (tmp_path / tool.STATE).write_bytes(b"{broken")
    with pytest.raises(tool.ContextError) as e:
        tool.status(tmp_path)
    assert _code(e) == "CONTEXT_BAD_STATE"
    monkeypatch.setattr(tool, "_store", lambda profile: tool.Store(FakeS3()))
    assert tool.main(["pull", "--local", str(tmp_path)]) == 0
    assert "pull skipped (CONTEXT_BAD_STATE)" in capsys.readouterr().out
    assert (tmp_path / tool.STATE).read_bytes() == b"{broken"
