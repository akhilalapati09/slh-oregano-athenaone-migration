"""Unit tests for oregon_sync/agent/tray.py: the status shown by the tray icon, the queue / handler hooks that feed it, the
icon pixels, and the fallback when no tray can be shown. No window is created here except in the Windows smoke test, which
runs only when OREGON_SYNC_TRAY_SMOKE=1.
   py -m pytest oregon_sync/agent/tests/test_tray.py -q"""
from __future__ import annotations

import logging
import os
import sys
from datetime import datetime

import pytest

from oregon_sync.agent import tray
from oregon_sync.agent.loop import TransientFailure
from oregon_sync.common.protocol import Command, Result

NOW = datetime(2026, 11, 27, 10, 42)


def _status() -> tray.TrayStatus:
    return tray.TrayStatus(agent_version="2.0.1", now=lambda: NOW)


def _cmd(kind: str = "run_report") -> Command:
    return Command("c1", "reports", kind, {}, "t")


# ---------- status
def test_starts_grey_then_green_when_aws_answers():
    s = _status()
    assert s.color == "grey" and "starting" in s.tooltip()
    s.connected()
    assert s.color == "green" and "waiting for commands" in s.tooltip()


def test_busy_is_blue_and_names_the_command():
    s = _status(); s.connected()
    s.busy("run_report")
    assert s.color == "blue" and "running run_report since 10:42" in s.tooltip()


def test_finished_ok_back_to_green_with_last_command():
    s = _status(); s.connected(); s.busy("ping")
    s.finished("ping", "ok", None)
    assert s.color == "green" and "last: ping ok 10:42" in s.tooltip()


def test_failed_command_is_amber_until_the_next_good_one():
    s = _status(); s.connected()
    s.finished("run_report", "failed", "OUTSIDE_WINDOW")
    assert s.color == "amber" and "last: run_report failed OUTSIDE_WINDOW 10:42" in s.tooltip()
    s.finished("ping", "ok", None)
    assert s.color == "green"


def test_aws_trouble_is_red_until_aws_answers_again():
    s = _status(); s.connected()
    s.trouble("EndpointConnectionError")
    assert s.color == "red" and "cannot reach AWS (EndpointConnectionError)" in s.tooltip()
    s.connected()
    assert s.color == "green"


def test_stopping():
    s = _status(); s.connected()
    s.stopping()
    assert s.color == "grey" and "stopping" in s.tooltip()


def test_tooltip_fits_windows_limit_and_shows_codes_only():
    s = _status(); s.connected()
    s.finished("run_report", "failed", "free text with TESTPATIENT and spaces " * 5)
    tip = s.tooltip()
    assert len(tip) <= tray.TIP_CHARS and "TESTPATIENT" not in tip and "failed error" in tip


def test_listeners_are_told_of_every_change_and_a_failing_listener_is_ignored():
    s = _status()
    seen = []
    s.listen(lambda: seen.append(s.color))
    s.listen(lambda: 1 / 0)
    s.connected(); s.busy("ping"); s.finished("ping", "ok", None)
    assert seen == ["green", "blue", "green"]


# ---------- hooks
class FakeQueue:
    def __init__(self, error: Exception | None = None):
        self.error = error

    def receive(self, wait_s):
        if self.error:
            raise self.error
        return []

    def delete(self, receipt): pass
    def extend(self, receipt, seconds): pass
    def send_result(self, body): pass


def test_tracked_queue_marks_connected_on_receive():
    s = _status()
    tray.TrackedQueue(FakeQueue(), s).receive(20)
    assert s.color == "green"


def test_tracked_queue_marks_trouble_and_reraises():
    s = _status()
    with pytest.raises(ConnectionError):
        tray.TrackedQueue(FakeQueue(ConnectionError("x")), s).receive(20)
    assert s.color == "red" and "ConnectionError" in s.tooltip()


