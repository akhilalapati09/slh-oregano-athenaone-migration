import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preflight as pf  # noqa: E402


@pytest.mark.parametrize("org,expected", [("Amazon", True), ("DigiCert Inc", True), ("Let's Encrypt", True),
                                          ("Fortinet", False), ("Contoso Corp Root CA", False), ("", False)])
def test_is_public_issuer(org, expected):
    assert pf.is_public_issuer(org) is expected


@pytest.mark.parametrize("name,expected", [
    ("boto3-1.40.0-py3-none-any.whl", True),
    ("oracledb-3.4.0-cp315-cp315-win_amd64.whl", True),
    ("oracledb-3.4.0-cp313-cp313-win_amd64.whl", False),
    ("oracledb-3.4.0-cp315-cp315-manylinux_2_28_x86_64.whl", False),
    ("pkg-1.0-cp39-abi3-win_amd64.whl", True),
    ("pkg-1.0-cp316-abi3-win_amd64.whl", False),
    ("oracledb-3.4.0.tar.gz", False),
])
def test_wheel_matches(name, expected):
    assert pf.wheel_matches(name, "cp315") is expected


def test_scrub_removes_secret():
    assert pf.scrub("ORA-01017 for Pa55word!", "Pa55word!") == "ORA-01017 for ********"
    assert pf.scrub("nothing", "") == "nothing"


def test_db_script_is_read_only_and_lists_every_table():
    script = pf.build_db_script("U", "secret", "alias.world", pf.TABLES)
    upper = script.upper()
    for verb in ("INSERT ", "UPDATE ", "DELETE ", "MERGE ", "DROP ", "TRUNCATE ", "CREATE ", "GRANT "):
        assert verb not in upper.replace("'INSERT'", "").replace("'UPDATE'", "").replace("'DELETE'", "")
    for t in pf.TABLES:
        assert f"'{t}'" in script


def test_db_script_rejects_double_quote_password():
    with pytest.raises(ValueError):
        pf.build_db_script("U", 'pa"ss', "a", ("PERSON",))


def test_parse_db_output_maps_tagged_lines():
    text = "\n".join(["Connected.", "SESSION|ONASMARTLINKS|CPOEMR", "TABLE|PERSON|Y|", "TABLE|DOCDATA|N|ORA-942",
                      "WRITEPRIVS|0", "ANYPRIVS|2", ""])
    res = {r.check: r for r in pf.parse_db_output(text)}
    assert res["connected"].status == pf.PASS
    assert res["read ML.PERSON"].status == pf.PASS
    assert res["read ML.DOCDATA"].status == pf.FAIL and "ORA-942" in res["read ML.DOCDATA"].detail
    assert res["login has no write grants"].status == pf.PASS
    assert res["login has no system-wide change rights"].status == pf.WARN


def test_parse_db_output_ignores_noise():
    assert pf.parse_db_output("SQL*Plus: Release 19\nERROR:\nORA-01017: invalid username/password\n") == []


def test_render_counts_statuses():
    out = pf.render([pf.Result("A", "x", pf.PASS), pf.Result("A", "y", pf.FAIL), pf.Result("B", "z", pf.WARN)])
    assert "Summary: 1 pass, 1 warn, 1 fail" in out and "== B" in out


def all_zero_rows():
    return [(k, 0) for k in pf.PM_PERM_KEYS]


def test_pm_perm_keys_cover_database_and_every_table_for_each_permission():
    assert pf.PM_PERM_KEYS[:3] == ("INSERT", "UPDATE", "DELETE")
    assert len(pf.PM_PERM_KEYS) == 3 + 3 * len(pf.PM_TABLES)
    assert "dbo.Appointments:UPDATE" in pf.PM_PERM_KEYS


def test_pm_write_perm_status_read_only_when_every_permission_is_zero():
    assert pf.pm_write_perm_status(all_zero_rows()) == "READ_ONLY"


@pytest.mark.parametrize("granted,expected", [
    (["INSERT"], "CAN_WRITE(INSERT)"),
    (["UPDATE", "DELETE"], "CAN_WRITE(UPDATE,DELETE)"),
    (["dbo.Guarantor:DELETE"], "CAN_WRITE(dbo.Guarantor:DELETE)"),
    (["INSERT", "dbo.PatientVisit:UPDATE"], "CAN_WRITE(INSERT,dbo.PatientVisit:UPDATE)"),
])
def test_pm_write_perm_status_names_every_granted_permission_including_single_table_grants(granted, expected):
    rows = [(k, 1 if k in granted else 0) for k in pf.PM_PERM_KEYS]
    assert pf.pm_write_perm_status(rows) == expected


