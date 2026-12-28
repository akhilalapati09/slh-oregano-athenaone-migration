"""Unit tests for oregon_sync/agent/main.py: the check and run sub-commands and the wiring of the real clients. AWS, PM and
EHR are fakes (boto3 clients are built but never called); synthetic values only.
   py -m pytest oregon_sync/agent/tests/test_main.py -q"""
from __future__ import annotations

import dataclasses
import json
import logging
import sys
import types
from datetime import time
from pathlib import Path

import pytest

from oregon_sync.agent import main as m
from oregon_sync.agent.config import load_config, load_secrets
from oregon_sync.agent.handlers import AgentContext
from oregon_sync.agent.sources.ehr import EhrSourceError
from oregon_sync.agent.sources.pm import LOGIN_TIMEOUT_S, QUERY_TIMEOUT_S, PmSourceError

SECRETS = {"AWS_ACCESS_KEY_ID": "AKIATESTPATIENT0001", "AWS_SECRET_ACCESS_KEY": "s3cr3t-TESTPATIENT/value",
           "PM_PASSWORD": "pm-pw-TESTPATIENT", "EHR_PASSWORD": "ehr-pw-TESTPATIENT"}


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    state = tmp_path / "local" / "oregon_sync"
    config = {"client": "acme", "region": "us-east-1", "bucket": "acme-sync", "command_queue_url": "https://sqs/1/cmd",
              "result_queue_url": "https://sqs/1/res", "pm_server": "pmhost", "pm_database": "PM", "pm_user": "reader",
              "ehr_tns_alias": "test.world", "pm_allow_unencrypted": True,
              "work_dir": str(tmp_path / "work")}
    config_path = tmp_path / "agent_config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    secrets_path = tmp_path / ".env.config"
    secrets_path.write_text("".join(f"{k}={v}\n" for k, v in SECRETS.items()), encoding="utf-8")
    return types.SimpleNamespace(config=config_path, secrets=secrets_path, state=state, tmp=tmp_path)


@pytest.fixture(autouse=True)
def _restore_logging():
    root = logging.getLogger()
    before = list(root.handlers)
    yield
    for handler in [h for h in root.handlers if h not in before]:
        root.removeHandler(handler)
        handler.close()


class FakeSqs:
    def __init__(self, fail_url: str | None = None, on_receive=None):
        self.fail_url, self.on_receive, self.calls = fail_url, on_receive, []

    def get_queue_attributes(self, QueueUrl, AttributeNames):
        self.calls.append(("attributes", QueueUrl))
        if QueueUrl == self.fail_url:
            raise ConnectionError("unreachable TESTPATIENT")
        return {"Attributes": {"QueueArn": "arn"}}

    def receive_message(self, **kw):
        self.calls.append(("receive", kw["QueueUrl"]))
        if self.on_receive:
            self.on_receive()
        return {}


class FakePm:
    def __init__(self, error=None):
        self.error = error

    def assert_read_only(self):
        if self.error:
            raise self.error


class FakeEhr:
    def __init__(self, error=None):
        self.error = error

    def server_time(self):
        if self.error:
            raise self.error
        return "2026-11-23T14:05:09"


def _fake_runtime(monkeypatch, sqs=None, pm=None, ehr=None, built=None):
    closed = []

    def build(config, secrets, config_path=None):
        if built is not None:
            built.append((config, secrets))
        ctx = AgentContext(config.client, pm or FakePm(), ehr or FakeEhr(), None, None, None, config.work_dir,
                           config.window, lambda: None)
        return m.Runtime(ctx, sqs or FakeSqs(), lambda: closed.append(True))

    monkeypatch.setattr(m, "build_runtime", build)
    return closed


def _lines(capsys) -> list[str]:
    out = capsys.readouterr()
    assert not [v for v in SECRETS.values() if v in out.out + out.err]
    return out.out.splitlines()


