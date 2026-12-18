"""Unit tests for oregon_sync/common/query_pack.py: manifest format, HMAC signature, read-only SQL check. Synthetic data only.
   py -m pytest oregon_sync/common/tests/test_query_pack.py -q"""
from __future__ import annotations

import hashlib
import json

import pytest

from oregon_sync.common import query_pack as qp

KEY = bytes(range(32))
SQL = "SELECT COUNT(*) AS n FROM ML.PERSON"


def _entry(**over):
    entry = {"id": "Q1", "source": "ehr", "file": "Q1.sql", "sha256": hashlib.sha256(SQL.encode()).hexdigest(),
             "after_hours": True, "max_rows": 1000, "origin": "5_ehr_reports/Q1_x.sql#1"}
    return {**entry, **over}


def _manifest(*entries, pack="20261127.1"):
    return {"format": 1, "pack": pack, "created_at": "2026-11-27T10:00:00Z", "queries": list(entries) or [_entry()]}


# ---------- signature
def test_sign_and_verify_round_trip():
    data = qp.manifest_bytes(_manifest())
    assert qp.verify(KEY, data, qp.sign(KEY, data))


@pytest.mark.parametrize("change", ["data", "key", "signature"])
def test_verify_refuses_any_change(change):
    data = qp.manifest_bytes(_manifest())
    sig = qp.sign(KEY, data)
    if change == "data":
        data = data.replace(b"Q1", b"Q9")
    key = bytes(32) if change == "key" else KEY
    if change == "signature":
        sig = ("0" if sig[0] != "0" else "1") + sig[1:]
    assert not qp.verify(key, data, sig)


def test_verify_refuses_a_malformed_signature():
    data = qp.manifest_bytes(_manifest())
    assert not qp.verify(KEY, data, "not-hex")
    assert not qp.verify(KEY, data, "")


def test_manifest_bytes_are_canonical():
    a = qp.manifest_bytes(_manifest())
    b = qp.manifest_bytes(json.loads(a))
    assert a == b and b"\n" not in a and b" " not in a.replace(b"created_at", b"")


def test_key_must_be_32_bytes():
    with pytest.raises(qp.PackError) as err:
        qp.sign(b"short", b"x")
    assert err.value.code == "PACK_KEY_INVALID"


def test_parse_key_hex():
    assert qp.parse_key(KEY.hex()) == KEY
    for bad in ("", "zz" * 32, KEY.hex()[:-2], KEY.hex() + "00"):
        with pytest.raises(qp.PackError):
            qp.parse_key(bad)


# ---------- manifest
def test_parse_manifest_returns_entries():
    manifest = qp.parse_manifest(qp.manifest_bytes(_manifest(_entry(), _entry(id="A12C", file="A12C.sql"))))
    assert manifest.pack == "20261127.1"
    assert [q.id for q in manifest.queries] == ["Q1", "A12C"]
    assert manifest.query("A12C").file == "A12C.sql"


def test_unknown_report_is_refused():
    manifest = qp.parse_manifest(qp.manifest_bytes(_manifest()))
    with pytest.raises(qp.PackError) as err:
        manifest.query("Q9")
    assert err.value.code == "REPORT_NOT_IN_PACK"


@pytest.mark.parametrize("over", [
    {"id": "../x"}, {"id": ""}, {"source": "mysql"}, {"file": "..\\x.sql"}, {"file": "Q2.sql"}, {"sha256": "abc"},
    {"after_hours": "yes"}, {"max_rows": 0}, {"max_rows": qp.MAX_ROWS_LIMIT + 1}, {"max_rows": True}, {"extra": 1},
])
def test_bad_entries_are_refused(over):
    with pytest.raises(qp.PackError) as err:
        qp.parse_manifest(qp.manifest_bytes(_manifest(_entry(**over))))
    assert err.value.code == "PACK_INVALID"


def test_duplicate_ids_are_refused():
    with pytest.raises(qp.PackError):
        qp.parse_manifest(qp.manifest_bytes(_manifest(_entry(), _entry())))


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"format": 2}'])
def test_bad_manifest_documents_are_refused(raw):
    with pytest.raises(qp.PackError) as err:
        qp.parse_manifest(raw)
    assert err.value.code == "PACK_INVALID"


@pytest.mark.parametrize("version,ok", [("20261127.1", True), ("20261127.123", True), ("2026112.1", False),
                                        ("20261127", False), ("20261127.1/..", False), (5, False)])
def test_pack_version_shape(version, ok):
    assert qp.is_pack_version(version) is ok


# ---------- read-only check
@pytest.mark.parametrize("sql", [
    SQL,
    "WITH x AS (SELECT 1 AS a FROM DUAL) SELECT a FROM x",
    "SELECT /*+ MATERIALIZE */ d.DB_CREATE_DATE, 'drop table x; insert' AS note FROM ML.ALLERGY d",
    "select count(*) from ml.document -- update me\n",
    "SELECT 1 FROM DUAL;",
])
def test_read_only_select_passes(sql):
    out = qp.check_read_only(sql)
    assert out.split()[0].upper() in ("SELECT", "WITH") and not out.endswith(";") and "--" not in out