def test_pm_write_perm_status_grant_wins_over_null_rows():
    rows = [(k, None if k == "UPDATE" else 0) for k in pf.PM_PERM_KEYS]
    rows[0] = ("INSERT", 1)
    assert pf.pm_write_perm_status(rows) == "CAN_WRITE(INSERT)"


def _without(key):
    return [r for r in all_zero_rows() if r[0] != key]


def _with(key, value):
    return [(k, value if k == key else v) for k, v in all_zero_rows()]


@pytest.mark.parametrize("rows", [
    [],
    None,
    [("INSERT", 0), ("UPDATE", 0), ("DELETE", 0)],  # database-scope only: table-level grants unchecked
    _without("INSERT"),
    _without("dbo.PatientProfile:INSERT"),
    _without("dbo.PatientVisitProcs:DELETE"),
    _with("DELETE", None),
    _with("dbo.Employer:UPDATE", None),
    _with("DELETE", "0"),
    _with("DELETE", False),
    _with("dbo.Employer:UPDATE", 2),
    all_zero_rows() + [("DELETE", 0)],
    all_zero_rows() + [("ALTER", 0)],
    [("TRUNCATE" if k == "DELETE" else k, v) for k, v in all_zero_rows()],
    [None] * len(pf.PM_PERM_KEYS),
])
def test_pm_write_perm_status_never_reports_read_only_for_incomplete_or_odd_rows(rows):
    assert pf.pm_write_perm_status(rows) == "UNVERIFIED"


def test_pm_perm_sql_checks_database_and_each_table_object():
    sql = pf.PM_PERM_SQL
    assert sql.lstrip().upper().startswith("SELECT")
    for perm in ("INSERT", "UPDATE", "DELETE"):
        assert f"SELECT '{perm}', HAS_PERMS_BY_NAME(DB_NAME(), 'DATABASE', '{perm}')" in sql
        for t in pf.PM_TABLES:
            assert f"SELECT 'dbo.{t}:{perm}', HAS_PERMS_BY_NAME('dbo.{t}', 'OBJECT', '{perm}')" in sql
    assert sql.count("SELECT") == len(pf.PM_PERM_KEYS)


def test_pm_perm_sql_builder_rejects_non_identifier_table_names():
    with pytest.raises(ValueError):
        pf.pm_perm_sql(("Bad'; DROP TABLE x;--",))


def test_scrub_short_hides_a_secret_that_straddles_the_cut():
    text = "login failed for pw: Sup3rSecret!x trailing detail"
    cut = text.index("Sup3r") + 4  # a naive text[:cut] would leave "Sup3" - and scrub-after-cut would miss the secret
    out = pf.scrub_short(text, "Sup3rSecret!x", cut)
    assert "Sup3" not in out and "Secret" not in out
    assert out == "login failed for pw: ****"


def test_scrub_short_truncates_to_the_limit():
    assert pf.scrub_short("a" * 50, "", 10) == "a" * 10


@pytest.mark.parametrize("cafile,openssl,expected", [
    ("ca.pem", True, "ENCRYPTED"),
    (None, True, "UNENCRYPTED"),
    (None, False, "UNENCRYPTED"),
    ("ca.pem", False, "UNAVAILABLE"),
])
def test_pm_encryption_status(cafile, openssl, expected):
    assert pf.pm_encryption_status(cafile, openssl) == expected


@pytest.mark.parametrize("status,allow,expected", [
    ("ENCRYPTED", False, True), ("ENCRYPTED", True, True),
    ("UNENCRYPTED", False, False), ("UNENCRYPTED", True, True),
    ("UNAVAILABLE", False, False), ("UNAVAILABLE", True, False),
])
def test_pm_may_login_only_unencrypted_with_explicit_flag(status, allow, expected):
    assert pf.pm_may_login(status, allow) is expected


def test_pm_tables_are_the_twelve_etl_source_tables():
    assert len(pf.PM_TABLES) == 12 and len(set(pf.PM_TABLES)) == 12
    assert {"PatientProfile", "PatientEthnicity", "Appointments", "PatientVisitProcs"} <= set(pf.PM_TABLES)


def test_pm_read_statements_are_one_row_selects_one_per_table():
    stmts = pf.pm_read_statements(("PatientProfile", "Appointments"))
    assert stmts == [("PatientProfile", "SELECT TOP (1) 1 FROM dbo.[PatientProfile]"),
                     ("Appointments", "SELECT TOP (1) 1 FROM dbo.[Appointments]")]


def test_pm_read_statements_reject_names_that_are_not_plain_identifiers():
    with pytest.raises(ValueError):
        pf.pm_read_statements(("PatientProfile]; DROP TABLE x;--",))