def test_check_all_pass(files, monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    closed = _fake_runtime(monkeypatch)
    code = m.main(["check", "--config", str(files.config), "--secrets", str(files.secrets)])
    assert code == 0 and closed == [True]
    assert _lines(capsys) == ["PASS config", "PASS secrets", "PASS command_queue", "PASS result_queue", "PASS pm_read_only",
                              "PASS ehr_read", "PASS work_dir"]
    assert not [v for v in SECRETS.values() if v in caplog.text]


def test_check_failures_print_codes_only(files, monkeypatch, capsys):
    _fake_runtime(monkeypatch, sqs=FakeSqs(fail_url="https://sqs/1/res"), pm=FakePm(PermissionError("PM_WRITE_PERMISSION")),
                  ehr=FakeEhr(RuntimeError("ORA-01017 for TESTPATIENT")))
    code = m.main(["check", "--config", str(files.config), "--secrets", str(files.secrets)])
    lines = _lines(capsys)
    assert code == 1
    assert lines == ["PASS config", "PASS secrets", "PASS command_queue", "FAIL result_queue ConnectionError",
                     "FAIL pm_read_only PM_WRITE_PERMISSION", "FAIL ehr_read RuntimeError", "PASS work_dir"]


def test_check_source_error_codes(files, monkeypatch, capsys):
    _fake_runtime(monkeypatch, pm=FakePm(PermissionError(13, "denied", "C:\\TESTPATIENT.txt")),
                  ehr=FakeEhr(EhrSourceError("EHR_SERVER_TIME_FAILED", "server_time", "ExtractError")))
    m.main(["check", "--config", str(files.config), "--secrets", str(files.secrets)])
    lines = _lines(capsys)
    assert "FAIL pm_read_only PermissionError" in lines and "FAIL ehr_read EHR_SERVER_TIME_FAILED" in lines


def test_check_config_error_skips_the_rest(files, monkeypatch, capsys):
    built = []
    _fake_runtime(monkeypatch, built=built)
    code = m.main(["check", "--config", str(files.tmp / "missing.json"), "--secrets", str(files.secrets)])
    lines = _lines(capsys)
    assert code == 2 and built == []
    assert lines[0] == "FAIL config CONFIG_MISSING" and lines[1] == "PASS secrets"
    assert lines[2:] == [f"FAIL {name} SKIPPED" for name in ("command_queue", "result_queue", "pm_read_only", "ehr_read",
                                                             "work_dir")]


def test_check_secrets_error_names_key(files, monkeypatch, capsys):
    files.secrets.write_text("AWS_ACCESS_KEY_ID=x\n", encoding="utf-8")
    _fake_runtime(monkeypatch)
    code = m.main(["check", "--config", str(files.config), "--secrets", str(files.secrets)])
    assert code == 2 and _lines(capsys)[1] == "FAIL secrets SECRETS_MISSING_KEY AWS_SECRET_ACCESS_KEY"


def test_run_refuses_to_start_when_stop_file_exists(files, monkeypatch, capsys):
    files.state.mkdir(parents=True)
    (files.state / "STOP").touch()
    built = []
    _fake_runtime(monkeypatch, built=built)
    code = m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)])
    out = capsys.readouterr()
    assert code == 1 and built == [] and (files.state / "STOP").exists()
    assert len((out.out + out.err).strip().splitlines()) == 1 and "STOP" in out.out + out.err


def test_run_polls_until_stop_file_appears(files, monkeypatch, capsys):
    sqs = FakeSqs(on_receive=lambda: (files.state / "STOP").touch())
    closed = _fake_runtime(monkeypatch, sqs=sqs)
    code = m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)])
    out = capsys.readouterr()
    assert code == 0 and closed == [True] and out.out == ""
    assert sqs.calls == [("receive", "https://sqs/1/cmd")]
    assert (files.state / "STOP").exists() and (files.state / "agent.log").exists()
    log_text = (files.state / "agent.log").read_text(encoding="utf-8")
    assert "agent_started" in log_text and "agent_stopped" in log_text
    assert not [v for v in SECRETS.values() if v in log_text]


