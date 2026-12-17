"""Unit tests for oregon_sync/agent/query_packs.py: fetch a signed pack from (fake) S3, verify, cache, refuse tampering.
Synthetic data only; nothing touches AWS.
   py -m pytest oregon_sync/agent/tests/test_query_packs.py -q"""
from __future__ import annotations

import hashlib
import io

import pytest
from botocore.exceptions import ClientError

from oregon_sync.agent import query_packs as packs
from oregon_sync.common import agent_release as ar
from oregon_sync.common import query_pack as qp

KEY = bytes(range(32))
CLIENT, BUCKET, PACK = "migration/Oregon", "bucket", "20261127.1"
SQL = "SELECT COUNT(*) AS patients FROM ML.PERSON"


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code}}, "GetObject")


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.gets: list[str] = []
        self.fail: Exception | None = None

    def get_object(self, Bucket: str, Key: str):  # noqa: N803 - boto3 names
        assert Bucket == BUCKET
        self.gets.append(Key)
        if self.fail:
            raise self.fail
        if Key not in self.objects:
            raise _client_error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}


def _publish(s3: FakeS3, sql: str = SQL, key: bytes = KEY, pack: str = PACK, report: str = "Q1", **over) -> None:
    prefix = f"{CLIENT}/query-packs/{pack}/"
    entry = {"id": report, "source": "ehr", "file": f"{report}.sql", "sha256": hashlib.sha256(sql.encode()).hexdigest(),
             "after_hours": True, "max_rows": 1000, "origin": "5_ehr_reports/Q1.sql#1", **over}
    data = qp.manifest_bytes({"format": 1, "pack": pack, "created_at": "2026-11-27T10:00:00Z", "queries": [entry]})
    s3.objects.update({prefix + "manifest.json": data, prefix + "manifest.sig": qp.sign(key, data).encode(),
                       prefix + f"{report}.sql": sql.encode()})


def _store(s3: FakeS3, tmp_path, key: bytes = KEY) -> packs.PackStore:
    return packs.PackStore(s3, BUCKET, CLIENT, tmp_path / "packs", key)


def test_query_returns_the_checked_sql_and_entry(tmp_path):
    s3 = FakeS3(); _publish(s3)
    sql, query = _store(s3, tmp_path).query(PACK, "Q1")
    assert sql == SQL and query.id == "Q1" and query.max_rows == 1000
    assert s3.gets == [f"{CLIENT}/query-packs/{PACK}/manifest.json", f"{CLIENT}/query-packs/{PACK}/manifest.sig",
                       f"{CLIENT}/query-packs/{PACK}/Q1.sql"]


def test_second_query_uses_the_cache_but_verifies_again(tmp_path):
    s3 = FakeS3(); _publish(s3)
    store = _store(s3, tmp_path)
    store.query(PACK, "Q1")
    s3.gets.clear()
    assert store.query(PACK, "Q1")[0] == SQL
    assert s3.gets == []
    cached = tmp_path / "packs" / PACK / "Q1.sql"
    cached.write_text("SELECT 2 FROM DUAL", encoding="utf-8")          # local tampering
    with pytest.raises(qp.PackError) as err:
        store.query(PACK, "Q1")
    assert err.value.code == "PACK_FILE_CHANGED"
    assert not (tmp_path / "packs" / PACK).exists()                      # dropped: the next call downloads again
    assert store.query(PACK, "Q1")[0] == SQL


def test_wrong_signature_is_refused_and_no_sql_is_downloaded(tmp_path):
    s3 = FakeS3(); _publish(s3, key=bytes(32))
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(PACK, "Q1")
    assert err.value.code == "PACK_SIGNATURE_INVALID"
    assert not any(k.endswith(".sql") for k in s3.gets)
    assert not (tmp_path / "packs" / PACK).exists()


def test_sql_changed_in_s3_after_signing_is_refused(tmp_path):
    s3 = FakeS3(); _publish(s3)
    s3.objects[f"{CLIENT}/query-packs/{PACK}/Q1.sql"] = b"SELECT 2 FROM DUAL"
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(PACK, "Q1")
    assert err.value.code == "PACK_FILE_CHANGED"


