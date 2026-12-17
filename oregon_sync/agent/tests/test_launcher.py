"""Unit tests for oregon_sync/agent/launcher.py: the version pointer, which folder the agent starts from, the start watch and
the rollback to the previous version. Processes, clock and the agent lock are fakes; nothing is started.
   py -m pytest oregon_sync/agent/tests/test_launcher.py -q"""
from __future__ import annotations

import json
import logging
import os

import pytest

from oregon_sync.agent import launcher as la
from oregon_sync.agent.version import AGENT_VERSION

V1, V2 = "2.0.1", "2.1.0"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeProc:
    """starts: write the start marker on the first poll (the agent reached agent_started); exit_at_poll: poll() returns
    `code` from that poll on; wait() returns `final` (the agent's exit code after a normal life)."""

    def __init__(self, state_dir, starts=True, code=None, exit_at_poll=None, final=0):
        self.state_dir, self.starts, self.code, self.exit_at_poll, self.final = state_dir, starts, code, exit_at_poll, final
        self.polls, self.killed, self.env = 0, False, None

    def poll(self):
        self.polls += 1
        if self.starts and self.polls == 1:
            la.write_started(self.state_dir, self.env[la.LAUNCH_ENV], "x")
        if self.exit_at_poll is not None and self.polls >= self.exit_at_poll:
            return self.code
        return None

    def wait(self, timeout=None):
        return -9 if self.killed else self.final

    def kill(self):
        self.killed = True


class FakePopen:
    def __init__(self, procs):
        self.procs, self.calls = list(procs), []

    def __call__(self, args, cwd, env, **kw):
        proc = self.procs.pop(0)
        proc.env = env
        self.calls.append((list(args), cwd))
        return proc


@pytest.fixture
def box(tmp_path):
    root, state = tmp_path / "agent", tmp_path / "local" / "oregon_sync"
    root.mkdir()
    state.mkdir(parents=True)
    return root, state


def _install(root, version):
    main = root / la.VERSIONS / version / "oregon_sync" / "agent" / "main.py"
    main.parent.mkdir(parents=True)
    main.write_text("", encoding="utf-8")
    return main.parents[2]


def _launcher(root, state, procs, lock_free=lambda path: True):
    clock = Clock()
    popen = FakePopen(procs)
    return la.Launcher(root, state, "pythonw.exe", popen=popen, clock=clock, sleep=clock.sleep, lock_free=lock_free), popen


# ---------- pointer and folders
def test_pointer_roundtrip_and_missing_or_bad_pointer_reads_as_root(box):
    root, _ = box
    assert la.read_pointer(root) == la.Pointer()
    la.write_pointer(root, la.Pointer(V2, V1))
    assert la.read_pointer(root) == la.Pointer(V2, V1)
    assert json.loads((root / la.POINTER).read_text(encoding="utf-8")) == {"current": V2, "previous": V1}
    for bad in ("{", "[]", '{"current": "../x", "previous": null}', '{"current": 5}', '{"current": "20261202.1"}'):
        (root / la.POINTER).write_text(bad, encoding="utf-8")
        assert la.read_pointer(root) == la.Pointer()


def test_pointer_write_is_atomic(box, monkeypatch):
    root, _ = box
    la.write_pointer(root, la.Pointer(V1, None))

    def broken_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(la.os, "replace", broken_replace)
    with pytest.raises(OSError):
        la.write_pointer(root, la.Pointer(V2, V1))
    assert la.read_pointer(root) == la.Pointer(V1, None)            # the old pointer is intact
    assert [p.name for p in root.iterdir()] == [la.POINTER]          # no temp file left behind


def test_install_root_and_release_of(tmp_path):
    root = tmp_path / "agent"
    assert la.install_root(root) == root and la.release_of(root) is None
    version_dir = root / la.VERSIONS / V2
    assert la.install_root(version_dir) == root and la.release_of(version_dir) == V2
    odd = root / la.VERSIONS / "notes"
    assert la.install_root(odd) == odd and la.release_of(odd) is None
    dated = root / la.VERSIONS / "20261202.1"                         # folder names are semantic versions only
    assert la.release_of(dated) is None


def test_version_of_is_the_folder_name_or_the_root_bundles_own_agent_version(tmp_path):
    root = tmp_path / "agent"
    assert la.version_of(root) == AGENT_VERSION
    assert la.version_of(root / la.VERSIONS / "2.0.1") == "2.0.1"
    assert la.version_of(root / la.VERSIONS / "2.10.0") == "2.10.0"


def test_agent_dir_follows_the_pointer_and_falls_back_to_root(box):
    root, _ = box
    assert la.agent_dir(root, la.Pointer()) == root
    assert la.agent_dir(root, la.Pointer(V2, None)) == root           # pointer to a missing folder: the root bundle
    folder = _install(root, V2)
    assert la.agent_dir(root, la.Pointer(V2, None)) == folder


def test_rollback_target():
    assert la.rollback(la.Pointer(V2, V1)) == la.Pointer(V1, None)
    assert la.rollback(la.Pointer(V2, None)) == la.Pointer(None, None)
    assert la.rollback(la.Pointer()) is None                          # the root bundle failed: nothing to fall back to


def test_started_marker_matches_the_launch_id_only(box):
    _, state = box
    assert not la.started(state, "abc")
    la.write_started(state, "abc", V2)
    assert la.started(state, "abc") and not la.started(state, "other")


# ---------- the launcher
def test_no_pointer_runs_the_root_bundle_as_today(box):
    root, state = box
    launcher, popen = _launcher(root, state, [FakeProc(state, final=0)])
    assert launcher.run() == 0
    [(args, cwd)] = popen.calls
    assert args == ["pythonw.exe", "-m", "oregon_sync.agent.main", "run"] and cwd == root
    assert not (root / la.POINTER).exists()