class FakeTray:
    def __init__(self):
        self.closed = False
        self.actions = None

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def no_real_tray(monkeypatch):
    """Never show a real tray icon from tests; record what the agent wired."""
    made = []

    def start(status, on_open_logs, on_stop):
        icon = FakeTray()
        icon.status, icon.actions = status, (on_open_logs, on_stop)
        made.append(icon)
        return icon

    monkeypatch.setattr(m.tray, "start_tray", start)
    return made


def test_run_shows_the_tray_and_removes_it_on_stop(files, monkeypatch, no_real_tray):
    sqs = FakeSqs(on_receive=lambda: (files.state / "STOP").touch())
    _fake_runtime(monkeypatch, sqs=sqs)
    assert m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)]) == 0
    [icon] = no_real_tray
    assert icon.closed and icon.status.color == "green"            # AWS answered the one receive
    (files.state / "STOP").unlink()
    icon.actions[1]()                                               # "Stop agent" in the tray menu
    assert (files.state / "STOP").exists()


def test_run_writes_the_status_file_for_the_24x7_icon_and_marks_it_stopped(files, monkeypatch):
    seen = []
    sqs = FakeSqs(on_receive=lambda: (seen.append(json.loads((files.state / "status.json").read_text(encoding="utf-8"))),
                                      (files.state / "STOP").touch()))
    _fake_runtime(monkeypatch, sqs=sqs)
    assert m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)]) == 0
    assert seen and seen[0]["tooltip"].startswith("SmartLink Health | Oregon Sync Agent")
    final = json.loads((files.state / "status.json").read_text(encoding="utf-8"))
    assert final["color"] == "grey" and final["tooltip"].endswith("stopped")


def test_run_config_or_secrets_error_exits_2(files, monkeypatch, capsys):
    _fake_runtime(monkeypatch)
    assert m.main(["run", "--config", str(files.tmp / "missing.json"), "--secrets", str(files.secrets)]) == 2
    assert m.main(["run", "--config", str(files.config), "--secrets", str(files.tmp / "missing")]) == 2
    out = capsys.readouterr()
    assert "CONFIG_MISSING" in out.err and "SECRETS_FILE_MISSING" in out.err


def test_build_runtime_wires_real_clients_with_timeouts(files, monkeypatch):
    st = m.clinical_extract.st
    monkeypatch.setattr(st, "TNS_ALIAS", st.TNS_ALIAS)
    runtime = m.build_runtime(load_config(files.config), load_secrets(files.secrets))
    try:
        for client in (runtime.sqs, runtime.ctx.uploader._s3):
            cfg = client.meta.config
            assert (cfg.connect_timeout, cfg.read_timeout) == (10, 60)
            assert cfg.retries == {"mode": "standard", "total_max_attempts": 3}  # 3 attempts in all (1 + 2 retries)
            assert client.meta.region_name == "us-east-1"
        assert runtime.ctx.client == "acme" and runtime.ctx.uploader._bucket == "acme-sync"
        assert runtime.ctx.window == (time(19), time(6)) and runtime.ctx.work_dir == files.tmp / "work"
        assert st.TNS_ALIAS == "test.world"
        assert not [v for v in SECRETS.values() if v in repr(runtime)]
        assert runtime.ctx.packs is None                     # no QUERY_PACK_KEY: run_report is refused
        assert runtime.ctx.document_roots == m.load_document_roots() != ()                  # repo share list found
        assert len(runtime.ctx.ehr.user_pvids) == 400                                          # repo user list found
    finally:
        runtime.close()


def test_build_runtime_with_a_pack_key_builds_the_pack_store(files, monkeypatch):
    st = m.clinical_extract.st
    monkeypatch.setattr(st, "TNS_ALIAS", st.TNS_ALIAS)
    secrets = dataclasses.replace(load_secrets(files.secrets), query_pack_key="ab" * 32)
    runtime = m.build_runtime(load_config(files.config), secrets)
    try:
        packs = runtime.ctx.packs
        assert packs is not None and packs._bucket == "acme-sync" and packs._client == "acme"
        assert packs._cache == load_config(files.config).state_dir / "query-packs"
    finally:
        runtime.close()


