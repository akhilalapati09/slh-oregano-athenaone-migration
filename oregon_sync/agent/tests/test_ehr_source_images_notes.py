"""EhrSource.image / note_text and clinical_extract.Db.fetch_blob (agent 2.7.0): bound ids only, bytes read inside the
read-only transaction, typed errors without driver text. Fake connection, synthetic values.
   py -m pytest oregon_sync/agent/tests/test_ehr_source_images_notes.py -q"""
from __future__ import annotations

import pytest

from oregon_sync.agent.sources import ehr
from oregon_sync.agent.sources.ehr import EhrSource, EhrSourceError

ce = ehr.clinical_extract


class FakeLob:
    def __init__(self, data: bytes, log: list):
        self.data, self.log = data, log

    def size(self) -> int:
        return len(self.data)

    def read(self) -> bytes:
        self.log.append(("READ", None))
        return self.data


class Cursor:
    def __init__(self, con):
        self.con, self.arraysize, self.description, self.rows = con, 0, None, []

    def execute(self, sql, params=None):
        self.con.log.append((sql, params))
        if sql.startswith("SET TRANSACTION"):
            return
        if self.con.error:
            raise self.con.error
        names, self.rows = self.con.respond(sql, params, self.con.log)
        self.description = [(n,) for n in names]

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Con:
    def __init__(self, respond, error=None):
        self.respond, self.error, self.log, self.call_timeout = respond, error, [], 0

    def cursor(self): return Cursor(self)
    def gettype(self, name): return type("T", (), {"newobject": staticmethod(lambda items: tuple(items))})()
    def commit(self): self.log.append(("COMMIT", None))
    def close(self): pass


def _source(respond, error=None):
    con = Con(respond, error)
    return EhrSource(ce.Db("pw-secret", connect=lambda *a: con)), con


def test_image_bytes_read_before_the_transaction_ends():
    src, con = _source(lambda sql, p, log: (["IMAGE"], [(FakeLob(b"\x89PNG", log),)]))
    assert src.image("9001", "201", 100) == b"\x89PNG"
    sql, params = con.log[0]
    assert sql == ehr.IMAGE_SQL and params == {"pic_id": "9001", "sdid": "201"}
    assert [e[0] for e in con.log[1:3]] == ["READ", "COMMIT"]


def test_missing_image_is_none_and_oversized_is_not_read():
    src, _ = _source(lambda sql, p, log: (["IMAGE"], []))
    assert src.image("9001", "201", 100) is None
    src, con = _source(lambda sql, p, log: (["IMAGE"], [(FakeLob(b"x" * 11, log),)]))
    with pytest.raises(ValueError):
        src.image("9001", "201", 10)
    assert ("READ", None) not in con.log


@pytest.mark.parametrize("pic, sdid", [("9001 OR 1=1", "201"), ("9001", "x")])
def test_image_ids_must_be_numbers(pic, sdid):
    src, con = _source(lambda *a: ([], []))
    with pytest.raises(EhrSourceError) as err:
        src.image(pic, sdid, 10)
    assert err.value.code == "INVALID_ID" and con.log == []


def test_image_database_error_is_typed_without_driver_text():
    src, _ = _source(lambda *a: ([], []), error=RuntimeError("ORA-00942: secret TESTPATIENT"))
    with pytest.raises(EhrSourceError) as err:
        src.image("9001", "201", 10)
    assert err.value.code == "EHR_IMAGE_READ_FAILED" and "TESTPATIENT" not in str(err.value)


def test_note_text_runs_s10_query_a_with_the_document_bound():
    cols = ["DOCUMENT_ID", "IS_ADDENDUM", "PART_DOCUMENT_ID", "PART_DATE", "CHUNK_NO", "CHUNKS", "OVERSIZE_FLAG", "CHUNK_TEXT"]
    rows = [(301, 0, 301, "x", 1, 2, "N", "{\\rtf1 a"), (301, 0, 301, "x", 2, 2, "N", "b}"), (301, 1, 305, "y", 1, 1, "N", "c")]
    src, con = _source(lambda sql, p, log: (cols, rows))
    assert src.note_text("301") == [("0", "301", "{\\rtf1 a"), ("0", "301", "b}"), ("1", "305", "c")]
    sql, params = con.log[0]
    assert "ML.DOCDATA" in sql and "DOCCONTB" not in sql and params == {"sdid": "301"}


