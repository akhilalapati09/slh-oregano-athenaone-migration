"""A small tray icon (next to the Windows clock) that shows the agent is running and what it is doing: the SmartLink Health
logo (tray_logo.py) with a coloured status dot in its corner.

    status = TrayStatus(agent_version="2.0.0")
    icon = start_tray(status, on_open_logs=..., on_stop=...)       # WindowsTray, or NullTray when no tray can be shown
    queue = TrackedQueue(SqsQueue(...), status)                     # AWS reachable / not -> green / red
    registry = tracked_registry(REGISTRY, status)                   # command running / finished -> blue / green / amber
    ...
    icon.close()                                                    # the icon disappears when the agent stops

Colours: grey starting or stopping, green waiting for commands, blue running a command, amber the last command failed,
red AWS cannot be reached. Hover text: state, last command, time - command kinds and error codes only, never data.
Right-click: Open log folder, Stop agent (creates the STOP file, like 4_stop.cmd).
The tray never affects the agent: any failure to create or update it is logged by class name and the agent runs on without
an icon. The Windows part uses the Win32 API through ctypes (no extra package on the client machine) on its own thread."""
from __future__ import annotations

import base64
import logging
import re
import sys
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

log = logging.getLogger(__name__)

TIP_CHARS = 127                       # NOTIFYICONDATAW.szTip holds 128 WCHARs including the terminator
ICON_SIZE = 16
COLORS = {"grey": (128, 128, 128), "green": (0, 160, 60), "blue": (0, 110, 220), "amber": (235, 150, 0), "red": (210, 30, 30)}
_CODE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,47}")


def _code(value: object) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else "error"