def test_pm_connect_uses_timeouts_and_tls_policy(files, monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "pytds", types.SimpleNamespace(connect=lambda **kw: calls.append(kw) or "conn"))
    config = load_config(files.config)
    assert m.pm_connect(config, "pm-pw-TESTPATIENT", tls=False)() == "conn"
    assert calls[0] == {"dsn": "pmhost", "database": "PM", "user": "reader", "password": "pm-pw-TESTPATIENT", "port": 1433,
                        "login_timeout": LOGIN_TIMEOUT_S, "timeout": QUERY_TIMEOUT_S, "autocommit": True, "cafile": None}
    tls_config = load_config(_with(files, pm_cafile=str(files.tmp / "ca.pem"), pm_allow_unencrypted=False))
    m.pm_connect(tls_config, "pw", tls=True)()
    assert calls[1]["cafile"] == str(files.tmp / "ca.pem")


def _with(files, **changes) -> Path:
    data = {**json.loads(files.config.read_text(encoding="utf-8")), **changes}
    files.config.write_text(json.dumps(data), encoding="utf-8")
    return files.config


def test_help_needs_no_database_drivers(capsys):
    with pytest.raises(SystemExit) as exit_:
        m.main(["--help"])
    assert exit_.value.code == 0 and "check" in capsys.readouterr().out


# ---------- fix round 1: single instance, wiring failures ----------

def test_single_instance_lock_refuses_a_second_holder_and_releases_on_close(tmp_path):
    lock = tmp_path / "agent.lock"
    with m.single_instance(lock), pytest.raises(m.AlreadyRunning), m.single_instance(lock):
        pass
    with m.single_instance(lock):  # released: can be taken again
        pass


def test_run_refuses_to_start_while_another_agent_holds_the_lock(files, monkeypatch, capsys):
    built = []
    _fake_runtime(monkeypatch, built=built)
    files.state.mkdir(parents=True)
    with m.single_instance(files.state / "agent.lock"):
        code = m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)])
    out = capsys.readouterr()
    assert code == 1 and built == [] and len((out.out + out.err).strip().splitlines()) == 1
    assert "already running" in out.err


def test_run_wiring_failure_is_logged_by_class_and_exits_2(files, monkeypatch):
    def broken(config, secrets, config_path=None):
        raise ImportError("No module named 'pytds' TESTPATIENT")

    monkeypatch.setattr(m, "build_runtime", broken)
    assert m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)]) == 2
    log_text = (files.state / "agent.log").read_text(encoding="utf-8")
    assert "agent_not_started code=ImportError" in log_text and "TESTPATIENT" not in log_text


# ---------- PM Windows login ----------

def test_pm_connect_with_windows_auth_sends_no_user_or_password(files, monkeypatch):
    calls, auths = [], []

    class FakeSspi:
        def __init__(self, **kw):
            auths.append(kw)

    fake = types.SimpleNamespace(connect=lambda **kw: calls.append(kw) or "conn", login=types.SimpleNamespace(SspiAuth=FakeSspi))
    monkeypatch.setitem(sys.modules, "pytds", fake)
    monkeypatch.setitem(sys.modules, "pytds.login", fake.login)
    data = json.loads(files.config.read_text(encoding="utf-8"))
    del data["pm_user"]
    files.config.write_text(json.dumps({**data, "pm_windows_auth": True}), encoding="utf-8")
    assert m.pm_connect(load_config(files.config), "", tls=False)() == "conn"
    assert auths == [{"server_name": "pmhost", "port": 1433}]              # current Windows account: no name, no password
    assert "user" not in calls[0] and "password" not in calls[0] and isinstance(calls[0]["auth"], FakeSspi)
    assert (calls[0]["dsn"], calls[0]["database"], calls[0]["port"], calls[0]["autocommit"]) == ("pmhost", "PM", 1433, True)


def test_check_with_windows_auth_accepts_secrets_without_pm_password(files, monkeypatch, capsys):
    data = json.loads(files.config.read_text(encoding="utf-8"))
    del data["pm_user"]
    files.config.write_text(json.dumps({**data, "pm_windows_auth": True}), encoding="utf-8")
    files.secrets.write_text("".join(f"{k}={v}\n" for k, v in SECRETS.items() if k != "PM_PASSWORD"), encoding="utf-8")
    _fake_runtime(monkeypatch)
    assert m.main(["check", "--config", str(files.config), "--secrets", str(files.secrets)]) == 0
    assert _lines(capsys)[:2] == ["PASS config", "PASS secrets"]


