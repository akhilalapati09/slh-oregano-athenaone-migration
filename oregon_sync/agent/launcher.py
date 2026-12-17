"""Stable launcher of the sync agent: what the scheduled task (and the Run-key fallback) starts. It lives in the fixed bundle
root, which updates never touch, and starts the agent from the version named in the pointer file:

    <root>\\current.json             {"current": "2.0.1", "previous": "2.0.0"}   (previous null = the root bundle)
    <root>\\versions\\<version>\\     a complete agent bundle installed by update_agent (oregon_sync/agent/updater.py)
    pythonw -m oregon_sync.agent.launcher          # run from <root>: start the current version, watch it, roll back
    py -m oregon_sync.agent.launcher where         # print the folder the agent runs from (2_check.cmd uses it)

No pointer (every install before the first update) = the root bundle, exactly as before. The agent is started as
`pythonw -m oregon_sync.agent.main run` with that folder as working folder and a fresh launch id in OREGON_SYNC_LAUNCH_ID;
once it logs agent_started it writes %LOCALAPPDATA%\\oregon_sync\\agent.started with that id. If it exits first or no
marker appears within START_TIMEOUT_S, the start failed: the pointer goes back to the previous version (rollback; logged
update_rolled_back) and that one is started; the root bundle failing ends the launcher. When the agent exits with
RESTART_EXIT (it switched the pointer in update_agent) the launcher starts the new current version; any other exit code ends
the launcher with that code (4_stop.cmd -> 0). A STOP file means: start nothing, change nothing.

Standard library plus config / agent_release / version only (no boto3, no drivers), so it starts even when the agent's packages are
broken. Logs to %LOCALAPPDATA%\\oregon_sync\\launcher.log (versions and codes only). The decisions are pure functions
(read_pointer, agent_dir, rollback); processes, clock and the agent lock are injected so the loop is tested without them."""
from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from oregon_sync.agent.config import local_app_dir
from oregon_sync.agent.version import AGENT_VERSION
from oregon_sync.common.agent_release import is_release_version

POINTER, VERSIONS = "current.json", "versions"
STARTED_FILE = "agent.started"
LAUNCH_ENV = "OREGON_SYNC_LAUNCH_ID"
RESTART_EXIT = 3                    # the agent's exit code after a successful update_agent: start the new version
START_TIMEOUT_S = 180               # agent_started must be logged within this (imports + config + AWS client set-up)
LOCK_WAIT_S = 120                   # the previous agent process may still be releasing agent.lock
POLL_S = 2
MAX_STARTS = 6                      # per launcher run: restarts and rollbacks together
AGENT_ARGS = ("-m", "oregon_sync.agent.main", "run")
LOG_BYTES, LOG_BACKUPS = 1 << 20, 2

log = logging.getLogger("oregon_sync.launcher")


@dataclass(frozen=True)
class Pointer:
    current: str | None = None      # None = the root bundle
    previous: str | None = None


# ---------- pointer and folders (pure / file only)

def _version_or_none(value: object) -> str | None:
    if value is None or is_release_version(value):
        return value  # type: ignore[return-value]
    raise ValueError("version")


def read_pointer(root: Path) -> Pointer:
    """The pointer in <root>/current.json; missing or unreadable = Pointer() (the root bundle)."""
    try:
        raw = json.loads((root / POINTER).read_text(encoding="utf-8"))
        return Pointer(_version_or_none(raw["current"]), _version_or_none(raw.get("previous")))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return Pointer()


def write_pointer(root: Path, pointer: Pointer) -> None:
    """Atomic: written to a temp file, flushed, then os.replace'd over current.json (a reader sees old or new, never half)."""
    tmp = root / f"{POINTER}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"current": pointer.current, "previous": pointer.previous}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, root / POINTER)
    finally:
        tmp.unlink(missing_ok=True)


def install_root(bundle_dir: Path) -> Path:
    """The fixed root of an install: <root> for <root>/versions/<version>, else the folder itself."""
    return bundle_dir.parent.parent if release_of(bundle_dir) else bundle_dir


def release_of(bundle_dir: Path) -> str | None:
    """The release a bundle folder holds: its name when it is <root>/versions/<version>, else None (the root bundle)."""
    return bundle_dir.name if bundle_dir.parent.name == VERSIONS and is_release_version(bundle_dir.name) else None


def version_of(bundle_dir: Path) -> str:
    """The agent version a bundle folder runs: the release folder's name, else (the root bundle) its own AGENT_VERSION."""
    return release_of(bundle_dir) or AGENT_VERSION


def agent_dir(root: Path, pointer: Pointer) -> Path:
    """versions/<current> when it holds an agent, else the root bundle."""
    if pointer.current:
        folder = root / VERSIONS / pointer.current
        if (folder / "oregon_sync" / "agent" / "main.py").is_file():
            return folder
    return root


