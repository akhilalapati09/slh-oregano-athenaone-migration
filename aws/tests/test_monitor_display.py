"""Monitor app display: the client box name must appear even after a failed first call (2026-11-25), and drawing a stage's
progress bar must not crash when its speed line is hidden (2026-11-24). No AWS.   python -m pytest aws/tests/test_monitor_display.py -q"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "monitor"))
monitor = pytest.importorskip("migration_monitor")


class FakeApp:
    """Only what MonitorApp._on_stacks touches."""

    def __init__(self):
        self.timers, self.messages, self.calls = [], [], []
        self.status = SimpleNamespace(set=self.messages.append)
        self.stack_box, self.stack_var = {}, SimpleNamespace(set=lambda v: self.calls.append(("stack", v)))
        self.aws = SimpleNamespace(migration_stacks=lambda: ["slh-migration-x-to-y"])

    def after(self, ms, fn):
        self.timers.append((ms, fn))

    def _load_stacks(self):
        self.calls.append("load")

    def _apply_settings(self):
        self.calls.append("settings")

    def refresh(self):
        self.calls.append("refresh")


def test_a_failed_box_list_is_tried_again():
    app = FakeApp()
    monitor.MonitorApp._on_stacks(app, None, RuntimeError("temporary"))
    assert "temporary" in app.messages[-1] and len(app.timers) == 1 and app.timers[0][0] == 15000
    app.timers[0][1]()
    assert app.calls == ["load"]


def test_the_box_list_selects_the_first_box():
    app = FakeApp()
    monitor.MonitorApp._on_stacks(app, ["slh-migration-x-to-y"], None)
    assert ("stack", "slh-migration-x-to-y") in app.calls and "refresh" in app.calls and not app.timers


def test_progress_bar_is_drawn_when_the_speed_line_is_hidden():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    try:
        root.withdraw()
        detail, bar, speed = tk.Label(root), tk.Label(root), tk.Label(root)
        for w in (detail, bar, speed):
            w.pack()
        bar.pack_forget()
        speed.pack_forget()
        monitor.show_bar_widget(bar, detail)
        assert bar.winfo_manager() == "pack" and root.pack_slaves() == [detail, bar]
    finally:
        root.destroy()
