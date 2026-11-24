"""--os-auth: log in to the EHR with the Windows account (Oracle OS / external authentication) instead of the
ONASMARTLINKS password. No password prompt, nothing to hide in error text. No database.
python -m pytest ehr_bridge/tests/test_os_auth.py -q"""
from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import clinical_extract as ce  # noqa: E402
import run_audit as ra  # noqa: E402
import segment_test as st  # noqa: E402
from test_clinical_extract import FakeCon, FakeDb  # noqa: E402


class RecordingDb(FakeDb):
    def connect(self, *a):
        self.args = a
        return super().connect(*a)


def no_prompt(*a):
    raise AssertionError("password prompt shown although --os-auth was given")


def test_run_audit_with_os_auth_does_not_prompt_and_connects_without_a_password(tmp_path, monkeypatch):
    monkeypatch.setattr(ra.getpass, "getpass", no_prompt)
    db = RecordingDb()
    assert ra.main(["A6", "--os-auth", "--out", str(tmp_path)], connect=db.connect) == 0
    assert db.args[1] is None


def test_extract_with_os_auth_does_not_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(ce.getpass, "getpass", no_prompt)
    ids = tmp_path / "ids.txt"; ids.write_text("1001\n", encoding="utf-8")
    db = RecordingDb()
    ce.main(["--ids-file", str(ids), "--out", str(tmp_path / "o"), "--segments", "S01", "--os-auth"], connect=db.connect)
    assert db.args[1] is None


def test_connect_without_password_uses_external_authentication_in_thick_mode(monkeypatch):
    calls = []
    fake = types.ModuleType("oracledb")
    fake.Error = Exception
    fake.init_oracle_client = lambda **kw: calls.append(("init", kw))

    def connect(**kw):
        calls.append(("connect", kw))
        return FakeCon(FakeDb())
    fake.connect = connect
    monkeypatch.setitem(sys.modules, "oracledb", fake)
    st.connect(st.DB_USER, None, None)
    assert [c[0] for c in calls] == ["init", "connect"]                      # thick mode first: thin mode has no OS login
    assert calls[1][1] == {"externalauth": True, "dsn": st.TNS_ALIAS}        # no user, no password


def test_short_error_without_a_password():
    assert st.short_error(Exception("ORA-01017: invalid username/password\nmore"), None) == "ORA-01017: invalid username/password"