def test_pointer_picks_the_current_version_and_sets_the_launch_id(box):
    root, state = box
    folder = _install(root, V2)
    la.write_pointer(root, la.Pointer(V2, None))
    proc = FakeProc(state, final=0)
    launcher, popen = _launcher(root, state, [proc])
    assert launcher.run() == 0
    assert popen.calls[0][1] == folder and len(proc.env[la.LAUNCH_ENV]) >= 16


def test_restart_exit_code_starts_the_new_current_version(box, caplog):
    root, state = box
    folder = _install(root, V2)

    class Updates(FakeProc):
        def wait(self, timeout=None):
            la.write_pointer(root, la.Pointer(V2, None))             # what update_agent did before exiting
            return la.RESTART_EXIT

    launcher, popen = _launcher(root, state, [Updates(state), FakeProc(state, final=0)])
    with caplog.at_level(logging.INFO, logger=la.log.name):
        assert launcher.run() == 0
    assert [cwd for _, cwd in popen.calls] == [root, folder]
    assert any("agent_restart" in m for m in caplog.messages)


def test_new_version_exiting_at_start_rolls_back_to_the_previous_version(box, caplog):
    root, state = box
    _install(root, V2)
    old = _install(root, V1)
    la.write_pointer(root, la.Pointer(V2, V1))
    launcher, popen = _launcher(root, state, [FakeProc(state, starts=False, code=2, exit_at_poll=1), FakeProc(state)])
    with caplog.at_level(logging.INFO, logger=la.log.name):
        assert launcher.run() == 0
    assert popen.calls[1][1] == old and la.read_pointer(root) == la.Pointer(V1, None)
    assert any(f"update_rolled_back from={V2} to={V1} reason=EXIT_2" in m for m in caplog.messages)


def test_new_version_never_reaching_started_is_killed_and_rolled_back_to_root(box, caplog):
    root, state = box
    _install(root, V2)
    la.write_pointer(root, la.Pointer(V2, None))
    hung = FakeProc(state, starts=False)
    launcher, popen = _launcher(root, state, [hung, FakeProc(state)])
    with caplog.at_level(logging.INFO, logger=la.log.name):
        assert launcher.run() == 0
    assert hung.killed and popen.calls[1][1] == root and la.read_pointer(root) == la.Pointer()
    assert any(f"update_rolled_back from={V2} to=root reason=NO_START_IN_{la.START_TIMEOUT_S}S" in m for m in caplog.messages)


def test_root_bundle_failing_at_start_is_reported_and_nothing_is_changed(box, caplog):
    root, state = box
    launcher, popen = _launcher(root, state, [FakeProc(state, starts=False, code=2, exit_at_poll=1)])
    with caplog.at_level(logging.INFO, logger=la.log.name):
        assert launcher.run() == 2
    assert len(popen.calls) == 1 and not (root / la.POINTER).exists()
    assert any("agent_start_failed release=root reason=EXIT_2" in m for m in caplog.messages)


def test_stop_file_means_no_start_and_no_rollback(box):
    root, state = box
    (state / "STOP").touch()
    launcher, popen = _launcher(root, state, [])
    assert launcher.run() == 1 and popen.calls == []


def test_a_start_failure_caused_by_stop_does_not_roll_back(box):
    root, state = box
    _install(root, V2)
    la.write_pointer(root, la.Pointer(V2, V1))

    class Stopped(FakeProc):
        def poll(self):
            (state / "STOP").touch()                                   # operator pressed stop while it started
            return 1

    launcher, _ = _launcher(root, state, [Stopped(state, starts=False)])
    assert launcher.run() == 1 and la.read_pointer(root) == la.Pointer(V2, V1)


def test_waits_for_the_old_agent_to_release_the_lock(box):
    root, state = box
    answers = iter([False, False, True])
    launcher, popen = _launcher(root, state, [FakeProc(state)], lock_free=lambda path: next(answers))
    assert launcher.run() == 0 and len(popen.calls) == 1


def test_gives_up_when_another_agent_keeps_the_lock(box, caplog):
    root, state = box
    launcher, popen = _launcher(root, state, [], lock_free=lambda path: False)
    with caplog.at_level(logging.INFO, logger=la.log.name):
        assert launcher.run() == 1
    assert popen.calls == [] and any("reason=ALREADY_RUNNING" in m for m in caplog.messages)


def test_restarts_are_bounded(box):
    root, state = box
    procs = [FakeProc(state, final=la.RESTART_EXIT) for _ in range(la.MAX_STARTS)]
    launcher, popen = _launcher(root, state, procs)
    assert launcher.run() == 1 and len(popen.calls) == la.MAX_STARTS


def test_lock_free_follows_a_held_lock(tmp_path):
    from oregon_sync.agent.main import single_instance
    path = tmp_path / "agent.lock"
    assert la.lock_free(path)
    with single_instance(path):
        assert not la.lock_free(path)
    assert la.lock_free(path)


def test_launcher_imports_only_the_standard_library_and_light_modules():
    """The launcher stays in the fixed bundle root and must start even if the agent's packages are broken."""
    import subprocess
    import sys
    code = ("import sys, oregon_sync.agent.launcher; "
            "print(sorted(m for m in ('boto3', 'botocore', 'oracledb', 'pytds', 'ehr_bridge') if m in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=os.path.dirname(os.path.dirname(os.path.dirname(la.__file__))))
    assert out.stdout.strip() == "[]"