def test_hints_and_literals_are_kept():
    out = qp.check_read_only("SELECT /*+ MATERIALIZE */ 'a;b' /* note */ FROM DUAL;")
    assert out == "SELECT /*+ MATERIALIZE */ 'a;b'  FROM DUAL"


@pytest.mark.parametrize("sql", [
    "DELETE FROM ML.PERSON", "UPDATE ML.PERSON SET X = 1", "INSERT INTO T SELECT 1 FROM DUAL",
    "SELECT * INTO new_table FROM ML.PERSON", "SELECT 1 FROM DUAL; DROP TABLE T", "BEGIN NULL; END;",
    "DECLARE x NUMBER; BEGIN NULL; END;", "SELECT * FROM ML.PERSON FOR UPDATE", "CREATE TABLE t (a NUMBER)",
    "SELECT * FROM t@remote_link", "SELECT DBMS_RANDOM.VALUE FROM DUAL", "SELECT UTL_HTTP.REQUEST('x') FROM DUAL",
    "SELECT q'[a]' FROM DUAL", "SELECT * FROM ML.PERSON WHERE PID = :pid", "EXEC sp_who", "", "   ;  ",
    "MERGE INTO t USING s ON (1=1) WHEN MATCHED THEN UPDATE SET a = 1", "GRANT SELECT ON t TO x",
    "SELECT 1 FROM DUAL /* unterminated", "SELECT 'unterminated FROM DUAL",
])
def test_anything_but_one_read_only_select_is_refused(sql):
    with pytest.raises(qp.PackError) as err:
        qp.check_read_only(sql)
    assert err.value.code == "QUERY_NOT_READ_ONLY"


def test_errors_never_quote_the_sql():
    with pytest.raises(qp.PackError) as err:
        qp.check_read_only("DELETE FROM SECRET_TABLE_NAME")
    assert "SECRET_TABLE_NAME" not in str(err.value)


# ---------- output guard
@pytest.mark.parametrize("cols", [["PID"], ["patient_id", "n"], ["EHR_MRN"], ["PM_PATIENT_ID"], ["DOB"], ["LASTNAME"],
                                  ["FIRST_NAME"], ["SDID"], ["BIRTHDATE"], ["SSN"], ["PATIENTPROFILEID"]])
def test_identifying_columns_are_flagged(cols):
    assert qp.identifying_columns(cols)


def test_aggregate_columns_pass():
    assert qp.identifying_columns(["ALLERGY_NAME", "PATIENTS", "DOCUMENTS", "OBS_NAME", "LOGINNAME", "USER_NAME"]) == []


def test_heavy_is_optional_and_must_be_a_boolean():
    entry = {"id": "Q5", "source": "ehr", "file": "Q5.sql", "sha256": "ab" * 32, "after_hours": True, "max_rows": 10,
             "origin": "x#1"}
    doc = {"format": qp.FORMAT, "pack": "20261127.1", "created_at": "t", "queries": [entry]}
    assert qp.parse_manifest(qp.manifest_bytes(doc)).queries[0].heavy is False
    doc["queries"] = [{**entry, "heavy": True}]
    assert qp.parse_manifest(qp.manifest_bytes(doc)).queries[0].heavy is True
    doc["queries"] = [{**entry, "heavy": "yes"}]
    with pytest.raises(qp.PackError):
        qp.parse_manifest(qp.manifest_bytes(doc))


def test_pm_source_entries_are_accepted():
    """2.4.0: PM report queries (7_pm_reports) run on the PM database through the same signed pack."""
    manifest = qp.parse_manifest(qp.manifest_bytes(_manifest(_entry(source="pm"))))
    assert manifest.queries[0].source == "pm"


# ---------- patient-level reports (agent 3.7.0)
def test_a_patient_level_report_entry_is_read():
    q = qp.parse_manifest(qp.manifest_bytes(_manifest(_entry(patient_level=True)))).queries[0]
    assert q.patient_level is True and q.kind == "report"


def test_a_report_is_not_patient_level_by_default():
    assert qp.parse_manifest(qp.manifest_bytes(_manifest())).queries[0].patient_level is False


@pytest.mark.parametrize("over", [{"patient_level": False}, {"patient_level": "yes"}, {"patient_level": 1},
                                  {"patient_level": True, "kind": "extract", "source": "pm"}])
def test_patient_level_is_written_only_as_true_and_only_on_a_report(over):
    with pytest.raises(qp.PackError) as err:
        qp.parse_manifest(qp.manifest_bytes(_manifest(_entry(**over))))
    assert err.value.code == "PACK_INVALID"