def test_note_text_refuses_a_non_numeric_id():
    src, con = _source(lambda *a: ([], []))
    with pytest.raises(EhrSourceError) as err:
        src.note_text("301; DROP")
    assert err.value.code == "INVALID_ID" and con.log == []


def test_note_data2_segments_read_in_order_inside_the_transaction():
    src, con = _source(lambda sql, p, log: (["DATA"], [(FakeLob(b"<a>", log),), (FakeLob(b"</a>", log),)]))
    assert src.note_data2("301", 100) == [b"<a>", b"</a>"]
    sql, params = con.log[0]
    assert sql == ehr.DOCDATA2_SQL and params == {"sdid": "301"}
    assert [e[0] for e in con.log[1:4]] == ["READ", "READ", "COMMIT"]


def test_note_data2_null_segments_are_skipped_and_none_is_empty():
    src, _ = _source(lambda sql, p, log: (["DATA"], [(None,)]))
    assert src.note_data2("301", 100) == []


def test_note_data2_over_the_limit_is_not_read():
    src, con = _source(lambda sql, p, log: (["DATA"], [(FakeLob(b"x" * 6, log),), (FakeLob(b"y" * 6, log),)]))
    with pytest.raises(ValueError):
        src.note_data2("301", 10)
    assert ("READ", None) not in con.log


def test_note_data2_refuses_a_bad_id_and_types_a_database_fault():
    src, con = _source(lambda *a: ([], []))
    with pytest.raises(EhrSourceError) as err:
        src.note_data2("301 OR 1=1", 10)
    assert err.value.code == "INVALID_ID" and con.log == []
    src, _ = _source(lambda *a: ([], []), error=RuntimeError("ORA-00942: secret TESTPATIENT"))
    with pytest.raises(EhrSourceError) as err:
        src.note_data2("301", 10)
    assert err.value.code == "EHR_NOTE_READ_FAILED" and "TESTPATIENT" not in str(err.value)


def test_s12_is_an_extractable_segment_and_s10_still_is_not():
    ehr.check_segments(["S12"])
    with pytest.raises(EhrSourceError):
        ehr.check_segments(["S10"])


# ---------- a failed call never leaves a broken connection behind (12/08: every EHR command failed after 11:01 UTC) ----------

class FlakyConnect:
    """First connection: every statement fails with a non-transient error (a killed / timed-out session); later ones work."""

    def __init__(self, first_error: str):
        self.first_error, self.cons = first_error, []

    def __call__(self, *a):
        con = Con(lambda sql, p, log: (["NOW"], [("2026-12-08T11:05:00",)]),
                  error=RuntimeError(self.first_error) if not self.cons else None)
        self.cons.append(con)
        return con


def test_the_next_call_after_a_non_transient_failure_opens_a_fresh_connection():
    connect = FlakyConnect("ORA-00942: table or view does not exist")
    src = EhrSource(ce.Db("pw-secret", connect=connect))
    with pytest.raises(EhrSourceError):
        src.server_time()
    assert src.server_time() == "2026-12-08T11:05:00"
    assert len(connect.cons) == 2


@pytest.mark.parametrize("message", ["ORA-00028: your session has been killed", "ORA-02396: exceeded maximum idle time"])
def test_a_killed_or_idle_session_reconnects_within_the_same_call(message, monkeypatch):
    monkeypatch.setattr(ce.Db, "_backoff", lambda self, attempt: None)
    connect = FlakyConnect(message)
    assert EhrSource(ce.Db("pw-secret", connect=connect)).server_time() == "2026-12-08T11:05:00"
    assert len(connect.cons) == 2


def test_killed_or_idle_sessions_are_retried_as_transient():
    for code in ("ORA-00028", "ORA-02396", "ORA-02399", "ORA-03111", "DPY-4011"):
        assert code in ce.TRANSIENT


# ---------- note_print (agent 3.1.0): what the athenaFlow print adds around the stored note ----------

NAMES = ["FIRST_NAME", "MIDDLE_NAME", "LAST_NAME", "NAME_SUFFIX"]   # as Oracle returns the unquoted aliases
SIG_COLS = ["PART_DOCUMENT_ID", "SIGN_TIME", "SIGN_ACTION", "USER_NAME", "SIGN_NOTE", *NAMES]
HEAD_COLS = ["HOME_PHONE", "WORK_PHONE", "PATIENT_MIDDLE", *NAMES]
FILED_COLS, PLAN_COLS = ["FILED_TIME", "FILED_NOTE"], ["PLAN_NAME", "PLAN_CODE", "GROUP_NO"]


