"""The tray icon for an agent that runs without a desktop (7_always_on.cmd: the task runs while nobody is signed in, so the
agent's own icon has no screen to appear on).

Agent side (Observer on TrayStatus): StatusFile writes %LOCALAPPDATA%\\oregon_sync\\status.json - colour, hover text, time,
process id; no data - on every change and every 30 seconds, replaced whole (temp file + os.replace).
Icon side: a small program in the signed-in user's session reads it every few seconds and shows it with the same icon and
menu as the agent's own tray (WindowsTray). Red "agent NOT running" while nobody holds agent.lock; red "not answering" when
status.json is older than STALE_S (agent hung, or an older agent that writes no status file).

    py -m oregon_sync.agent.status_icon run                 # show the icon (8_status_icon.cmd starts it)
    py -m oregon_sync.agent.status_icon install <root>      # start it at every sign-in (HKCU ...\\Run, value RUN_VALUE)
    py -m oregon_sync.agent.status_icon uninstall           # remove that entry (3_install_task.cmd, 5_uninstall.cmd)

The sign-in entry reads <root>\\current.json each time, so the icon always runs the current version's code after an update.
Nothing here can stop or slow the agent: every failure is logged by class name and ignored."""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from oregon_sync.agent import tray
from oregon_sync.agent.config import local_app_dir
from oregon_sync.agent.launcher import lock_free

log = logging.getLogger(__name__)

STATUS_FILE, LOCK_FILE, ICON_LOCK, STOP_FILE = "status.json", "agent.lock", "status_icon.lock", "STOP"
WRITE_EVERY_S = 30
STALE_S = 120
POLL_S = 5
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "OregonSyncAgentIcon"
HEAD = "SmartLink Health | Oregon Sync Agent"


# ---------- agent side

class StatusFile:
    """Writes the agent's TrayStatus to status.json: on every change (follow) and every `every_s` seconds (start)."""

    def __init__(self, status: tray.TrayStatus, path: Path, now: Callable[[], float] = time.time,
                 every_s: float = WRITE_EVERY_S):
        self._status, self._path, self._now, self._every_s = status, path, now, every_s
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._thread: threading.Thread | None = None

    def write(self, color: str | None = None, tooltip: str | None = None) -> None:
        try:
            data = {"color": color or self._status.color, "tooltip": tooltip or self._status.tooltip(),
                    "written": self._now(), "pid": os.getpid()}
            with self._lock:
                temp = self._path.with_name(self._path.name + ".tmp")
                temp.write_text(json.dumps(data), encoding="utf-8")
                os.replace(temp, self._path)
        except Exception as exc:  # noqa: BLE001 - the status file must never stop the agent
            log.debug("status_file_failed code=%s", type(exc).__name__)

    def follow(self) -> None:
        self._status.listen(self.write)

    def start(self) -> StatusFile:
        self.follow()
        self.write()
        self._thread = threading.Thread(target=self._beat, name="status-file", daemon=True)
        self._thread.start()
        return self

    def _beat(self) -> None:
        while not self._stop.wait(self._every_s):
            self.write()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2)
        self.write("grey", self._status.tooltip().split("\n")[0] + "\nstopped")


# ---------- icon side

def view(data: dict[str, Any] | None, now: float, running: bool) -> tuple[str, str]:
    """(colour, hover text) the icon shows for status.json content `data` (None = missing or unreadable)."""
    if not running:
        return "red", f"{HEAD}\nagent NOT running"
    written = data.get("written") if isinstance(data, dict) else None
    if not isinstance(written, (int, float)) or now - written > STALE_S:
        return "red", f"{HEAD}\nnot answering (no status for {STALE_S // 60}+ min)"
    color, tip = data.get("color"), str(data.get("tooltip") or HEAD)
    return (color if color in tray.COLORS else "red"), tip[:tray.TIP_CHARS]


class FileStatus:
    """What WindowsTray needs from a status (color, tooltip, listen, stopping), read from status.json + agent.lock."""

    def __init__(self, status_path: Path, lock_path: Path, now: Callable[[], float] = time.time,
                 is_running: Callable[[Path], bool] = lambda p: not lock_free(p)):
        self._status_path, self._lock_path, self._now, self._is_running = status_path, lock_path, now, is_running
        self._shown = ("grey", f"{HEAD}\nstarting")
        self._listeners: list[Callable[[], None]] = []

    @property
    def color(self) -> str:
        return self._shown[0]

    def tooltip(self) -> str:
        return self._shown[1]

    def listen(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def _show(self, shown: tuple[str, str]) -> None:
        if shown == self._shown:
            return
        self._shown = shown
        for listener in list(self._listeners):
            try:
                listener()
            except Exception as exc:  # noqa: BLE001 - one failing listener must not stop the icon
                log.debug("status_listener_failed code=%s", type(exc).__name__)

    def poll(self) -> None:
        try:
            data = json.loads(self._status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        self._show(view(data, self._now(), self._is_running(self._lock_path)))

    def stopping(self) -> None:
        self._show(("grey", f"{HEAD}\nstopping (STOP requested)"))

    def request_stop(self, stop_path: Path) -> None:
        stop_path.touch()
        self.stopping()


# ---------- sign-in entry

def autostart_command(root: Path, pythonw: str) -> str:
    """The HKCU Run command: picks the current version from <root>\\current.json at every sign-in, then runs the icon."""
    code = (f"import json,os,sys,runpy;r=r'{root}';p=os.path.join(r,'current.json');"
            "c=json.load(open(p)).get('current') if os.path.exists(p) else None;"
            "d=os.path.join(r,'versions',c) if c else r;os.chdir(d);sys.path.insert(0,d);"
            "runpy.run_module('oregon_sync.agent.status_icon',run_name='__main__',alter_sys=True)")
    return f'"{pythonw}" -c "{code}"'


def _winreg() -> Any:
    import winreg
    return winreg


def install(root: Path, pythonw: str, reg: Any = None) -> None:
    reg = reg or _winreg()
    with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
        reg.SetValueEx(key, RUN_VALUE, 0, reg.REG_SZ, autostart_command(root, pythonw))


def uninstall(reg: Any = None) -> None:
    reg = reg or _winreg()
    with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
        try:
            reg.DeleteValue(key, RUN_VALUE)
        except FileNotFoundError:
            pass


# ---------- the icon program

def _one_icon(path: Path) -> Any | None:
    """An open handle holding an exclusive lock on `path`, or None when another icon of this user already runs."""
    fh = open(path, "a+b")
    fh.seek(0)
    try:
        import msvcrt
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        return None
    return fh


def run(state: Path) -> int:
    held = _one_icon(state / ICON_LOCK)
    if held is None:
        return 0                                                       # an icon is already shown
    status = FileStatus(state / STATUS_FILE, state / LOCK_FILE)
    status.poll()
    icon = tray.WindowsTray(status, on_open_logs=lambda: os.startfile(state), on_stop=(state / STOP_FILE).touch)
    try:
        while icon.alive():
            time.sleep(POLL_S)
            status.poll()
    finally:
        icon.close()
        held.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    command = args[0] if args else "run"
    state = local_app_dir()
    state.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=state / "status_icon.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if command == "install" and len(args) == 2:
        pythonw = os.path.join(sys.exec_prefix, "pythonw.exe")
        install(Path(args[1]), pythonw)
        print(f"Status icon: starts at every sign-in (HKCU Run value {RUN_VALUE}).")
        return 0
    if command == "uninstall":
        uninstall()
        return 0
    if command == "run":
        return run(state)
    print("usage: python -m oregon_sync.agent.status_icon [run | install <root> | uninstall]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
