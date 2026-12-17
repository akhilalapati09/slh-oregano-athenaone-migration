"""The agent side of a self-update end to end in one process: update_agent is answered (journal -> result -> delete) BEFORE
the agent exits with launcher.RESTART_EXIT, a redelivered update_agent is answered from the journal and never re-run, the
start marker tells the launcher the agent came up, and `selfcheck` is what the updater runs on a new version. AWS, the
databases and the updater are fakes.
   py -m pytest oregon_sync/agent/tests/test_self_update.py -q"""
from __future__ import annotations

import json
import logging
import types

import pytest

from oregon_sync.agent import launcher as la
from oregon_sync.agent import main as m
from oregon_sync.agent import updater as up
from oregon_sync.agent.handlers import REGISTRY, AgentContext
from oregon_sync.agent.journal import Journal
from oregon_sync.agent.loop import Message, run_once
from oregon_sync.common.protocol import Command, decode_result, encode

V2 = "2.0.1"
SECRETS = {"AWS_ACCESS_KEY_ID": "AKIATESTPATIENT0001", "AWS_SECRET_ACCESS_KEY": "s3cr3t-TESTPATIENT/value",
           "PM_PASSWORD": "pm-pw-TESTPATIENT", "EHR_PASSWORD": "ehr-pw-TESTPATIENT"}
UPDATE = encode(Command("upd-20261202-1", "updates", "update_agent", {"version": V2}, "2026-12-02T10:00:00Z"))


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.delenv(la.LAUNCH_ENV, raising=False)
    config = {"client": "acme", "region": "us-east-1", "bucket": "acme-sync", "command_queue_url": "https://sqs/1/cmd",
              "result_queue_url": "https://sqs/1/res", "pm_server": "pmhost", "pm_database": "PM", "pm_user": "reader",
              "ehr_tns_alias": "test.world", "pm_allow_unencrypted": True, "work_dir": str(tmp_path / "work")}
    config_path = tmp_path / "agent_config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    secrets_path = tmp_path / ".env.config"
    secrets_path.write_text("".join(f"{k}={v}\n" for k, v in SECRETS.items()), encoding="utf-8")
    return types.SimpleNamespace(config=config_path, secrets=secrets_path, state=tmp_path / "local" / "oregon_sync",
                                 tmp=tmp_path)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(m.tray, "start_tray", lambda status, on_open_logs, on_stop: types.SimpleNamespace(close=lambda: None))
    root = logging.getLogger()
    before = list(root.handlers)
    yield
    for handler in [x for x in root.handlers if x not in before]:
        root.removeHandler(handler)
        handler.close()


class FakeUpdater:
    def __init__(self, events):
        self.events, self.calls = events, []

    def install(self, version):
        self.calls.append(version)
        self.events.append("install")
        return up.Installed("2.0.0", version, False)


class FakeSqs:
    """Delivers UPDATE once; a second receive means the agent did not stop after the update (STOP ends the test then)."""

    def __init__(self, events, state):
        self.events, self.state, self.sent, self.receives = events, state, [], 0

    def receive_message(self, **kw):
        self.receives += 1
        if self.receives == 1:
            return {"Messages": [{"Body": UPDATE, "ReceiptHandle": "r1"}]}
        (self.state / "STOP").touch()
        return {}

    def send_message(self, QueueUrl, MessageBody):
        self.events.append("send_result")
        self.sent.append(MessageBody)

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.events.append("delete")

    def change_message_visibility(self, **kw):
        pass


def _fake_runtime(monkeypatch, files, events):
    sqs, updater = FakeSqs(events, files.state), FakeUpdater(events)

    def build(config, secrets, config_path=None):
        ctx = AgentContext(config.client, None, None, None, None, None, config.work_dir, config.window, lambda: None,
                           updater=updater, release="root")
        return m.Runtime(ctx, sqs, lambda: events.append("closed"))

    monkeypatch.setattr(m, "build_runtime", build)
    spawned = []
    monkeypatch.setattr(m, "_spawn_launcher", lambda root: (events.append("spawn"), spawned.append(root)))
    return sqs, updater, spawned


def _run(files) -> int:
    return m.main(["run", "--config", str(files.config), "--secrets", str(files.secrets)])


