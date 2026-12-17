"""Adds the query console to the Windows Start menu with its own logo, so it can be pinned to the taskbar:

    py -m oregon_sync.tools.make_console_shortcut        (then Start > "Oregon Query Console" > right-click > Pin to taskbar)

Writes the logo as an .ico (16-256 px) to %USERPROFILE%\\.oregon_sync\\query_console.ico and the shortcut
"Oregon Query Console.lnk" to the user's Start menu Programs folder. The shortcut starts pythonw (no console window) in the
App folder and carries the console's AppUserModel.ID, so the pinned shortcut and the running window share one taskbar
button. Re-running replaces both. Our machine only (Pillow, pywin32)."""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from oregon_sync.tools import query_console as ui
from oregon_sync.tools import query_console_core as core

APP = Path(__file__).resolve().parents[2]
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
DEFAULT_ICON = core.CONSOLE_DIR / "query_console.ico"
DEFAULT_PROGRAMS = Path(os.environ.get("APPDATA", Path.home())) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
NAME = "Oregon Query Console"


@dataclass(frozen=True)
class Shortcut:
    path: Path
    target: Path
    arguments: str
    working_dir: Path
    icon: Path
    app_id: str
    description: str


def write_icon(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    big = ui.console_logo(256)
    big.save(path, format="ICO", sizes=[(s, s) for s in ICON_SIZES],
             append_images=[ui.console_logo(s) for s in ICON_SIZES[:-1]])   # each size drawn, not just scaled
    return path


def shortcut_spec(programs: Path, icon: Path, python: Path) -> Shortcut:
    pythonw = python.with_name("pythonw.exe")
    return Shortcut(programs / f"{NAME}.lnk", pythonw, "-m oregon_sync.tools.query_console", APP, icon, ui.APP_ID,
                    "Edit queries, build and publish signed packs, run reports on the Oregon agent")


def write_shortcut(spec: Shortcut) -> None:
    import pythoncom  # local tool only (pywin32)
    from win32com.propsys import propsys, pscon
    from win32com.shell import shell

    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
    link.SetPath(str(spec.target))
    link.SetArguments(spec.arguments)
    link.SetWorkingDirectory(str(spec.working_dir))
    link.SetIconLocation(str(spec.icon), 0)
    link.SetDescription(spec.description)
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(spec.app_id))
    store.Commit()
    spec.path.parent.mkdir(parents=True, exist_ok=True)
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(spec.path), 0)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--programs", type=Path, default=DEFAULT_PROGRAMS, help="folder for the shortcut (Start menu Programs)")
    ap.add_argument("--icon", type=Path, default=DEFAULT_ICON)
    a = ap.parse_args(argv)
    icon = write_icon(a.icon)
    spec = shortcut_spec(a.programs, icon, Path(sys.executable))
    write_shortcut(spec)
    print(f"icon: {icon}\nshortcut: {spec.path}\nStart > '{NAME}' > right-click > Pin to taskbar.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