def _print_respond(sigs, head, filed=(), plans=()):
    def respond(sql, params, log):
        if "ML.INSURANC " in sql:
            return PLAN_COLS, list(plans)
        if "filed_time" in sql:
            return FILED_COLS, list(filed)
        return (SIG_COLS, sigs) if "sign_action" in sql else (HEAD_COLS, head)
    return respond


def test_note_print_reads_signatures_and_header_with_the_document_bound():
    sigs = [(301, "06/08/2017 15:52:10", 7, "Testa Provider MD", "Initial & Final Signature", "Testa", "N", "Provider", "MD"),
            (305, "06/09/2017 08:01:00", 8, "Testb Nurse", None, "Testb", None, "Nurse", None)]
    src, con = _source(_print_respond(sigs, [("(555)010-0001", "(555)010-0002", "Q", "Testa", "N", "Provider", "MD")],
                                      [("06/08/2017 16:00:00", "Attachment: scan")], [("Medicare", "10", "G1")]))
    assert src.note_print("301") == {
        "home_phone": "(555)010-0001",
        "header": {"middle": "Q", "work_phone": "(555)010-0002", "insurance": {"name": "Medicare", "plan": "10", "group": "G1"}},
        "filed": [{"time": "06/08/2017 16:00:00", "note": "Attachment: scan"}],
        "provider": {"first": "Testa", "middle": "N", "last": "Provider", "suffix": "MD"},
        "signatures": [
            {"part": "301", "time": "06/08/2017 15:52:10", "action": "final",
             "user": "Testa Provider MD", "note": "Initial & Final Signature",
             "first": "Testa", "middle": "N", "last": "Provider", "suffix": "MD"},
            {"part": "305", "time": "06/09/2017 08:01:00", "action": "additional",
             "user": "Testb Nurse", "note": "", "first": "Testb", "middle": "", "last": "Nurse", "suffix": ""}]}
    queries = [(s, p) for s, p in con.log if isinstance(s, str) and s.lstrip().upper().startswith(("WITH", "SELECT"))]
    assert len(queries) == 4 and all(p == {"sdid": "301"} for _s, p in queries)
    assert all("PASSWORD" not in s.upper() for s, _p in queries)


def test_note_print_of_a_document_without_signatures_or_owner_row():
    src, _ = _source(_print_respond([], []))
    assert src.note_print("301") == {
        "home_phone": "", "provider": {}, "signatures": [], "filed": [],
        "header": {"middle": "", "work_phone": "", "insurance": {}}}


def test_note_print_gives_no_insurance_when_the_chart_has_two_different_primary_plans():
    src, _ = _source(_print_respond([], [], plans=[("Medicare", "10", None), ("Regence", "42", None)]))
    assert src.note_print("301")["header"]["insurance"] == {}


def test_note_print_takes_one_plan_listed_twice():
    src, _ = _source(_print_respond([], [], plans=[("Medicare", "10", None), ("Medicare", "10", None)]))
    assert src.note_print("301")["header"]["insurance"] == {"name": "Medicare", "plan": "10", "group": ""}


def test_note_print_refuses_a_non_numeric_id():
    src, con = _source(lambda *a: ([], []))
    with pytest.raises(EhrSourceError) as err:
        src.note_print("301 OR 1=1")
    assert err.value.code == "INVALID_ID" and con.log == []


def test_note_print_database_error_is_typed_without_driver_text():
    src, _ = _source(lambda *a: ([], []), error=RuntimeError("ORA-00942: TESTPATIENT"))
    with pytest.raises(EhrSourceError) as err:
        src.note_print("301")
    assert err.value.code == "EHR_NOTE_PRINT_READ_FAILED" and "TESTPATIENT" not in str(err.value)


def test_clinic_locations_read_from_the_location_table():
    class Db:
        def fetch(self, sql, ids, binds):
            assert "ML.LOCREG" in sql and not binds
            return ["LOCATION_ID", "line_1", "line_2", "city", "state", "zip", "phone", "fax"], [
                ("5", "Clinic", "1 Main Way", "Testville", "OR", "90000", "(555) 010-0100", None)]
    assert ehr.EhrSource(Db()).locations() == {"5": ("Clinic 1 Main Way  Testville, OR 90000", "(555) 010-0100")}
