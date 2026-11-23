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