def test_update_result_is_sent_and_journaled_before_the_agent_exits_for_the_restart(files, monkeypatch):
    events: list[str] = []
    sqs, _, _ = _fake_runtime(monkeypatch, files, events)
    monkeypatch.setenv(la.LAUNCH_ENV, "launch-1")
    assert _run(files) == la.RESTART_EXIT
    assert events == ["install", "send_result", "delete", "closed"]       # answered, then shut down; no spawn under the launcher
    assert sqs.receives == 1 and not (files.state / "STOP").exists()      # it stopped by itself after the update
    result = decode_result(sqs.sent[0])
    assert result.status == "ok" and result.data == {"old_version": "2.0.0", "new_version": V2}
    assert Journal(files.state / "journal.jsonl").get("upd-20261202-1") == sqs.sent[0]
    log_text = (files.state / "agent.log").read_text(encoding="utf-8")
    assert "agent_stopped reason=UPDATE" in log_text


def test_without_the_launcher_the_agent_starts_it_before_exiting(files, monkeypatch):
    events: list[str] = []
    _, _, spawned = _fake_runtime(monkeypatch, files, events)
    assert _run(files) == la.RESTART_EXIT
    assert events[-2:] == ["closed", "spawn"] and spawned == [la.install_root(up.BUNDLE_DIR)]


def test_start_marker_is_written_for_the_launcher(files, monkeypatch):
    events: list[str] = []
    _fake_runtime(monkeypatch, files, events)
    monkeypatch.setenv(la.LAUNCH_ENV, "launch-7")
    _run(files)
    assert la.started(files.state, "launch-7")


def test_no_start_marker_without_a_launch_id(files, monkeypatch):
    _fake_runtime(monkeypatch, files, [])
    _run(files)
    assert not (files.state / la.STARTED_FILE).exists()


class ListQueue:
    def __init__(self, bodies):
        self.bodies, self.results, self.deleted = list(bodies), [], []

    def receive(self, wait_s):
        return [Message(self.bodies.pop(0), f"r{len(self.bodies)}")] if self.bodies else []

    def delete(self, receipt):
        self.deleted.append(receipt)

    def extend(self, receipt, seconds):
        pass

    def send_result(self, body):
        self.results.append(body)


def test_a_redelivered_update_after_the_restart_is_answered_from_the_journal(tmp_path):
    journal_path = tmp_path / "journal.jsonl"
    events: list[str] = []
    updater = FakeUpdater(events)
    ctx = AgentContext("acme", None, None, None, None, None, tmp_path / "work", None, lambda: None, updater=updater)
    first = ListQueue([UPDATE])
    assert run_once(first, Journal(journal_path), ctx, REGISTRY) == "done"
    # the new version starts with a fresh process: new context, journal re-read from disk, same message delivered again
    ctx2 = AgentContext("acme", None, None, None, None, None, tmp_path / "work", None, lambda: None, updater=updater)
    again = ListQueue([UPDATE])
    assert run_once(again, Journal(journal_path), ctx2, REGISTRY) == "replayed"
    assert updater.calls == [V2] and again.results == first.results and not ctx2.restart_requested


# ---------- selfcheck (run by the updater on the new version)
def test_selfcheck_builds_the_runtime_and_reports_its_folder(files, monkeypatch, capsys):
    closed = []

    def build(config, secrets, config_path=None):
        ctx = AgentContext(config.client, None, None, None, None, None, config.work_dir, config.window, lambda: None)
        return m.Runtime(ctx, None, lambda: closed.append(True))

    monkeypatch.setattr(m, "build_runtime", build)
    assert m.main(["selfcheck", "--config", str(files.config), "--secrets", str(files.secrets)]) == 0
    out = capsys.readouterr().out.strip()
    assert out == f"{up.SELFCHECK_OK} {up.BUNDLE_DIR}" and closed == [True]
    assert not [v for v in SECRETS.values() if v in out]


def test_selfcheck_stops_a_version_whose_pdf_fonts_are_missing(files, monkeypatch, capsys):
    def missing():
        raise m.note_pdf.FontsMissing("FONT_MISSING:arial.ttf")
    monkeypatch.setattr(m.note_pdf, "check_fonts", missing)
    assert m.main(["selfcheck", "--config", str(files.config), "--secrets", str(files.secrets)]) == 1
    assert capsys.readouterr().out.strip() == "SELFCHECK_FAIL PDF_FONT_MISSING"


def test_selfcheck_failure_prints_a_code_only(files, monkeypatch, capsys):
    def build(config, secrets, config_path=None):
        raise ImportError("No module named oracledb TESTPATIENT")

    monkeypatch.setattr(m, "build_runtime", build)
    assert m.main(["selfcheck", "--config", str(files.config), "--secrets", str(files.secrets)]) == 1
    assert capsys.readouterr().out.strip() == "SELFCHECK_FAIL ImportError"
    assert m.main(["selfcheck", "--config", str(files.tmp / "missing.json"), "--secrets", str(files.secrets)]) == 2
    assert "SELFCHECK_FAIL CONFIG_MISSING" in capsys.readouterr().out