class TrayStatus:
    """What the icon shows. Thread-safe; listeners are called after every change (a failing listener is ignored)."""

    def __init__(self, agent_version: str, now: Callable[[], datetime] = datetime.now):
        self._lock = threading.Lock()
        self._now = now
        self._version = agent_version
        self._state, self._since = "starting", now()
        self._aws_error: str | None = None
        self._last: tuple[str, str, str | None, datetime] | None = None
        self._listeners: list[Callable[[], None]] = []

    # ---- changes
    def listen(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def _set(self, **changes: Any) -> None:
        with self._lock:
            for name, value in changes.items():
                setattr(self, name, value)
        for listener in list(self._listeners):
            try:
                listener()
            except Exception as exc:  # noqa: BLE001 - the icon must never stop the agent
                log.debug("tray_listener_failed code=%s", type(exc).__name__)

    def connected(self) -> None:
        if self._aws_error is not None or self._state == "starting":
            self._set(_aws_error=None, _state="idle" if self._state == "starting" else self._state)

    def trouble(self, code: str) -> None:
        self._set(_aws_error=_code(code))

    def busy(self, kind: str) -> None:
        self._set(_state="busy", _busy=_code(kind), _since=self._now())

    def finished(self, kind: str, status: str, error_code: str | None) -> None:
        self._set(_state="idle", _last=(_code(kind), _code(status), _code(error_code) if error_code else None, self._now()))

    def stopping(self) -> None:
        self._set(_state="stopping")

    # ---- view
    @property
    def color(self) -> str:
        with self._lock:
            if self._state == "stopping":
                return "grey"
            if self._aws_error is not None:
                return "red"
            if self._state == "starting":
                return "grey"
            if self._state == "busy":
                return "blue"
            return "amber" if self._last and self._last[1] == "failed" else "green"

    def tooltip(self) -> str:
        with self._lock:
            head = f"SmartLink Health | Oregon Sync Agent v{self._version}"
            if self._state == "stopping":
                line = "stopping (STOP requested)"
            elif self._aws_error is not None:
                line = f"cannot reach AWS ({self._aws_error})"
            elif self._state == "starting":
                line = "starting - connecting to AWS"
            elif self._state == "busy":
                line = f"running {self._busy} since {self._since:%H:%M}"
            else:
                line = "waiting for commands"
            text = f"{head}\n{line}"
            if self._last:
                kind, status, error, at = self._last
                text += f"\nlast: {kind} {status}{' ' + error if error else ''} {at:%H:%M}"
        return text[:TIP_CHARS]


# ---------- hooks (Decorator over the queue and the handlers) ----------

class TrackedQueue:
    """The agent's queue, reporting to the status whether AWS answers. Behaviour is unchanged: errors are re-raised."""

    def __init__(self, queue: Any, status: TrayStatus):
        self._queue, self._status = queue, status

    def receive(self, wait_s: int) -> list:
        try:
            messages = self._queue.receive(wait_s)
        except Exception as exc:
            self._status.trouble(type(exc).__name__)
            raise
        self._status.connected()
        return messages

    def delete(self, receipt: str) -> None:
        self._queue.delete(receipt)

    def extend(self, receipt: str, seconds: int) -> None:
        self._queue.extend(receipt, seconds)

    def send_result(self, body: str) -> None:
        self._queue.send_result(body)


def tracked_registry(registry: Mapping[str, Callable], status: TrayStatus) -> dict[str, Callable]:
    """The same handlers, each reporting busy before and its result (or exception class) after."""
    def track(handler: Callable) -> Callable:
        def run(command: Any, ctx: Any) -> Any:
            status.busy(command.kind)
            try:
                result = handler(command, ctx)
            except Exception as exc:
                status.finished(command.kind, "failed", type(exc).__name__)
                raise
            status.finished(command.kind, result.status, result.error_code)
            return result
        return run
    return {kind: track(handler) for kind, handler in registry.items()}


# ---------- icon pixels (pure) ----------

def circle_pixels(rgb: tuple[int, int, int], size: int = ICON_SIZE) -> tuple[bytes, bytes]:
    """(32-bit BGRA top-down colour bits, 1-bit mask with rows padded to 16 bits: 1 = transparent) of a filled circle with a
    slightly darker rim."""
    r, g, b = rgb
    rim = (r * 3 // 4, g * 3 // 4, b * 3 // 4)
    stride = ((size + 15) // 16) * 2
    color, mask = bytearray(size * size * 4), bytearray(b"\xff" * stride * size)
    centre, radius = (size - 1) / 2, size / 2 - 0.5
    for y in range(size):
        for x in range(size):
            d = ((x - centre) ** 2 + (y - centre) ** 2) ** 0.5
            if d <= radius:
                rr, gg, bb = rim if d > radius - 1.5 else (r, g, b)
                color[(y * size + x) * 4:(y * size + x) * 4 + 4] = bytes((bb, gg, rr, 255))
                mask[y * stride + x // 8] &= ~(0x80 >> (x % 8)) & 0xFF
    return bytes(color), bytes(mask)


def logo_pixels(rgb: tuple[int, int, int], size: int = ICON_SIZE) -> tuple[bytes, bytes]:
    """The SmartLink Health logo (tray_logo.py) with a status dot of colour rgb, white-rimmed, in the bottom-right corner;
    same layout as circle_pixels. Falls back to the plain circle when no logo of that size is available."""
    from oregon_sync.agent.tray_logo import LOGO_BGRA_B64
    if size not in LOGO_BGRA_B64:
        return circle_pixels(rgb, size)
    color = bytearray(base64.b64decode("".join(LOGO_BGRA_B64[size])))
    r, g, b = rgb
    outer = size * 0.27
    cx = cy = size - outer - 0.5
    for y in range(size):
        for x in range(size):
            d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            if d <= outer:
                px = (b, g, r, 255) if d <= outer - max(1.0, size / 16) else (255, 255, 255, 255)
                color[(y * size + x) * 4:(y * size + x) * 4 + 4] = bytes(px)
    stride = ((size + 15) // 16) * 2
    mask = bytearray(b"\xff" * stride * size)
    for y in range(size):
        for x in range(size):
            if color[(y * size + x) * 4 + 3] >= 128:
                mask[y * stride + x // 8] &= ~(0x80 >> (x % 8)) & 0xFF
    return bytes(color), bytes(mask)


# ---------- the tray ----------

class NullTray:
    """No icon (not Windows, no desktop, or the tray failed): the agent runs exactly the same."""

    def close(self) -> None:
        pass


def start_tray(status: TrayStatus, on_open_logs: Callable[[], None], on_stop: Callable[[], None]) -> Any:
    if sys.platform != "win32":
        return NullTray()
    try:
        icon = WindowsTray(status, on_open_logs, on_stop)
    except Exception as exc:  # noqa: BLE001 - a missing icon must never stop the agent
        log.info("tray_unavailable code=%s", type(exc).__name__)
        return NullTray()
    log.info("tray_icon_shown")
    return icon


class WindowsTray:
    """Win32 notification-area icon on its own thread with its own message loop. Status changes post a message to the
    window; the window thread swaps the icon and hover text. Re-adds the icon when Explorer restarts (TaskbarCreated)."""

    START_TIMEOUT_S = 5
    _REFRESH, _CALLBACK = 0x8000 + 2, 0x8000 + 1          # WM_APP + n
    _MENU_LOGS, _MENU_STOP = 2, 3

    def __init__(self, status: TrayStatus, on_open_logs: Callable[[], None], on_stop: Callable[[], None]):
        self._status, self._on_open_logs, self._on_stop = status, on_open_logs, on_stop
        self._ready, self._refreshed = threading.Event(), threading.Event()
        self._error: BaseException | None = None
        self._hwnd = None
        self._taskbar_created = None                   # set after the window exists; Windows calls _wndproc while creating it
        self.added = False
        self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
        self._thread.start()
        if not self._ready.wait(self.START_TIMEOUT_S):
            raise TimeoutError("tray")
        if self._error is not None:
            raise self._error
        status.listen(self._post_refresh)

    # ---- called from any thread
    def _post_refresh(self) -> None:
        if self._hwnd:
            self._w.user32.PostMessageW(self._hwnd, self._REFRESH, 0, 0)

    def wait_refreshed(self, timeout_s: float) -> bool:
        ok = self._refreshed.wait(timeout_s)
        self._refreshed.clear()
        return ok

    def alive(self) -> bool:
        return self._thread.is_alive()

    def close(self) -> None:
        if self._hwnd and self._thread.is_alive():
            self._w.user32.PostMessageW(self._hwnd, 0x0010, 0, 0)       # WM_CLOSE
            self._thread.join(self.START_TIMEOUT_S)

    # ---- the tray thread
    def _run(self) -> None:
        try:
            self._w = _Win32()
            self._icons = {name: self._w.make_icon(rgb) for name, rgb in COLORS.items()}
            self._proc = self._w.WNDPROC(self._wndproc)                    # kept referenced while the window lives
            self._hwnd = self._w.create_window(self._proc)
            self._taskbar_created = self._w.user32.RegisterWindowMessageW("TaskbarCreated")
            self.added = self._notify(0)                                   # NIM_ADD
            if not self.added:
                raise OSError("Shell_NotifyIconW")
        except BaseException as exc:  # noqa: BLE001 - reported to the starting thread
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        self._w.message_loop()
        for icon in self._icons.values():
            self._w.user32.DestroyIcon(icon)

    def _notify(self, action: int) -> bool:
        return self._w.notify(action, self._hwnd, self._CALLBACK, self._icons[self._status.color], self._status.tooltip())

    def _menu(self) -> None:
        chosen = self._w.popup_menu(self._hwnd, [
            (1, self._status.tooltip().split("\n")[1], True), (0, None, False),
            (self._MENU_LOGS, "Open log folder", False), (self._MENU_STOP, "Stop agent", False)])
        try:
            if chosen == self._MENU_LOGS:
                self._on_open_logs()
            elif chosen == self._MENU_STOP:
                self._on_stop()
                self._status.stopping()
        except Exception as exc:  # noqa: BLE001 - a menu action must never stop the agent
            log.warning("tray_action_failed code=%s", type(exc).__name__)

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == self._REFRESH:
                self._notify(1)                                            # NIM_MODIFY
                self._refreshed.set()
                return 0
            if msg == self._CALLBACK and (lparam & 0xFFFF) in (0x0205, 0x007B):   # WM_RBUTTONUP, WM_CONTEXTMENU
                self._menu()
                return 0
            if msg == self._taskbar_created:
                self._notify(0)
                return 0
            if msg == 0x0010:                                              # WM_CLOSE
                self._notify(2)                                            # NIM_DELETE
                self._w.user32.DestroyWindow(hwnd)
                return 0
            if msg == 0x0002:                                              # WM_DESTROY
                self._w.user32.PostQuitMessage(0)
                return 0
        except Exception as exc:  # noqa: BLE001 - never let an exception cross the Win32 callback
            log.warning("tray_update_failed code=%s", type(exc).__name__)
        return self._w.user32.DefWindowProcW(hwnd, msg, wparam, lparam)


class _Win32:
    """The few Win32 calls the tray needs, with explicit 64-bit-safe signatures (ctypes)."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes as w

        self.ct, self.w = ctypes, w
        lresult = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(lresult, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", w.UINT), ("lpfnWndProc", self.WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
                        ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH), ("lpszMenuName", w.LPCWSTR),
                        ("lpszClassName", w.LPCWSTR)]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128), ("dwState", w.DWORD),
                        ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256), ("uVersion", w.UINT),
                        ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD), ("guidItem", ctypes.c_byte * 16),
                        ("hBalloonIcon", w.HICON)]

        class ICONINFO(ctypes.Structure):
            _fields_ = [("fIcon", w.BOOL), ("xHotspot", w.DWORD), ("yHotspot", w.DWORD), ("hbmMask", w.HBITMAP),
                        ("hbmColor", w.HBITMAP)]

        self.WNDCLASSW, self.NOTIFYICONDATAW, self.ICONINFO = WNDCLASSW, NOTIFYICONDATAW, ICONINFO
        u = self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        g = self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        s = self.shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        sig = [
            (u.RegisterClassW, [ctypes.POINTER(WNDCLASSW)], w.ATOM),
            (u.CreateWindowExW, [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID], w.HWND),
            (u.DefWindowProcW, [w.HWND, w.UINT, w.WPARAM, w.LPARAM], lresult),
            (u.GetMessageW, [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT], w.BOOL),
            (u.TranslateMessage, [ctypes.POINTER(w.MSG)], w.BOOL),
            (u.DispatchMessageW, [ctypes.POINTER(w.MSG)], lresult),
            (u.PostMessageW, [w.HWND, w.UINT, w.WPARAM, w.LPARAM], w.BOOL),
            (u.DestroyWindow, [w.HWND], w.BOOL),
            (u.PostQuitMessage, [ctypes.c_int], None),
            (u.RegisterWindowMessageW, [w.LPCWSTR], w.UINT),
            (u.CreatePopupMenu, [], w.HMENU),
            (u.AppendMenuW, [w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR], w.BOOL),
            (u.TrackPopupMenu, [w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.LPVOID], w.BOOL),
            (u.DestroyMenu, [w.HMENU], w.BOOL),
            (u.SetForegroundWindow, [w.HWND], w.BOOL),
            (u.GetCursorPos, [ctypes.POINTER(w.POINT)], w.BOOL),
            (u.CreateIconIndirect, [ctypes.POINTER(ICONINFO)], w.HICON),
            (u.DestroyIcon, [w.HICON], w.BOOL),
            (u.GetSystemMetrics, [ctypes.c_int], ctypes.c_int),
            (g.CreateBitmap, [ctypes.c_int, ctypes.c_int, w.UINT, w.UINT, w.LPVOID], w.HBITMAP),
            (g.DeleteObject, [w.HANDLE], w.BOOL),
            (k.GetModuleHandleW, [w.LPCWSTR], w.HMODULE),
            (s.Shell_NotifyIconW, [w.DWORD, ctypes.POINTER(NOTIFYICONDATAW)], w.BOOL),
        ]
        for fn, args, res in sig:
            fn.argtypes, fn.restype = args, res
        self.hinstance = k.GetModuleHandleW(None)

    def icon_size(self) -> int:
        """32 on scaled displays (small-icon size 24 px or more), else 16."""
        return 32 if self.user32.GetSystemMetrics(49) >= 24 else ICON_SIZE      # SM_CXSMICON

    def make_icon(self, rgb: tuple[int, int, int]) -> int:
        size = self.icon_size()
        color, mask = logo_pixels(rgb, size)
        hcolor = self.gdi32.CreateBitmap(size, size, 1, 32, color)
        hmask = self.gdi32.CreateBitmap(size, size, 1, 1, mask)
        try:
            icon = self.user32.CreateIconIndirect(self.ct.byref(self.ICONINFO(True, 0, 0, hmask, hcolor)))
        finally:
            self.gdi32.DeleteObject(hcolor)
            self.gdi32.DeleteObject(hmask)
        if not icon:
            raise OSError("CreateIconIndirect")
        return icon

    def create_window(self, proc: Any) -> int:
        name = f"OregonSyncAgentTray{id(proc)}"
        wc = self.WNDCLASSW(0, proc, 0, 0, self.hinstance, None, None, None, None, name)
        if not self.user32.RegisterClassW(self.ct.byref(wc)):
            raise OSError("RegisterClassW")
        hwnd = self.user32.CreateWindowExW(0, name, "SmartLink Oregon Sync Agent", 0, 0, 0, 0, 0, None, None,
                                           self.hinstance, None)
        if not hwnd:
            raise OSError("CreateWindowExW")
        return hwnd

    def notify(self, action: int, hwnd: int, callback: int, icon: int, tip: str) -> bool:
        data = self.NOTIFYICONDATAW()
        data.cbSize = self.ct.sizeof(self.NOTIFYICONDATAW)
        data.hWnd, data.uID, data.uFlags, data.uCallbackMessage, data.hIcon = hwnd, 1, 0x1 | 0x2 | 0x4, callback, icon
        data.szTip = tip[:TIP_CHARS]
        return bool(self.shell32.Shell_NotifyIconW(action, self.ct.byref(data)))

    def popup_menu(self, hwnd: int, items: list[tuple[int, str | None, bool]]) -> int:
        menu = self.user32.CreatePopupMenu()
        try:
            for item_id, text, grayed in items:
                flags = 0x800 if text is None else (0x1 if grayed else 0x0)     # MF_SEPARATOR / MF_GRAYED / MF_STRING
                self.user32.AppendMenuW(menu, flags, item_id, text)
            point = self.w.POINT()
            self.user32.GetCursorPos(self.ct.byref(point))
            self.user32.SetForegroundWindow(hwnd)
            chosen = self.user32.TrackPopupMenu(menu, 0x100 | 0x80 | 0x2, point.x, point.y, 0, hwnd, None)
            self.user32.PostMessageW(hwnd, 0, 0, 0)                            # WM_NULL: lets the menu close properly
            return chosen
        finally:
            self.user32.DestroyMenu(menu)

    def message_loop(self) -> None:
        msg = self.w.MSG()
        while self.user32.GetMessageW(self.ct.byref(msg), None, 0, 0) > 0:
            self.user32.TranslateMessage(self.ct.byref(msg))
            self.user32.DispatchMessageW(self.ct.byref(msg))