def test_check_pm_failure_names_the_error_type(files, monkeypatch, capsys):
    _fake_runtime(monkeypatch, pm=FakePm(PmSourceError("PM_PERMISSION_CHECK_FAILED", "*", "LoginError")))
    m.main(["check", "--config", str(files.config), "--secrets", str(files.secrets)])
    assert "FAIL pm_read_only PM_PERMISSION_CHECK_FAILED LoginError" in _lines(capsys)


def test_check_config_error_names_the_key_and_does_not_blame_the_secrets(files, monkeypatch, capsys):
    _with(files, pm_windowsauth=True)                                    # a misspelt key
    files.secrets.write_text("".join(f"{k}={v}\n" for k, v in SECRETS.items() if k != "PM_PASSWORD"), encoding="utf-8")
    _fake_runtime(monkeypatch)
    assert m.main(["check", "--config", str(files.config), "--secrets", str(files.secrets)]) == 2
    assert _lines(capsys)[:2] == ["FAIL config CONFIG_UNKNOWN_KEY pm_windowsauth", "PASS secrets"]


# ---------- start-up and console output ----------

def test_start_up_line_says_where_the_agent_is_connected(files, monkeypatch):
    _fake_runtime(monkeypatch)
    (files.state).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(m, "run_forever", lambda *a, **k: None)
    assert m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)]) == 0
    text = (files.state / "agent.log").read_text(encoding="utf-8")
    assert "agent_started client=acme bucket=acme-sync pm=pmhost/PM pm_login=sql ehr=test.world window=19:00-06:00" in text
    assert f"version={m.AGENT_VERSION} " in text and m.AGENT_VERSION.count(".") == 2       # the semantic version string
    assert not [v for v in SECRETS.values() if v in text]


class _Tty:
    def __init__(self):
        self.lines: list[str] = []

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.lines.append(text)
        return len(text)

    def flush(self) -> None:
        pass


def test_console_gets_the_same_lines_only_when_there_is_a_console(files, monkeypatch):
    _fake_runtime(monkeypatch)
    monkeypatch.setattr(m, "run_forever", lambda *a, **k: None)
    tty = _Tty()
    monkeypatch.setattr(sys, "stderr", tty)
    assert m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)]) == 0
    shown = "".join(tty.lines)
    assert "agent_started client=acme" in shown and "log_file=" in shown
    monkeypatch.setattr(sys, "stderr", None)                # pythonw (the scheduled task): no console at all
    assert m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)]) == 0


# ---------- is-running (used by 6_restart.cmd)
def test_agent_running_follows_the_lock(tmp_path):
    lock = tmp_path / "agent.lock"
    assert m.agent_running(lock) is False                      # no lock file yet
    with m.single_instance(lock):
        assert m.agent_running(lock) is True
    assert m.agent_running(lock) is False


def test_is_running_command_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    lock = tmp_path / "oregon_sync" / "agent.lock"
    assert m.main(["is-running"]) == 1 and "not running" in capsys.readouterr().out
    with m.single_instance(lock):
        assert m.main(["is-running"]) == 0 and "running" in capsys.readouterr().out


def test_build_runtime_wires_the_documents_bucket_option(files, monkeypatch):
    st = m.clinical_extract.st
    monkeypatch.setattr(st, "TNS_ALIAS", st.TNS_ALIAS)
    runtime = m.build_runtime(load_config(files.config), load_secrets(files.secrets))
    try:
        assert runtime.ctx.config_bucket == "acme-sync" and runtime.ctx.document_uploader is None
        prod = runtime.ctx.uploader_for("slh-rpa")
        assert prod._bucket == "slh-rpa" and prod._s3 is runtime.ctx.uploader._s3     # same client, timeouts, retries
    finally:
        runtime.close()