def test_signed_but_not_read_only_sql_is_refused(tmp_path):
    s3 = FakeS3(); _publish(s3, sql="DELETE FROM ML.PERSON")
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(PACK, "Q1")
    assert err.value.code == "QUERY_NOT_READ_ONLY"


def test_manifest_for_another_pack_version_is_refused(tmp_path):
    s3 = FakeS3(); _publish(s3, pack="20261127.2")
    prefix_new, prefix_old = f"{CLIENT}/query-packs/20261127.2/", f"{CLIENT}/query-packs/{PACK}/"
    for name in ("manifest.json", "manifest.sig", "Q1.sql"):
        s3.objects[prefix_old + name] = s3.objects.pop(prefix_new + name)
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(PACK, "Q1")
    assert err.value.code == "PACK_INVALID"


def test_missing_pack_and_unknown_report(tmp_path):
    s3 = FakeS3()
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(PACK, "Q1")
    assert err.value.code == "PACK_NOT_FOUND"
    _publish(s3)
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(PACK, "Q9")
    assert err.value.code == "REPORT_NOT_IN_PACK"


def test_access_denied_is_a_permanent_refusal(tmp_path):
    s3 = FakeS3(); s3.fail = _client_error("AccessDenied")
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(PACK, "Q1")
    assert err.value.code == "PACK_NOT_FOUND"


@pytest.mark.parametrize("exc", [_client_error("SlowDown"), ConnectionError("x")])
def test_transient_s3_faults_are_raised_as_unavailable(tmp_path, exc):
    s3 = FakeS3(); s3.fail = exc
    with pytest.raises(packs.PackUnavailable):
        _store(s3, tmp_path).query(PACK, "Q1")
    assert not (tmp_path / "packs" / PACK).exists()


def test_oversized_object_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(packs, "MAX_OBJECT_BYTES", 10)
    s3 = FakeS3(); _publish(s3)
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(PACK, "Q1")
    assert err.value.code == "PACK_INVALID"


@pytest.mark.parametrize("pack,report", [("../x", "Q1"), (PACK, "../Q1"), (PACK, "")])
def test_bad_names_are_refused_before_any_download(tmp_path, pack, report):
    s3 = FakeS3()
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(pack, report)
    assert err.value.code == "BAD_PARAMS" and s3.gets == []


@pytest.mark.parametrize("pack", [ar.FOLDER, "2.0.1", f"{ar.FOLDER}/2.0.1"])
def test_the_agent_release_folder_under_query_packs_is_never_read_as_a_pack(tmp_path, pack):
    """Agent releases live in <client>/query-packs/agent-releases/<semver>/: neither the folder nor a release version
    is a pack id, so run_report can never fetch or cache a release as a pack."""
    s3 = FakeS3()
    with pytest.raises(qp.PackError) as err:
        _store(s3, tmp_path).query(pack, "Q1")
    assert err.value.code == "BAD_PARAMS" and s3.gets == [] and not list(tmp_path.rglob("*"))
    assert ar.release_prefix(CLIENT, "2.0.1").startswith(f"{CLIENT}/query-packs/{ar.FOLDER}/")


def test_key_must_be_valid():
    with pytest.raises(qp.PackError):
        packs.PackStore(FakeS3(), BUCKET, CLIENT, None, b"short")


# ---------- extract entries (agent 3.0.0) ----------
def _entry(**over):
    base = {"id": "PM_E01", "source": "pm", "file": "PM_E01.sql", "sha256": "ab" * 32, "after_hours": True,
            "max_rows": 1000, "origin": "1_pm_extract/x.sql#1"}
    return {**base, **over}


def _manifest(entry) -> bytes:
    return qp.manifest_bytes({"format": 1, "pack": "20261211.10", "created_at": "t", "queries": [entry]})


def test_an_entry_without_kind_is_a_report():
    assert qp.parse_manifest(_manifest(_entry())).queries[0].kind == "report"


def test_an_extract_entry_must_run_on_pm():
    assert qp.parse_manifest(_manifest(_entry(kind="extract"))).queries[0].kind == "extract"
    for bad in (_entry(kind="extract", source="ehr"), _entry(kind="dump"), _entry(kind="report")):
        with pytest.raises(qp.PackError):
            qp.parse_manifest(_manifest(bad))
