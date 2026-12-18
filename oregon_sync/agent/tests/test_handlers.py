"""Unit tests for oregon_sync/agent/handlers.py. The PM and EHR sources and the uploader are fakes; the document drop is a
temporary folder with a synthetic manifest (TESTPATIENT, DOB 01/15/1970). Nothing touches a database or AWS.
   py -m pytest oregon_sync/agent/tests/test_handlers.py -q"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
from contextlib import contextmanager
from datetime import datetime, time
from pathlib import Path

import pytest

from oregon_sync.agent import handlers as h
from oregon_sync.agent.loop import TransientFailure
from oregon_sync.agent.sources import ehr as ehr_source
from oregon_sync.agent.sources.attachments import COLUMNS
from oregon_sync.agent.sources.ehr import RUNNER_SEGMENTS, EhrSourceError
from oregon_sync.agent.sources.pm import PM_REFERENCE, PM_TABLES, PatientRef, PmSourceError
from oregon_sync.agent.uploader import UploadError
from oregon_sync.common import agent_release as ar
from oregon_sync.common import keys
from oregon_sync.common.protocol import KINDS, MAX_BODY_BYTES, Command, Item, Result, decode_result, encode

CLIENT, RUN = "acme", "run1"
IN_WINDOW = datetime(2026, 11, 23, 20, 0)
OUT_OF_WINDOW = datetime(2026, 11, 23, 12, 0)
WATERMARK = "2026-11-23T14:05:09"
PHI = ("TESTPATIENT", "01/15/1970")


def _gz(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(text.encode("utf-8"), mtime=0))


class FakeUploader:
    """Records (file exists at upload time, key, sha256) and checks the hash; can fail chosen keys."""

    def __init__(self):
        self.calls: list[tuple[bool, str, str]] = []
        self.files: dict[str, bytes] = {}
        self.fail: dict[str, Exception] = {}

    def put(self, path: Path, key: str, sha256_hex: str, ref: str = "") -> None:
        exists = path.exists()
        self.calls.append((exists, key, sha256_hex))
        for suffix, exc in self.fail.items():
            if key.endswith(suffix):
                raise exc
        data = path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == sha256_hex
        self.files[key] = data

    def uploaded_keys(self) -> list[str]:
        return [key for _, key, _ in self.calls]


class FakePm:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.calls: list[str] = []
        self.dirs: list[Path] = []

    def _write(self, out_dir: Path, names: tuple[str, ...], suffix: str) -> dict[str, int]:
        self.dirs.append(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        counts = {}
        for n, table in enumerate(names, start=1):
            _gz(out_dir / f"{table}{suffix}", "Id\n" + "".join(f"{i}\n" for i in range(n)))
            counts[table] = n
            if self.error is not None and n == 2:
                raise self.error
        return counts

    def assert_read_only(self) -> None:
        self.calls.append("assert_read_only")
        if self.error is not None:
            raise self.error

    def list_patients(self) -> list[PatientRef]:
        self.calls.append("list_patients")
        return [PatientRef(1, "TP-1001", True), PatientRef(2, None, False), PatientRef(3, "TP-1003", True)]

    def snapshot(self, out_dir: Path) -> dict[str, int]:
        self.calls.append("snapshot")
        return self._write(out_dir, PM_TABLES, ".snapshot.csv.gz")

    def extract(self, patient_ids, out_dir: Path) -> dict[str, int]:
        self.calls.append(f"extract:{len(patient_ids)}")
        return self._write(out_dir, PM_TABLES, ".csv.gz")

    def extract_reference(self, out_dir: Path) -> dict[str, int]:
        self.calls.append("extract_reference")
        return self._write(out_dir, PM_REFERENCE + ("_columns",), ".csv.gz")


class FakeEhr:
    def __init__(self, changed: list[str] | None = None, error: Exception | None = None):
        self.changed = changed or []
        self.error = error
        self.calls: list[str] = []
        self.limit_calls: list[str] = []

    @contextmanager
    def limits(self, call_timeout_ms: int, max_attempts: int, total_s: float):
        self.limit_calls.append(f"{call_timeout_ms}:{max_attempts}:{total_s}")
        yield self

    def server_time(self) -> str:
        self.calls.append("server_time")
        if self.error is not None:
            raise self.error
        return WATERMARK

    def changed_patients(self, since: str) -> list[str]:
        self.calls.append(f"changed_patients:{since}")
        return self.changed

    def extract(self, pm_patient_ids, out_dir: Path, segments=RUNNER_SEGMENTS) -> dict[str, int]:
        self.calls.append(f"extract:{','.join(segments)}")
        assert not out_dir.exists()
        out_dir.mkdir(parents=True)
        counts = {}
        for n, seg in enumerate(segments, start=1):
            _gz(out_dir / f"EHR_{seg}_query.csv.gz", "a\n" * n)
            counts[f"EHR_{seg}_query"] = n
        if self.error is not None:
            raise self.error
        return counts


def _ctx(tmp_path: Path, now: datetime = IN_WINDOW, pm=None, ehr=None, uploader=None, drop: Path | None = None):
    return h.AgentContext(
        client=CLIENT, pm=pm or FakePm(), ehr=ehr or FakeEhr(), attachments_root=drop,
        manifest_file=drop / "metadata.csv" if drop else None, uploader=uploader or FakeUploader(),
        work_dir=tmp_path / "work", window=(time(19), time(6)), now=lambda: now)


def _run(kind: str, ctx, command_id: str = "c1", **params):
    result = h.REGISTRY[kind](Command(command_id, RUN, kind, params, "2026-11-23T00:00:00Z"), ctx)
    body = encode(result)  # every result must be a valid protocol message
    assert not [p for p in PHI if p in body]
    assert decode_result(body) == result
    return result


def test_registry_covers_every_kind():
    assert set(h.REGISTRY) == set(KINDS)


@pytest.mark.parametrize("now, expected", [
    (time(19, 0), True), (time(23, 59), True), (time(0, 0), True), (time(5, 59), True), (time(6, 0), False),
    (time(12, 0), False), (time(18, 59), False),
])
def test_in_window_spans_midnight(now, expected):
    assert h.in_window(now, (time(19), time(6))) is expected


@pytest.mark.parametrize("now, expected", [(time(8, 0), True), (time(16, 59), True), (time(17, 0), False), (time(7, 0), False)])
def test_in_window_same_day(now, expected):
    assert h.in_window(now, (time(8), time(17))) is expected


def test_ping_reports_version_and_free_space(tmp_path):
    result = _run("ping", _ctx(tmp_path))
    assert result.status == "ok" and result.data["agent_version"] == h.AGENT_VERSION and result.counts["free_gb"] >= 0
    assert ar.is_release_version(result.data["agent_version"]) and "agent_version" not in result.counts   # counts: ints
    assert not (tmp_path / "work" / "c1").exists()


def test_ping_health_fields(tmp_path):
    ctx = _ctx(tmp_path, now=IN_WINDOW)
    ctx.started = datetime(2026, 11, 23, 18, 30)
    result = _run("ping", ctx)
    assert result.counts["uptime_min"] == 90 and result.counts["in_window"] == 1 and result.counts["pack_key"] == 0
    assert "ehr_ok" not in result.counts and result.status == "ok"      # databases are not touched by a plain ping


def test_ping_deep_checks_both_databases(tmp_path):
    pm, ehr = FakePm(), FakeEhr()
    ctx = _ctx(tmp_path, pm=pm, ehr=ehr)
    ctx.packs = object()
    result = _run("ping", ctx, deep=True)
    assert result.status == "ok" and result.counts["ehr_ok"] == 1 and result.counts["pm_ok"] == 1
    assert result.counts["pack_key"] == 1 and pm.calls == ["assert_read_only"] and ehr.calls == ["server_time"]


def test_ping_deep_reports_a_failing_database_as_partial_with_a_code(tmp_path):
    ctx = _ctx(tmp_path, pm=FakePm(error=PermissionError("PM_WRITE_PERMISSION")),
               ehr=FakeEhr(error=EhrSourceError("EHR_SERVER_TIME_FAILED", "server_time", "ExtractError")))
    result = _run("ping", ctx, deep=True)
    assert result.status == "partial" and result.counts["ehr_ok"] == 0 and result.counts["pm_ok"] == 0
    assert result.data == {"agent_version": h.AGENT_VERSION, "ehr_error": "EHR_SERVER_TIME_FAILED", "pm_error": "PermissionError"}


def test_ping_bad_params(tmp_path):
    assert _run("ping", _ctx(tmp_path), deep="yes").error_code == "BAD_PARAMS"
    assert _run("ping", _ctx(tmp_path), other=1).error_code == "BAD_PARAMS"


def test_list_patients_uploads_control_file(tmp_path):
    uploader = FakeUploader()
    result = _run("list_patients", _ctx(tmp_path, uploader=uploader))
    key = keys.part_key(CLIENT, RUN, "run", "control", "patients.csv.gz")
    assert result.status == "ok" and result.counts == {"patients": 3, "included": 2}
    assert [a.s3_key for a in result.artifacts] == [key] and result.artifacts[0].rows == 3
    rows = list(csv.reader(io.StringIO(gzip.decompress(uploader.files[key]).decode("utf-8"))))
    assert rows == [["patient_profile_id", "patient_id", "included"], ["1", "TP-1001", "1"], ["2", "", "0"],
                    ["3", "TP-1003", "1"]]


def test_snapshot_pm_one_artifact_per_table(tmp_path):
    uploader = FakeUploader()
    result = _run("snapshot_pm", _ctx(tmp_path, uploader=uploader))
    assert uploader.uploaded_keys() == [keys.snapshot_key(CLIENT, RUN, t) for t in PM_TABLES]
    assert result.counts == {t: n for n, t in enumerate(PM_TABLES, start=1)}
    assert all(exists for exists, _, _ in uploader.calls)


def test_snapshot_ehr_mark_returns_watermark(tmp_path):
    result = _run("snapshot_ehr_mark", _ctx(tmp_path))
    assert result.status == "ok" and result.data == {"ehr_watermark": WATERMARK}


def test_changed_ehr_small_list_inline_watermark_read_first(tmp_path):
    ehr = FakeEhr(changed=["TP-1001", "TP-1002"])
    result = _run("changed_ehr", _ctx(tmp_path, ehr=ehr), since="2026-11-22T19:00:00")
    assert ehr.calls == ["server_time", "changed_patients:2026-11-22T19:00:00"]
    assert result.data == {"pm_patient_ids": ["TP-1001", "TP-1002"], "ehr_watermark": WATERMARK}
    assert result.counts == {"pm_patient_ids": 2} and result.artifacts == ()


def test_changed_ehr_large_list_goes_to_artifact(tmp_path):
    ids = [f"TP-{i:05d}" for i in range(5001)]
    uploader = FakeUploader()
    result = _run("changed_ehr", _ctx(tmp_path, ehr=FakeEhr(changed=ids), uploader=uploader), since="2026-11-22T19:00:00")
    key = keys.part_key(CLIENT, RUN, "run", "control", "changed_ehr_ids.csv.gz")
    assert result.data == {"ehr_watermark": WATERMARK, "pm_patient_ids_artifact": True}
    assert result.counts == {"pm_patient_ids": 5001}
    assert [(a.s3_key, a.rows) for a in result.artifacts] == [(key, 5001)]
    assert uploader.calls[0][0] is True
    lines = gzip.decompress(uploader.files[key]).decode("utf-8").splitlines()
    assert lines[0] == "pm_patient_id" and lines[1:] == ids


@pytest.mark.parametrize("params", [{}, {"since": "yesterday"}, {"since": 5}, {"since": "2026-11-22T19:00:00", "x": 1}])
def test_changed_ehr_bad_params(tmp_path, params):
    ehr = FakeEhr()
    result = _run("changed_ehr", _ctx(tmp_path, ehr=ehr), **params)
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS") and ehr.calls == []


def test_extract_pm_uploads_one_artifact_per_table(tmp_path):
    uploader = FakeUploader()
    result = _run("extract_pm", _ctx(tmp_path, uploader=uploader), batch_id="b0001", patient_profile_ids=[3, 1, 2])
    expected = [keys.part_key(CLIENT, RUN, "b0001", "pm", f"{t}.csv.gz") for t in PM_TABLES]
    assert uploader.uploaded_keys() == expected and [a.s3_key for a in result.artifacts] == expected
    assert all(exists for exists, _, _ in uploader.calls)
    assert [a.sha256 for a in result.artifacts] == [sha for _, _, sha in uploader.calls]
    assert result.status == "ok" and result.counts == {t: n for n, t in enumerate(PM_TABLES, start=1)}
    assert not (tmp_path / "work" / "c1").exists()


def test_extract_pm_reference_tables_on_request(tmp_path):
    uploader, pm = FakeUploader(), FakePm()
    result = _run("extract_pm", _ctx(tmp_path, pm=pm, uploader=uploader), batch_id="b0001", patient_profile_ids=[1],
                  include_reference=True)
    refs = [keys.part_key(CLIENT, RUN, "b0001", "pm", f"ref_{t}.csv.gz") for t in PM_REFERENCE]
    schema = keys.part_key(CLIENT, RUN, "b0001", "pm", "ref__columns.csv.gz")  # the source schema of the shipped tables
    assert uploader.uploaded_keys()[len(PM_TABLES):] == [*refs, schema] and pm.calls == ["extract:1", "extract_reference"]
    assert result.counts["ref_DoctorFacility"] == 1 and result.counts["ref__columns"] == len(PM_REFERENCE) + 1
    assert len(result.artifacts) == len(PM_TABLES) + len(PM_REFERENCE) + 1


@pytest.mark.parametrize("params", [
    {"patient_profile_ids": [1]}, {"batch_id": "b1"}, {"batch_id": "b 1", "patient_profile_ids": [1]},
    {"batch_id": "b1", "patient_profile_ids": []}, {"batch_id": "b1", "patient_profile_ids": [True]},
    {"batch_id": "b1", "patient_profile_ids": ["1"]}, {"batch_id": "b1", "patient_profile_ids": list(range(501))},
    {"batch_id": "b1", "patient_profile_ids": [1], "include_reference": "yes"},
    {"batch_id": "b1", "patient_profile_ids": [1], "phase": 1}, {"batch_id": "b1", "patient_profile_ids": [1], "other": 1},
    {"batch_id": "..", "patient_profile_ids": [1]},
])
def test_extract_pm_bad_params_reads_nothing(tmp_path, params):
    pm = FakePm()
    result = _run("extract_pm", _ctx(tmp_path, pm=pm), **params)
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS") and pm.calls == []


def test_bad_command_id_is_bad_params(tmp_path):
    result = _run("ping", _ctx(tmp_path), command_id="..\\escape")
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS")
    assert not (tmp_path / "escape").exists()


def test_extract_ehr_artifacts_per_file(tmp_path):
    uploader, ehr = FakeUploader(), FakeEhr()
    result = _run("extract_ehr", _ctx(tmp_path, ehr=ehr, uploader=uploader), batch_id="b0001",
                  pm_patient_ids=["TP-1001", "TP-1002"], segments=["S01", "S09"])
    assert ehr.calls == ["extract:S01,S09"]
    expected = [keys.part_key(CLIENT, RUN, "b0001", "ehr", f"EHR_{s}_query.csv.gz") for s in ("S01", "S09")]
    assert uploader.uploaded_keys() == expected
    assert result.counts == {"EHR_S01_query": 1, "EHR_S09_query": 2} and result.status == "ok"


def test_extract_ehr_defaults_to_runner_segments(tmp_path):
    ehr = FakeEhr()
    result = _run("extract_ehr", _ctx(tmp_path, ehr=ehr), batch_id="b0001", pm_patient_ids=["TP-1001"])
    assert ehr.calls == [f"extract:{','.join(RUNNER_SEGMENTS)}"] and len(result.artifacts) == len(RUNNER_SEGMENTS)


@pytest.mark.parametrize("params", [
    {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "segments": ["S10"]},
    {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "segments": []},
    {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "segments": "S01"},
    {"batch_id": "b1", "pm_patient_ids": []}, {"batch_id": "b1", "pm_patient_ids": [1001]},
    {"batch_id": "b1", "pm_patient_ids": ["TP 1001; DROP"]},
    {"batch_id": "b1", "pm_patient_ids": [f"TP-{i}" for i in range(501)]},
])
def test_extract_ehr_bad_params_reads_nothing(tmp_path, params):
    ehr = FakeEhr()
    result = _run("extract_ehr", _ctx(tmp_path, ehr=ehr), **params)
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS") and ehr.calls == []


# ---------- window ----------

def _drop(tmp_path: Path, rows: list[dict[str, str]]) -> Path:
    drop = tmp_path / "drop"
    drop.mkdir(exist_ok=True)
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in COLUMNS})
    (drop / "metadata.csv").write_text(out.getvalue(), encoding="utf-8")
    return drop


def _doc(pm_id: str, doc_id: str, name: str, content: bytes | None = b"%PDF-synthetic") -> dict[str, str]:
    return {"PM_PATIENT_ID": pm_id, "EHR_MRN": "M1", "PATIENT_LAST_NAME": "TESTPATIENT", "PATIENT_FIRST_NAME": "TEST",
            "PATIENT_DOB": "01/15/1970", "PATIENT_SEX": "F", "DOCUMENT_ID": doc_id, "DOCUMENT_TYPE": "Letter",
            "DOCUMENT_DESCRIPTION": "Synthetic letter", "DOCUMENT_DATE": "01/15/2020", "PROVIDER_NAME": "Dr Test",
            "LOCATION_OF_CARE": "Main", "SIGNED_STATUS": "Signed", "FILE_NAME": name, "FILE_PATH": f"docs\\{name}",
            "_content": content}


def _drop_with_files(tmp_path: Path, docs: list[dict]) -> Path:
    drop = _drop(tmp_path, docs)
    (drop / "docs").mkdir(exist_ok=True)
    for doc in docs:
        if doc["_content"] is not None:
            (drop / "docs" / doc["FILE_NAME"]).write_bytes(doc["_content"])
    return drop


def _manifest_sha(drop: Path) -> str:
    return hashlib.sha256((drop / "metadata.csv").read_bytes()).hexdigest()


WINDOWED = [
    ("extract_pm", {"batch_id": "b1", "patient_profile_ids": [1]}),
    ("extract_ehr", {"batch_id": "b1", "pm_patient_ids": ["TP-1001"]}),
    ("extract_attachments", {"batch_id": "b1", "pm_patient_ids": ["TP-1001"]}),
]


@pytest.mark.parametrize("kind, params", WINDOWED)
def test_outside_window_refused_for_migration_allowed_for_delta(tmp_path, kind, params):
    drop = _drop_with_files(tmp_path, [_doc("TP-1001", "D1", "a.pdf")])
    if kind == "extract_attachments":
        params = {**params, "manifest_sha256": _manifest_sha(drop)}
    pm, ehr, uploader = FakePm(), FakeEhr(), FakeUploader()
    refused = _run(kind, _ctx(tmp_path, OUT_OF_WINDOW, pm, ehr, uploader, drop), **params)
    assert (refused.status, refused.error_code) == ("failed", "OUTSIDE_WINDOW")
    assert pm.calls == [] and ehr.calls == [] and uploader.calls == []
    delta = _run(kind, _ctx(tmp_path, OUT_OF_WINDOW, pm, ehr, uploader, drop), command_id="c2", **params, phase="delta")
    assert delta.status == "ok" and uploader.calls


def test_control_commands_ignore_the_window(tmp_path):
    assert _run("list_patients", _ctx(tmp_path, OUT_OF_WINDOW)).status == "ok"


# ---------- work dir, source errors ----------

def test_work_files_deleted_even_on_failure(tmp_path):
    stale = tmp_path / "work" / "c1" / "old.csv.gz"
    _gz(stale, "left over from a crashed attempt\n")
    pm = FakePm(error=PmSourceError("PM_EXTRACT_FAILED", "PatientRace", "OperationalError"))
    result = _run("extract_pm", _ctx(tmp_path, pm=pm), batch_id="b1", patient_profile_ids=[1])
    assert (result.status, result.error_code) == ("failed", "QUERY_FAILED")
    assert pm.dirs and not pm.dirs[0].exists() and not (tmp_path / "work" / "c1").exists()

    uploader = FakeUploader()
    uploader.fail["Guarantor.csv.gz"] = UploadError("AccessDenied", transient=False)
    with pytest.raises(UploadError):
        _run("extract_pm", _ctx(tmp_path, uploader=uploader), batch_id="b1", patient_profile_ids=[1])
    assert not (tmp_path / "work" / "c1").exists()

    ehr = FakeEhr(error=EhrSourceError("EHR_EXTRACT_FAILED", "S01", "QueriesFailed"))
    _run("extract_ehr", _ctx(tmp_path, ehr=ehr), batch_id="b1", pm_patient_ids=["TP-1001"])
    assert not (tmp_path / "work" / "c1").exists()


def test_transient_source_error_raises_for_retry(tmp_path):
    error = PmSourceError("PM_LIST_FAILED", "PatientProfile", "TimeoutError")
    error.__cause__ = TimeoutError()
    pm = FakePm()
    pm.list_patients = lambda: (_ for _ in ()).throw(error)
    with pytest.raises(TransientFailure):
        _run("list_patients", _ctx(tmp_path, pm=pm))
    assert not (tmp_path / "work" / "c1").exists()


def test_ehr_transient_after_runner_retries_raises_for_retry(tmp_path):
    error = EhrSourceError("EHR_SERVER_TIME_FAILED", "server_time", "Transient")
    error.__cause__ = h.clinical_extract.Transient("ORA-03113")
    with pytest.raises(TransientFailure):
        _run("snapshot_ehr_mark", _ctx(tmp_path, ehr=FakeEhr(error=error)))


def test_permanent_ehr_error_is_query_failed(tmp_path):
    error = EhrSourceError("EHR_SERVER_TIME_FAILED", "server_time", "ExtractError")
    error.__cause__ = h.clinical_extract.ExtractError("ORA-00942")
    result = _run("snapshot_ehr_mark", _ctx(tmp_path, ehr=FakeEhr(error=error)))
    assert (result.status, result.error_code, result.data) == ("failed", "QUERY_FAILED", {})


def test_transient_upload_propagates(tmp_path):
    uploader = FakeUploader()
    uploader.fail["patients.csv.gz"] = UploadError("SlowDown", transient=True)
    with pytest.raises(UploadError):
        _run("list_patients", _ctx(tmp_path, uploader=uploader))


# ---------- attachments ----------

def _attach(tmp_path, docs, pm_ids=("TP-1001",), uploader=None, **extra):
    drop = _drop_with_files(tmp_path, docs)
    uploader = uploader or FakeUploader()
    params = {"batch_id": "b1", "pm_patient_ids": list(pm_ids), "manifest_sha256": _manifest_sha(drop), **extra}
    return _run("extract_attachments", _ctx(tmp_path, uploader=uploader, drop=drop), **params), uploader, drop


def test_locked_attachment_fails_row_batch_continues(tmp_path, monkeypatch):
    real = h.sha256_file

    def locked(path: Path, *args):
        if path.name == "b.PDF":
            raise PermissionError(13, "locked", str(path))
        return real(path, *args)

    monkeypatch.setattr(h, "sha256_file", locked)
    docs = [_doc("TP-1001", "D1", "a.pdf"), _doc("TP-1001", "D2", "b.PDF"), _doc("TP-1001", "D3", "c.pdf", b"other")]
    result, uploader, _ = _attach(tmp_path, docs)
    assert result.status == "partial" and result.counts == {"uploaded": 2, "rejected": 0, "failed": 1}
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("D2", "failed", "FILE_LOCKED")]
    doc_keys = [k for k in uploader.uploaded_keys() if "/documents/" in k]
    assert len(doc_keys) == 2 and all(k.endswith(".pdf") for k in doc_keys)
    assert uploader.uploaded_keys()[-1] == keys.part_key(CLIENT, RUN, "b1", "attachments", "attachments.csv.gz")
    assert all(exists for exists, _, _ in uploader.calls)


def test_attachments_metadata_file_and_items(tmp_path):
    docs = [_doc("TP-1001", "D1", "a.pdf"), _doc("TP-1002", "D2", "b.pdf", b"x"), _doc("TP-1001", "D3", "gone.pdf", None),
            _doc("TP-1001", "D4", "odd.p-f"), _doc("TP-9999", "D5", "lost.pdf", None)]
    result, uploader, _ = _attach(tmp_path, docs)
    meta_key = keys.part_key(CLIENT, RUN, "b1", "attachments", "attachments.csv.gz")
    sha_a = hashlib.sha256(b"%PDF-synthetic").hexdigest()
    doc_key = keys.document_key(CLIENT, sha_a, ".pdf")
    assert uploader.uploaded_keys() == [doc_key, meta_key]
    assert [a.s3_key for a in result.artifacts] == [meta_key]  # documents are listed in the metadata file only
    # every manifest reject is itemised (a Reject has no patient id); uploaded documents are not
    assert sorted((i.ref, i.status, i.reason) for i in result.items) == [
        ("D3", "rejected", "FILE_MISSING"), ("D4", "rejected", "NAME_PATH_MISMATCH"), ("D5", "rejected", "FILE_MISSING")]
    assert result.counts == {"uploaded": 1, "rejected": 3, "failed": 0} and result.status == "partial"
    header = _header(uploader.files[meta_key])
    assert header == [*COLUMNS, "s3_key", "sha256", "status", "reason"]
    rows = [dict(zip(header, r)) for r in _body(uploader.files[meta_key])]
    assert [(r["DOCUMENT_ID"], r["status"], r["reason"], r["s3_key"]) for r in rows] == [
        ("D1", "uploaded", "", doc_key), ("D3", "rejected", "FILE_MISSING", ""), ("D4", "rejected", "NAME_PATH_MISMATCH", "")]
    assert rows[0]["sha256"] == sha_a and rows[0]["PATIENT_LAST_NAME"] == "TESTPATIENT"
    assert result.artifacts[0].rows == 3


def _header(data: bytes) -> list[str]:
    return next(csv.reader(io.StringIO(gzip.decompress(data).decode("utf-8"))))


def _body(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(gzip.decompress(data).decode("utf-8"))))[1:]


def test_attachments_all_uploaded_is_ok(tmp_path):
    result, _, _ = _attach(tmp_path, [_doc("TP-1001", "D1", "a.pdf")])
    assert result.status == "ok" and result.items == () and result.counts == {"uploaded": 1, "rejected": 0, "failed": 0}


def test_attachments_permanent_upload_failure_is_item_transient_propagates(tmp_path):
    uploader = FakeUploader()
    uploader.fail[".pdf"] = UploadError("AccessDenied", transient=False)
    result, _, _ = _attach(tmp_path, [_doc("TP-1001", "D1", "a.pdf"), _doc("TP-1001", "D2", "b.txt", b"t")],
                           uploader=uploader)
    assert [(i.ref, i.status, i.reason) for i in result.items] == [("D1", "failed", "UPLOAD_FAILED")]
    assert result.counts == {"uploaded": 1, "rejected": 0, "failed": 1}
    uploader = FakeUploader()
    uploader.fail[".pdf"] = UploadError("SlowDown", transient=True)
    with pytest.raises(UploadError):
        _attach(tmp_path, [_doc("TP-1001", "D1", "a.pdf")], uploader=uploader)
    assert not (tmp_path / "work" / "c1").exists()


def test_attachments_manifest_changed(tmp_path):
    uploader = FakeUploader()
    result, _, _ = _attach(tmp_path, [_doc("TP-1001", "D1", "a.pdf")], uploader=uploader, manifest_sha256="0" * 64)
    assert (result.status, result.error_code) == ("failed", "MANIFEST_CHANGED") and uploader.calls == []


def test_attachments_not_configured_or_bad_manifest(tmp_path):
    params = {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "manifest_sha256": "0" * 64}
    result = _run("extract_attachments", _ctx(tmp_path), **params)
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS")
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "metadata.csv").write_text("A,B\n1,2\n", encoding="utf-8")  # MISSING_COLUMNS is not a protocol reason
    result = _run("extract_attachments", _ctx(tmp_path, drop=drop), **params)
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS")



# ---------- fix round 1: unhashable / nested params, free-text refs, size guarantee ----------

@pytest.mark.parametrize("kind, params", [
    ("extract_ehr", {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "segments": [{}]}),
    ("extract_ehr", {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "segments": [["S01"]]}),
    ("extract_ehr", {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "segments": [None]}),
    ("extract_ehr", {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "segments": {"S01": 1}}),
    ("extract_ehr", {"batch_id": "b1", "pm_patient_ids": [{}]}),
    ("extract_ehr", {"batch_id": "b1", "pm_patient_ids": [["TP-1001"]]}),
    ("extract_ehr", {"batch_id": {}, "pm_patient_ids": ["TP-1001"]}),
    ("extract_pm", {"batch_id": "b1", "patient_profile_ids": [[1]]}),
    ("extract_pm", {"batch_id": "b1", "patient_profile_ids": [{}]}),
    ("extract_pm", {"batch_id": "b1", "patient_profile_ids": [1.0]}),
    ("extract_pm", {"batch_id": "b1", "patient_profile_ids": {"1": 1}}),
    ("extract_pm", {"batch_id": "b1", "patient_profile_ids": [False, 2]}),
    ("extract_pm", {"batch_id": ["b1"], "patient_profile_ids": [1]}),
    ("extract_attachments", {"batch_id": "b1", "pm_patient_ids": [{}], "manifest_sha256": "0" * 64}),
    ("extract_attachments", {"batch_id": "b1", "pm_patient_ids": [["P"]], "manifest_sha256": "0" * 64}),
    ("extract_attachments", {"batch_id": "b1", "pm_patient_ids": ["TP-1001"], "manifest_sha256": {}}),
    ("changed_ehr", {"since": ["2026-11-22T19:00:00"]}),
    ("changed_ehr", {"since": {}}),
])
def test_unhashable_or_nested_params_are_bad_params(tmp_path, kind, params):
    pm, ehr = FakePm(), FakeEhr()
    drop = _drop_with_files(tmp_path, [_doc("TP-1001", "D1", "a.pdf")])
    result = _run(kind, _ctx(tmp_path, pm=pm, ehr=ehr, drop=drop), **params)
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS") and pm.calls == [] and ehr.calls == []


@pytest.mark.parametrize("doc_id", ["Smith J letter", "D" * 300, "TESTPATIENT,01-15-1970", "x" * 65])
def test_free_text_or_long_document_ids_never_reach_the_result(tmp_path, monkeypatch, doc_id):
    real = h.sha256_file

    def locked(path: Path, *args):
        if path.name == "a.pdf":
            raise PermissionError(13, "locked")
        return real(path, *args)

    monkeypatch.setattr(h, "sha256_file", locked)
    docs = [_doc("TP-1001", doc_id, "gone.pdf", None), _doc("TP-1001", doc_id + "b", "a.pdf")]
    result, _, _ = _attach(tmp_path, docs)
    body = encode(result)
    assert doc_id not in body and "Smith" not in body
    assert sorted((i.ref, i.status, i.reason) for i in result.items) == [
        ("row-1", "rejected", "FILE_MISSING"), ("row-2", "failed", "FILE_LOCKED")]


def test_valid_document_id_up_to_64_chars_is_the_ref(tmp_path):
    doc_id = "D" * 64
    result, _, _ = _attach(tmp_path, [_doc("TP-1001", doc_id, "gone.pdf", None)])
    assert [i.ref for i in result.items] == [doc_id]


def test_thousands_of_rejects_still_give_an_encodable_result(tmp_path):
    docs = [_doc("TP-1001", f"DOC-{i:05d}-{'x' * 50}", f"m{i}.pdf", None) for i in range(4000)]
    result, _, _ = _attach(tmp_path, docs)
    assert len(encode(result).encode("utf-8")) <= MAX_BODY_BYTES
    assert result.counts["rejected"] == 4000 and len(result.items) == 1000 and result.counts["items_truncated"] == 3000


def test_fit_shrinks_below_max_items_until_the_result_encodes():
    items = tuple(Item("R" * 300 + str(i), "rejected", "FILE_MISSING") for i in range(1500))
    result = Result("c1", RUN, "extract_attachments", "partial", {"rejected": 1500}, items=items, finished_at="x")
    fitted = h._fit(result)
    assert len(encode(fitted).encode("utf-8")) <= MAX_BODY_BYTES
    assert 0 < len(fitted.items) < 1000 and fitted.counts["items_truncated"] == 1500 - len(fitted.items)
    assert fitted.items == items[: len(fitted.items)]


# ---- final review minor 7m: ids on the log lines ------------------------------------------------------------------------------

def test_command_log_lines_carry_the_command_and_run_ids(tmp_path, caplog):
    with caplog.at_level("INFO", logger="oregon_sync.agent.handlers"):
        _run("ping", _ctx(tmp_path))
        _run("ping", _ctx(tmp_path), command_id="..\\escape")
    assert "command command_id=c1 run_id=run1 kind=ping status=ok" in caplog.messages[0]
    assert "command command_id=invalid run_id=run1 kind=ping status=failed code=BAD_PARAMS" in caplog.messages[1]


# ---------- run_report (signed query packs)
PACK = "20261127.1"


class FakePacks:
    def __init__(self, error: Exception | None = None, after_hours: bool = True, heavy: bool = False, source: str = "ehr",
                 patient_level: bool = False):
        self.error, self.after_hours, self.heavy, self.source, self.calls = error, after_hours, heavy, source, []
        self.patient_level = patient_level

    def query(self, pack: str, report: str):
        from oregon_sync.common.query_pack import Query
        self.calls.append((pack, report))
        if self.error is not None:
            raise self.error
        return "SELECT 1 AS n FROM DUAL", Query(report, self.source, f"{report}.sql", "ab" * 32, self.after_hours, 50, "x#1",
                                                heavy=self.heavy, patient_level=self.patient_level)


class FakeReportEhr(FakeEhr):
    def __init__(self, rows: int = 3, error: Exception | None = None):
        super().__init__()
        self.rows, self.report_error, self.reports, self.patient_level = rows, error, [], []

    def report(self, sql: str, out_path: Path, max_rows: int, patient_level: bool = False) -> int:
        self.reports.append((sql, max_rows))
        self.patient_level.append(patient_level)
        if self.report_error is not None:
            raise self.report_error
        _gz(out_path, "n\n" + "1\n" * self.rows)
        return self.rows


def _report_ctx(tmp_path, packs=None, ehr=None, now=IN_WINDOW, uploader=None):
    ctx = _ctx(tmp_path, now=now, ehr=ehr or FakeReportEhr(), uploader=uploader)
    ctx.packs = packs if packs is not None else FakePacks()
    return ctx


def test_run_report_uploads_the_csv_under_reports(tmp_path):
    up = FakeUploader()
    ctx = _report_ctx(tmp_path, uploader=up)
    result = _run("run_report", ctx, command_id="rpt-Q5-1", pack=PACK, report="Q5")
    key = f"{CLIENT}/sync/reports/{PACK}/Q5/rpt-Q5-1.csv.gz"
    assert result.status == "ok" and result.counts == {"rows": 3}
    assert up.uploaded_keys() == [key] and result.artifacts[0].s3_key == key and result.artifacts[0].rows == 3
    assert result.data == {"pack": PACK, "report": "Q5", "query_sha256": "ab" * 32}
    assert ctx.ehr.reports == [("SELECT 1 AS n FROM DUAL", 50)]
    assert not (tmp_path / "work" / "rpt-Q5-1").exists()


def test_run_report_after_hours_query_refused_in_the_day(tmp_path):
    ctx = _report_ctx(tmp_path, now=OUT_OF_WINDOW)
    result = _run("run_report", ctx, pack=PACK, report="Q5")
    assert (result.status, result.error_code) == ("failed", "OUTSIDE_WINDOW") and ctx.ehr.reports == []


def test_run_report_daytime_query_runs_in_the_day(tmp_path):
    ctx = _report_ctx(tmp_path, packs=FakePacks(after_hours=False), now=OUT_OF_WINDOW)
    assert _run("run_report", ctx, pack=PACK, report="A0").status == "ok"


def test_run_report_without_a_pack_key_is_refused(tmp_path):
    ctx = _ctx(tmp_path, ehr=FakeReportEhr())
    result = _run("run_report", ctx, pack=PACK, report="Q5")
    assert result.error_code == "PACK_NOT_CONFIGURED"


@pytest.mark.parametrize("code", ["PACK_SIGNATURE_INVALID", "PACK_NOT_FOUND", "REPORT_NOT_IN_PACK", "QUERY_NOT_READ_ONLY"])
def test_run_report_pack_refusals_are_reported_by_code(tmp_path, code):
    from oregon_sync.common.query_pack import PackError
    ctx = _report_ctx(tmp_path, packs=FakePacks(error=PackError(code)))
    result = _run("run_report", ctx, pack=PACK, report="Q5")
    assert (result.status, result.error_code) == ("failed", code) and ctx.ehr.reports == []


def test_run_report_transient_pack_fetch_keeps_the_message(tmp_path):
    from oregon_sync.agent.query_packs import PackUnavailable
    ctx = _report_ctx(tmp_path, packs=FakePacks(error=PackUnavailable("ConnectionError")))
    with pytest.raises(TransientFailure):
        h.REGISTRY["run_report"](Command("c1", RUN, "run_report", {"pack": PACK, "report": "Q5"}, "t"), ctx)


@pytest.mark.parametrize("code", ["REPORT_TOO_MANY_ROWS", "REPORT_IDENTIFIES_PATIENTS"])
def test_run_report_output_guards_are_reported_and_nothing_uploaded(tmp_path, code):
    up = FakeUploader()
    ctx = _report_ctx(tmp_path, ehr=FakeReportEhr(error=EhrSourceError(code, "report")), uploader=up)
    result = _run("run_report", ctx, pack=PACK, report="Q5")
    assert result.error_code == code and up.calls == []


def test_run_report_query_failure_is_query_failed(tmp_path):
    ctx = _report_ctx(tmp_path, ehr=FakeReportEhr(error=EhrSourceError("EHR_REPORT_FAILED", "report", "ExtractError")))
    assert _run("run_report", ctx, pack=PACK, report="Q5").error_code == "QUERY_FAILED"


@pytest.mark.parametrize("params", [{}, {"pack": PACK}, {"pack": PACK, "report": "Q5", "x": 1}, {"pack": "../x", "report": "Q5"},
                                    {"pack": PACK, "report": "Q5; DROP"}, {"pack": PACK, "report": 5}])
def test_run_report_bad_params(tmp_path, params):
    ctx = _report_ctx(tmp_path)
    result = _run("run_report", ctx, **params)
    assert result.error_code == "BAD_PARAMS" and ctx.packs.calls == []


class FakeReportPm(FakePm):
    def __init__(self, rows: int = 2, error: Exception | None = None):
        super().__init__()
        self.rows, self.report_error, self.reports, self.patient_level = rows, error, [], []

    def report(self, sql: str, out_path: Path, max_rows: int, patient_level: bool = False) -> int:
        self.reports.append((sql, max_rows))
        self.patient_level.append(patient_level)
        if self.report_error is not None:
            raise self.report_error
        _gz(out_path, "n\n" + "1\n" * self.rows)
        return self.rows


def _pm_report_ctx(tmp_path, pm=None, uploader=None):
    ctx = _ctx(tmp_path, now=IN_WINDOW, pm=pm or FakeReportPm(), ehr=FakeReportEhr(), uploader=uploader)
    ctx.packs = FakePacks(source="pm")
    return ctx


def test_run_report_pm_query_runs_on_the_pm_database(tmp_path):
    up = FakeUploader()
    ctx = _pm_report_ctx(tmp_path, uploader=up)
    result = _run("run_report", ctx, command_id="rpt-P1A-1", pack=PACK, report="P1A")
    assert result.status == "ok" and result.counts == {"rows": 2}
    assert up.uploaded_keys() == [f"{CLIENT}/sync/reports/{PACK}/P1A/rpt-P1A-1.csv.gz"]
    assert ctx.pm.reports == [("SELECT 1 AS n FROM DUAL", 50)] and ctx.ehr.reports == [] and ctx.ehr.limit_calls == []


@pytest.mark.parametrize("code", ["REPORT_TOO_MANY_ROWS", "REPORT_IDENTIFIES_PATIENTS"])
def test_run_report_pm_output_guards_are_reported_and_nothing_uploaded(tmp_path, code):
    up = FakeUploader()
    ctx = _pm_report_ctx(tmp_path, pm=FakeReportPm(error=PmSourceError(code, "report")), uploader=up)
    result = _run("run_report", ctx, pack=PACK, report="P1A")
    assert result.error_code == code and up.calls == []


def test_run_report_pm_query_failure_is_query_failed(tmp_path):
    ctx = _pm_report_ctx(tmp_path, pm=FakeReportPm(error=PmSourceError("PM_REPORT_FAILED", "report", "OperationalError")))
    assert _run("run_report", ctx, pack=PACK, report="P1A").error_code == "QUERY_FAILED"


# ---------- time limits per command kind
def test_each_command_kind_runs_under_its_time_limits(tmp_path):
    ehr = FakeReportEhr()
    _run("extract_ehr", _ctx(tmp_path, ehr=ehr), batch_id="b1", pm_patient_ids=["1001"], segments=["S01"])
    _run("run_report", _report_ctx(tmp_path, ehr=ehr), command_id="r1", pack=PACK, report="Q6")
    _run("run_report", _report_ctx(tmp_path, ehr=ehr, packs=FakePacks(heavy=True)), command_id="r2", pack=PACK, report="A7")
    _run("ping", _ctx(tmp_path, ehr=ehr), command_id="p1", deep=True)
    _run("snapshot_ehr_mark", _ctx(tmp_path, ehr=ehr), command_id="m1")
    _run("changed_ehr", _ctx(tmp_path, ehr=ehr), command_id="d1", since=WATERMARK)
    assert ehr.limit_calls == ["300000:2:1800", "300000:2:600", "1800000:1:2700", "60000:1:120", "300000:2:600",
                               "300000:2:600"]


def test_an_extract_that_hits_its_time_limit_answers_command_timeout_with_the_failed_queries(tmp_path):
    from ehr_bridge import clinical_extract as ce
    cause = ce.QueriesFailed(["EHR_S05_vitals_A"], timed_out=True)
    error = ehr_source.EhrSourceError("EHR_EXTRACT_FAILED", "EHR_S05_vitals_A", "QueriesFailed")
    error.__cause__ = cause
    result = _run("extract_ehr", _ctx(tmp_path, ehr=FakeEhr(error=error)), batch_id="b1", pm_patient_ids=["1001"])
    assert (result.status, result.error_code) == ("failed", "COMMAND_TIMEOUT")
    assert result.data == {"failed_queries": ["EHR_S05_vitals_A"]}


def test_a_failed_extract_names_its_failed_queries(tmp_path):
    from ehr_bridge import clinical_extract as ce
    error = ehr_source.EhrSourceError("EHR_EXTRACT_FAILED", "EHR_S01_problems", "QueriesFailed")
    error.__cause__ = ce.QueriesFailed(["EHR_S01_problems", "EHR_S02_medications"])
    result = _run("extract_ehr", _ctx(tmp_path, ehr=FakeEhr(error=error)), batch_id="b1", pm_patient_ids=["1001"])
    assert result.error_code == "QUERY_FAILED"
    assert result.data == {"failed_queries": ["EHR_S01_problems", "EHR_S02_medications"]}


def test_a_failed_extract_returns_the_database_error_code_of_each_failed_query(tmp_path):
    from ehr_bridge import clinical_extract as ce
    error = ehr_source.EhrSourceError("EHR_EXTRACT_FAILED", "EHR_S09_documents_index", "QueriesFailed")
    error.__cause__ = ce.QueriesFailed(["EHR_S09_documents_index"], codes={"EHR_S09_documents_index": "ORA_00904"})
    result = _run("extract_ehr", _ctx(tmp_path, ehr=FakeEhr(error=error)), batch_id="b1", pm_patient_ids=["1001"])
    assert result.data == {"failed_queries": ["EHR_S09_documents_index"], "error_codes": ["ORA_00904"]}


def test_a_report_that_hits_its_time_limit_answers_command_timeout(tmp_path):
    from ehr_bridge import clinical_extract as ce
    error = ehr_source.EhrSourceError("EHR_REPORT_FAILED", "report", "CommandTimeout")
    error.__cause__ = ce.CommandTimeout("DPY-4024: call timeout of 300000 ms exceeded")
    result = _run("run_report", _report_ctx(tmp_path, ehr=FakeReportEhr(error=error)), pack=PACK, report="Q6")
    assert (result.status, result.error_code) == ("failed", "COMMAND_TIMEOUT")


# ---------- run_extract (signed patient-level PM extracts, 3.0.0)
class FakeExtractPacks(FakePacks):
    def __init__(self, kind: str = "extract", **kw):
        super().__init__(source="pm", **kw)
        self.kind = kind

    def query(self, pack: str, report: str):
        sql, q = super().query(pack, report)
        from dataclasses import replace
        return sql, replace(q, kind=self.kind)


class FakeExtractPm(FakePm):
    def __init__(self, rows: int = 4, error: Exception | None = None):
        super().__init__()
        self.rows, self.extract_error, self.extracts = rows, error, []

    def extract_query(self, sql: str, out_path: Path, max_rows: int) -> int:
        self.extracts.append((sql, max_rows))
        if self.extract_error is not None:
            raise self.extract_error
        _gz(out_path, "Last Name\n" + "x\n" * self.rows)
        return self.rows


def _extract_ctx(tmp_path, packs=None, pm=None, uploader=None, now=IN_WINDOW):
    ctx = _ctx(tmp_path, now=now, pm=pm or FakeExtractPm(), ehr=FakeReportEhr(), uploader=uploader)
    ctx.packs = packs if packs is not None else FakeExtractPacks()
    return ctx


def test_run_extract_uploads_the_file_under_extracts(tmp_path):
    up = FakeUploader()
    ctx = _extract_ctx(tmp_path, uploader=up)
    result = _run("run_extract", ctx, command_id="ext-PM_E01-1", pack=PACK, report="PM_E01")
    key = f"{CLIENT}/sync/extracts/{PACK}/PM_E01/ext-PM_E01-1.csv.gz"
    assert result.status == "ok" and result.counts == {"rows": 4}
    assert up.uploaded_keys() == [key] and result.artifacts[0].rows == 4
    assert result.data == {"pack": PACK, "report": "PM_E01", "query_sha256": "ab" * 32}
    assert ctx.pm.extracts == [("SELECT 1 AS n FROM DUAL", 50)]
    assert not (tmp_path / "work" / "ext-PM_E01-1").exists()


def test_run_extract_refuses_a_report_query(tmp_path):
    ctx = _extract_ctx(tmp_path, packs=FakeExtractPacks(kind="report"))
    result = _run("run_extract", ctx, pack=PACK, report="P4A")
    assert result.error_code == "QUERY_KIND_MISMATCH" and ctx.pm.extracts == []


def test_run_report_refuses_an_extract_query(tmp_path):
    ctx = _extract_ctx(tmp_path)
    result = _run("run_report", ctx, pack=PACK, report="PM_E01")
    assert result.error_code == "QUERY_KIND_MISMATCH" and ctx.pm.extracts == []


def test_run_extract_after_hours_query_refused_in_the_day(tmp_path):
    ctx = _extract_ctx(tmp_path, now=OUT_OF_WINDOW)
    assert _run("run_extract", ctx, pack=PACK, report="PM_E01").error_code == "OUTSIDE_WINDOW"


def test_run_extract_without_a_pack_key_is_refused(tmp_path):
    ctx = _ctx(tmp_path, pm=FakeExtractPm())
    assert _run("run_extract", ctx, pack=PACK, report="PM_E01").error_code == "PACK_NOT_CONFIGURED"


def test_run_extract_row_guard_and_failure_codes(tmp_path):
    up = FakeUploader()
    ctx = _extract_ctx(tmp_path, pm=FakeExtractPm(error=PmSourceError("EXTRACT_TOO_MANY_ROWS", "extract")), uploader=up)
    assert _run("run_extract", ctx, pack=PACK, report="PM_E01").error_code == "EXTRACT_TOO_MANY_ROWS" and up.calls == []
    ctx = _extract_ctx(tmp_path, pm=FakeExtractPm(error=PmSourceError("PM_EXTRACT_QUERY_FAILED", "extract", "OperationalError")))
    assert _run("run_extract", ctx, pack=PACK, report="PM_E01").error_code == "QUERY_FAILED"


@pytest.mark.parametrize("params", [{}, {"pack": PACK}, {"pack": PACK, "report": "PM_E01", "x": 1}, {"pack": "../x", "report": "PM_E01"}])
def test_run_extract_bad_params(tmp_path, params):
    ctx = _extract_ctx(tmp_path)
    assert _run("run_extract", ctx, **params).error_code == "BAD_PARAMS" and ctx.packs.calls == []


# ---------- patient-level reports (3.7.0): identifiers allowed, uploaded with the patient data, never under sync/reports/
def test_run_report_patient_level_query_goes_to_the_patient_data_prefix(tmp_path):
    up = FakeUploader()
    ctx = _report_ctx(tmp_path, packs=FakePacks(patient_level=True), uploader=up)
    result = _run("run_report", ctx, command_id="rpt-L1-1", pack=PACK, report="L1")
    assert result.status == "ok" and ctx.ehr.patient_level == [True]
    assert up.uploaded_keys() == [f"{CLIENT}/sync/extracts/{PACK}/L1/rpt-L1-1.csv.gz"]
    assert result.data["patient_level"] is True


def test_run_report_ordinary_query_keeps_the_identifier_guard(tmp_path):
    ctx = _report_ctx(tmp_path)
    result = _run("run_report", ctx, pack=PACK, report="Q5")
    assert ctx.ehr.patient_level == [False] and "patient_level" not in result.data


def test_run_report_pm_patient_level_query_goes_to_the_patient_data_prefix(tmp_path):
    up = FakeUploader()
    ctx = _ctx(tmp_path, now=IN_WINDOW, pm=FakeReportPm(), ehr=FakeReportEhr(), uploader=up)
    ctx.packs = FakePacks(source="pm", patient_level=True)
    _run("run_report", ctx, command_id="rpt-L2-1", pack=PACK, report="L2")
    assert ctx.pm.patient_level == [True] and up.uploaded_keys() == [f"{CLIENT}/sync/extracts/{PACK}/L2/rpt-L2-1.csv.gz"]