def rollback(pointer: Pointer) -> Pointer | None:
    """The pointer after the current version failed to start: the previous one (None = root); None when the root bundle
    itself failed (nothing to fall back to)."""
    return Pointer(pointer.previous, None) if pointer.current else None


def write_started(state_dir: Path, launch_id: str, release: str) -> None:
    """Called by the agent right after agent_started: tells the launcher that this launch came up."""
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / STARTED_FILE).write_text(json.dumps({"launch_id": launch_id, "release": release}), encoding="utf-8")


def started(state_dir: Path, launch_id: str) -> bool:
    try:
        return json.loads((state_dir / STARTED_FILE).read_text(encoding="utf-8")).get("launch_id") == launch_id
    except (OSError, ValueError, AttributeError):
        return False


def lock_free(path: Path) -> bool:
    """True when no agent holds agent.lock (same byte-range lock as main.single_instance; kept here so the launcher does
    not import the agent runtime)."""
    if not path.exists():
        return True
    with open(path, "a+b") as fh:
        fh.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            return False
    return True


# ---------- the launch loop

class Launcher:
    def __init__(self, root: Path, state_dir: Path, python: str, popen: Callable[..., Any] = subprocess.Popen,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 lock_free: Callable[[Path], bool] = lock_free):
        self._root, self._state, self._python = root, state_dir, python
        self._popen, self._clock, self._sleep, self._lock_free = popen, clock, sleep, lock_free

    def run(self) -> int:
        for _ in range(MAX_STARTS):
            if self._stopped():
                log.info("launcher_not_started reason=STOP")
                return 1
            if not self._wait_for_lock():
                log.warning("launcher_not_started reason=ALREADY_RUNNING")
                return 1
            pointer = read_pointer(self._root)
            folder = agent_dir(self._root, pointer)
            if pointer.current and folder == self._root:
                log.warning("pointer_version_missing release=%s using=root", pointer.current)
            release = release_of(folder) or "root"
            proc, outcome = self._start(folder)
            if outcome != "started":
                if self._stopped():
                    return 1
                target = rollback(pointer) if folder != self._root else None
                if target is None:
                    log.error("agent_start_failed release=%s reason=%s", release, outcome)
                    return int(outcome[5:]) if outcome.startswith("EXIT_") else 1
                write_pointer(self._root, target)
                log.warning("update_rolled_back from=%s to=%s reason=%s", release, target.current or "root", outcome)
                continue
            log.info("agent_running release=%s", release)
            code = proc.wait()
            if code != RESTART_EXIT:
                log.info("agent_exited release=%s code=%s", release, code)
                return code
            log.info("agent_restart_for_update release=%s", release)
        log.error("launcher_gave_up starts=%d", MAX_STARTS)
        return 1

    def _stopped(self) -> bool:
        return (self._state / "STOP").exists()

    def _wait_for_lock(self) -> bool:
        deadline = self._clock() + LOCK_WAIT_S
        while not self._lock_free(self._state / "agent.lock"):
            if self._clock() >= deadline:
                return False
            self._sleep(POLL_S)
        return True

    def _start(self, folder: Path) -> tuple[Any, str]:
        """(process, outcome): "started", "EXIT_<code>" (exited before agent_started) or "NO_START_IN_<n>S" (killed)."""
        launch_id = secrets.token_hex(16)
        (self._state / STARTED_FILE).unlink(missing_ok=True)
        env = {**os.environ, LAUNCH_ENV: launch_id}
        proc = self._popen([self._python, *AGENT_ARGS], cwd=folder, env=env, **_detach_flags())
        deadline = self._clock() + START_TIMEOUT_S
        while self._clock() < deadline:
            code = proc.poll()
            if started(self._state, launch_id):
                return proc, "started"
            if code is not None:
                return proc, f"EXIT_{code}"
            self._sleep(POLL_S)
        proc.kill()
        proc.wait()
        return proc, f"NO_START_IN_{START_TIMEOUT_S}S"


def _detach_flags() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _setup_logging(state_dir: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(state_dir / "launcher.log", maxBytes=LOG_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = install_root(Path(__file__).resolve().parents[2])
    if args == ["where"]:
        print(agent_dir(root, read_pointer(root)))
        return 0
    if args:
        print("usage: python -m oregon_sync.agent.launcher [where]", file=sys.stderr)
        return 2
    state_dir = local_app_dir()
    _setup_logging(state_dir)
    log.info("launcher_started root_version=%s current=%s", AGENT_VERSION, read_pointer(root).current or "root")
    return Launcher(root, state_dir, sys.executable).run()


if __name__ == "__main__":
    sys.exit(main())
