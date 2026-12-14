"""Unit tests for oregon_sync/tools/make_console_shortcut.py: the icon file and the shortcut settings. The Windows shortcut
writer itself is replaced by a fake, so nothing is written to the Start menu.
   py -m pytest oregon_sync/tools/tests/test_make_console_shortcut.py -q"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PIL")

from PIL import Image

from oregon_sync.tools import make_console_shortcut as mk
from oregon_sync.tools import query_console as ui


def test_icon_file_holds_every_taskbar_size(tmp_path):
    path = mk.write_icon(tmp_path / "x" / "console.ico")
    with Image.open(path) as im:
        assert {(s, s) for s in mk.ICON_SIZES} <= set(im.info["sizes"])


def test_shortcut_runs_the_console_windowless_with_its_own_identity(tmp_path):
    spec = mk.shortcut_spec(tmp_path / "Programs", tmp_path / "console.ico", Path(r"C:\Py\python.exe"))
    assert spec.path == tmp_path / "Programs" / "Oregon Query Console.lnk"
    assert spec.target == Path(r"C:\Py\pythonw.exe") and spec.arguments == "-m oregon_sync.tools.query_console"
    assert spec.working_dir == mk.APP and spec.app_id == ui.APP_ID and spec.icon == tmp_path / "console.ico"


def test_main_writes_icon_then_shortcut(tmp_path, monkeypatch):
    written = []
    monkeypatch.setattr(mk, "write_shortcut", written.append)
    assert mk.main(["--programs", str(tmp_path / "Programs"), "--icon", str(tmp_path / "c.ico")]) == 0
    assert (tmp_path / "c.ico").is_file() and written[0].path.name == "Oregon Query Console.lnk"
