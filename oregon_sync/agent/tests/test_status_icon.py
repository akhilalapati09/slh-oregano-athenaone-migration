"""The status icon for an agent that runs without a desktop (24x7 task): the agent writes status.json, a small program in the
signed-in user's session shows it next to the clock.
   py -m pytest oregon_sync/agent/tests/test_status_icon.py -q"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from oregon_sync.agent import status_icon as si
from oregon_sync.agent.tray import TrayStatus


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


# ---------- the agent side: status.json

def test_status_file_holds_the_colour_and_hover_text_of_the_agent(tmp_path):
    status, path = TrayStatus("3.5.3"), tmp_path / "status.json"
    writer = si.StatusFile(status, path, now=Clock())
    writer.write()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["color"] == "grey" and data["tooltip"].startswith("SmartLink Health | Oregon Sync Agent v3.5.3")
    assert data["written"] == 1_000_000.0 and data["pid"] == os.getpid()


def test_status_file_follows_every_change(tmp_path):
    status, path = TrayStatus("3.5.3"), tmp_path / "status.json"
    si.StatusFile(status, path, now=Clock()).follow()
    status.connected()
    assert json.loads(path.read_text(encoding="utf-8"))["color"] == "green"
    status.busy("encounter_run")
    assert json.loads(path.read_text(encoding="utf-8"))["color"] == "blue"


def test_status_file_is_replaced_whole_and_leaves_no_temp_file(tmp_path):
    status, path = TrayStatus("3.5.3"), tmp_path / "status.json"
    writer = si.StatusFile(status, path, now=Clock())
    writer.write()
    writer.write()
    assert [p.name for p in tmp_path.iterdir()] == ["status.json"]


def test_a_failing_write_never_stops_the_agent(tmp_path):
    status = TrayStatus("3.5.3")
    writer = si.StatusFile(status, tmp_path / "missing_folder" / "status.json", now=Clock())
    writer.write()                                                     # no exception
    writer.follow()
    status.connected()


def test_closing_marks_the_agent_stopped(tmp_path):
    status, path = TrayStatus("3.5.3"), tmp_path / "status.json"
    writer = si.StatusFile(status, path, now=Clock(), every_s=3600)
    writer.start()
    writer.close()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["color"] == "grey" and "stopped" in data["tooltip"]


# ---------- the icon side: what to show

def _data(color="green", written=1_000_000.0):
    return {"color": color, "tooltip": "SmartLink Health | Oregon Sync Agent v3.5.3\nwaiting for commands", "written": written}


def test_view_shows_what_the_running_agent_wrote():
    assert si.view(_data(), now=1_000_010.0, running=True) == ("green", _data()["tooltip"])


def test_view_is_red_when_the_agent_is_not_running():
    color, tip = si.view(_data(), now=1_000_010.0, running=False)
    assert color == "red" and "NOT running" in tip


def test_view_is_red_when_the_status_is_too_old():
    color, tip = si.view(_data(written=1_000_000.0), now=1_000_000.0 + si.STALE_S + 1, running=True)
    assert color == "red" and "not answering" in tip


def test_view_is_red_without_a_status_file():
    color, tip = si.view(None, now=1_000_000.0, running=True)
    assert color == "red" and "not answering" in tip


def test_view_refuses_an_unknown_colour():
    assert si.view(_data(color="purple"), now=1_000_010.0, running=True)[0] == "red"


def test_view_tooltip_fits_the_windows_limit():
    long = {**_data(), "tooltip": "x" * 500}
    assert len(si.view(long, now=1_000_010.0, running=True)[1]) <= 127


def test_file_status_tells_listeners_only_when_the_view_changes(tmp_path):
    path, lock = tmp_path / "status.json", tmp_path / "agent.lock"
    path.write_text(json.dumps(_data()), encoding="utf-8")
    clock, running = Clock(1_000_010.0), [True]
    view = si.FileStatus(path, lock, now=clock, is_running=lambda _: running[0])
    calls = []
    view.listen(lambda: calls.append(view.color))
    view.poll()
    view.poll()
    running[0] = False
    view.poll()
    assert calls == ["green", "red"] and "NOT running" in view.tooltip()


def test_file_status_stop_creates_the_stop_file(tmp_path):
    view = si.FileStatus(tmp_path / "status.json", tmp_path / "agent.lock", now=Clock(), is_running=lambda _: True)
    view.request_stop(tmp_path / "STOP")
    assert (tmp_path / "STOP").exists() and view.color == "grey"


# ---------- autostart at sign-in

def test_autostart_command_runs_the_current_version_from_the_root(tmp_path):
    root = tmp_path / "oregon_sync_agent"
    (root / "versions" / "9.9.9" / "oregon_sync" / "agent").mkdir(parents=True)
    (root / "current.json").write_text(json.dumps({"current": "9.9.9", "previous": None}), encoding="utf-8")
    command = si.autostart_command(root, sys.executable)
    assert command.startswith(f'"{sys.executable}" -c ')
    code = command.split(" -c ", 1)[1].strip('"').replace('\\"', '"')
    probe = code.replace("runpy.run_module", "print(os.getcwd());(lambda *a, **k: None)")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout.strip()
    assert Path(out) == root / "versions" / "9.9.9"


def test_autostart_command_runs_the_root_bundle_without_a_pointer(tmp_path):
    command = si.autostart_command(tmp_path, sys.executable)
    code = command.split(" -c ", 1)[1].strip('"').replace('\\"', '"')
    probe = code.replace("runpy.run_module", "print(os.getcwd());(lambda *a, **k: None)")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True).stdout.strip()
    assert Path(out) == tmp_path


class FakeRegistry:
    HKEY_CURRENT_USER, KEY_SET_VALUE, REG_SZ = "HKCU", 2, 1

    def __init__(self):
        self.values: dict[str, str] = {}

    def OpenKey(self, root, sub, reserved=0, access=0):           # noqa: N802 - winreg's names
        assert root == "HKCU" and sub == si.RUN_KEY
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def SetValueEx(self, key, name, reserved, kind, value):         # noqa: N802
        self.values[name] = value

    def DeleteValue(self, key, name):                                # noqa: N802
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


def test_install_and_uninstall_the_sign_in_entry(tmp_path):
    reg = FakeRegistry()
    si.install(tmp_path, "pythonw.exe", reg=reg)
    assert si.RUN_VALUE in reg.values and "status_icon" in reg.values[si.RUN_VALUE]
    si.uninstall(reg=reg)
    si.uninstall(reg=reg)                                              # a second removal is fine
    assert reg.values == {}


# ---------- the scripts in the bundle

@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    from oregon_sync import build_agent_bundle as bb
    return bb.build(tmp_path_factory.mktemp("dist"), today="2026-12-17 10:00")[0]


def test_status_icon_cmd_installs_and_starts_the_icon(bundle):
    text = (bundle / "8_status_icon.cmd").read_text(encoding="utf-8")
    assert "oregon_sync.agent.status_icon install" in text and "oregon_sync.agent.status_icon run" in text
    assert 'if /i "%%~nxI"=="versions"' in text                     # the entry points at the fixed root folder


def test_always_on_cmd_also_sets_up_the_icon(bundle):
    text = (bundle / "7_always_on.cmd").read_text(encoding="utf-8")
    assert text.index("oregon_sync.agent.status_icon install") > text.index("if errorlevel 1 goto :refused")


@pytest.mark.parametrize("name", ["3_install_task.cmd", "5_uninstall.cmd"])
def test_logon_task_and_uninstall_remove_the_icon_entry(bundle, name):
    assert f"/v {si.RUN_VALUE}" in (bundle / name).read_text(encoding="utf-8")