def test_tracked_handlers_report_busy_then_the_result():
    s = _status(); s.connected()
    colors = []

    def handler(command, ctx):
        colors.append(s.color)
        return Result(command.command_id, command.run_id, command.kind, "failed", {}, error_code="BAD_PARAMS", finished_at="t")

    tracked = tray.tracked_registry({"run_report": handler}, s)
    tracked["run_report"](_cmd(), None)
    assert colors == ["blue"] and s.color == "amber" and "BAD_PARAMS" in s.tooltip()


def test_tracked_handler_exception_is_reported_and_reraised():
    s = _status(); s.connected()

    def handler(command, ctx):
        raise TransientFailure("PackUnavailable")

    with pytest.raises(TransientFailure):
        tray.tracked_registry({"ping": handler}, s)["ping"](_cmd("ping"), None)
    assert s.color == "amber" and "TransientFailure" in s.tooltip()


# ---------- icon pixels
def test_circle_pixels_shape():
    color, mask = tray.circle_pixels((0, 160, 0), 16)
    assert len(color) == 16 * 16 * 4 and len(mask) == 16 * 2
    centre = (8 * 16 + 8) * 4
    assert color[centre:centre + 4] == bytes((0, 160, 0, 255))          # BGRA: opaque green in the middle
    assert color[0:4] == bytes(4)                                        # transparent corner
    assert mask[0] & 0x80 and not mask[8 * 2 + 1] & 0x80                 # corner masked out, centre kept (1 = transparent)


def test_logo_pixels_keep_the_logo_and_add_the_status_dot():
    import base64

    from oregon_sync.agent.tray_logo import LOGO_BGRA_B64
    for size in (16, 32):
        base = base64.b64decode("".join(LOGO_BGRA_B64[size]))
        color, mask = tray.logo_pixels((0, 160, 60), size)
        assert len(color) == size * size * 4 and len(mask) == ((size + 15) // 16) * 2 * size
        top_left = (size // 4 * size + size // 2) * 4                      # inside the logo, away from the dot
        assert color[top_left:top_left + 4] == base[top_left:top_left + 4]
        dot = (round(size - size * 0.27 - 0.5) * size + round(size - size * 0.27 - 0.5)) * 4
        assert color[dot:dot + 4] == bytes((60, 160, 0, 255))              # BGRA green at the dot centre
        corner = 0
        assert (color[corner + 3] < 128) == bool(mask[0] & 0x80)             # mask follows the alpha channel


def test_logo_pixels_unknown_size_falls_back_to_the_circle():
    assert tray.logo_pixels((1, 2, 3), 20) == tray.circle_pixels((1, 2, 3), 20)


def test_tooltip_names_smartlink():
    assert _status().tooltip().startswith("SmartLink Health | Oregon Sync Agent v2.0.1")


# ---------- start / fallback
def test_start_tray_off_windows_returns_null_tray(monkeypatch):
    monkeypatch.setattr(tray.sys, "platform", "linux")
    t = tray.start_tray(_status(), on_open_logs=lambda: None, on_stop=lambda: None)
    assert isinstance(t, tray.NullTray)
    t.close()


def test_start_tray_failure_is_logged_and_falls_back(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(tray.sys, "platform", "win32")

    class Broken:
        def __init__(self, *a, **k):
            raise OSError("no desktop")

    monkeypatch.setattr(tray, "WindowsTray", Broken)
    t = tray.start_tray(_status(), on_open_logs=lambda: None, on_stop=lambda: None)
    assert isinstance(t, tray.NullTray) and "tray_unavailable code=OSError" in caplog.text


@pytest.mark.skipif(sys.platform != "win32" or os.environ.get("OREGON_SYNC_TRAY_SMOKE") != "1",
                    reason="shows a real tray icon; set OREGON_SYNC_TRAY_SMOKE=1 on Windows")
def test_windows_tray_smoke():
    s = _status()
    t = tray.WindowsTray(s, on_open_logs=lambda: None, on_stop=lambda: None)
    try:
        assert t.added
        for step in (s.connected, lambda: s.busy("ping"), lambda: s.finished("ping", "ok", None), lambda: s.trouble("X")):
            step()
            assert t.wait_refreshed(5)
    finally:
        t.close()
    assert not t.alive()
