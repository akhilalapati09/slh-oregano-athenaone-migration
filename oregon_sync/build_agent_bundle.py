"""Builds the install package of the Oregon sync agent for the client machine - one folder (and zip) assembled from the real
sources, so it can never drift from what was reviewed (same approach as ehr_bridge/build_bundle.py):

    dist/oregon_sync_agent/
      README.md                    install steps, what the agent does and does not do, how to stop it, where the log is
      requirements.txt             pinned Python packages (boto3, oracledb, python-tds + all their dependencies)
      agent_config.example.json    settings template (no secrets) - copy to agent_config.json and fill in
      env.config.example           the four secret names, empty - 1_set_secrets.cmd copies it to the user profile
      setup.cmd                    installs requirements into the user profile (no admin)
      1_set_secrets.cmd            creates %LOCALAPPDATA%\\oregon_sync\\.env.config (current user only) and opens it
      2_check.cmd                  PASS / FAIL check of config, secrets, queues, PM, EHR, work folder
      3_install_task.cmd           scheduled task "Oregon Sync Agent": starts the agent (no window) at logon
      4_stop.cmd                   creates %LOCALAPPDATA%\\oregon_sync\\STOP - the agent stops after the current command
      oregon_sync/                 agent + common package code (no tests, no controller code)
      ehr_bridge/                  clinical_extract.py + segment_test.py (the signed-off EHR runner the agent reuses)
      queries/3_ehr_extract/       the by-person EHR segment queries (segment_test.PACK resolves <bundle>/queries)
      MANIFEST.txt                 build time + sha256 of every file

Contains code, queries and templates only - no data, no secrets file, no passwords.
    py oregon_sync/build_agent_bundle.py       -> dist/oregon_sync_agent/ + dist/oregon_sync_agent_<date>.zip"""
from __future__ import annotations

import datetime
import hashlib
import shutil
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent          # oregon_sync/
ROOT = HERE.parent
AGENT = HERE / "agent"
NAME = "oregon_sync_agent"
PACKAGE_PARTS = ("__init__.py", "common", "agent")  # of oregon_sync/; a controller package is never shipped
CODE_SUFFIXES = (".py", ".sql")
SKIP_DIRS = {"tests", "__pycache__", ".pytest_cache"}
TOP_LEVEL = ("requirements.txt", "agent_config.example.json", "env.config.example")  # from oregon_sync/agent/
EHR_FILES = ("clinical_extract.py", "segment_test.py")
SEGMENT_QUERIES = ROOT / "sql" / "oregon_migration_queries" / "3_ehr_extract"

SETUP_CMD = r"""@echo off
rem Installs the Python packages of the sync agent into YOUR user profile (no admin rights needed).
cd /d "%~dp0"
py -m pip install --user --disable-pip-version-check -r requirements.txt || goto :failed
py -c "import boto3, oracledb, pytds; print('OK - packages installed')" || goto :failed
pause
exit /b 0
:failed
echo.
echo Setup FAILED - send the messages above (they contain no patient data).
pause
exit /b 1
"""

SECRETS_CMD = r"""@echo off
rem Creates your secrets file %LOCALAPPDATA%\oregon_sync\.env.config (once), makes it readable by YOU only, and opens it in
rem Notepad: fill in the four values after the '=' and save. The file never leaves this machine and is not in this folder.
cd /d "%~dp0"
set "STATE=%LOCALAPPDATA%\oregon_sync"
set "SECRETS=%STATE%\.env.config"
if not exist "%STATE%" mkdir "%STATE%" || goto :failed
if not exist "%SECRETS%" copy /y "env.config.example" "%SECRETS%" >nul || goto :failed
icacls "%SECRETS%" /inheritance:r /grant:r "%USERNAME%":F >nul || goto :failed
notepad "%SECRETS%"
exit /b 0
:failed
echo Could not create or protect the secrets file.
pause
exit /b 1
"""

CHECK_CMD = r"""@echo off
rem Checks settings, secrets, both queues, PM read-only login, EHR read and the work folder. PASS / FAIL lines only.
cd /d "%~dp0"
py -m oregon_sync.agent.main check --config "%~dp0agent_config.json"
pause
"""

INSTALL_CMD = r"""@echo off
rem Registers the scheduled task "Oregon Sync Agent": starts the agent without a window when YOU log on to this machine,
rem with this folder as its working folder. Remove it with:  schtasks /Delete /TN "Oregon Sync Agent" /F
cd /d "%~dp0"
for /f "delims=" %%P in ('py -c "import os, sys; print(os.path.join(sys.exec_prefix, 'pythonw.exe'))"') do set "PYW=%%P"
if not exist "%PYW%" goto :failed
set "APP=%~dp0."
schtasks /Create /TN "Oregon Sync Agent" /SC ONLOGON /TR "cmd /c start \"\" /D \"%APP%\" \"%PYW%\" -m oregon_sync.agent.main run" /F || goto :failed
pause
exit /b 0
:failed
echo.
echo Could not register the task - send the messages above (they contain no patient data).
pause
exit /b 1
"""

STOP_CMD = r"""@echo off
rem Asks the agent to stop: it finishes the command in progress, then exits. Delete the STOP file before starting it again.
cd /d "%~dp0"
if not exist "%LOCALAPPDATA%\oregon_sync" mkdir "%LOCALAPPDATA%\oregon_sync"
type nul > "%LOCALAPPDATA%\oregon_sync\STOP"
echo Stop requested. Before the next start delete %LOCALAPPDATA%\oregon_sync\STOP
pause
"""

README = """# Oregon - sync agent package

Built {built} from the project sources - see `MANIFEST.txt` for the checksum of every file.

## What the agent does
It runs in your Windows session on this machine, asks an AWS queue (SQS) for work, and for each command reads the PM database
(SQL Server), the EHR (Oracle) or the document drop folder, writes the result to compressed files in a local work folder,
uploads them to the project's S3 bucket and sends back a small result message (counts, codes, file keys - no patient data).
Local work files are deleted after every command, also when it fails.

## What it does NOT do
- It never changes PM or EHR: read-only logins, **SELECT statements only** (`oregon_sync/agent/sql`, `queries/`), read-only
  transactions on the EHR. The check refuses a PM login that can INSERT / UPDATE / DELETE.
- Network: **outbound HTTPS (443) to AWS SQS and S3 only**, plus the PM and EHR database connections on the local network.
  Nothing listens for incoming connections.
- No patient data in its log, its messages or on screen.
- Large extracts (`extract_*` commands) run only inside the configured window (default 19:00-06:00).

## Install (once)
1. Copy this folder to the machine, e.g. `C:\\oregon_sync_agent`.
2. Double-click **`setup.cmd`** - installs the pinned packages in `requirements.txt` into your user profile (no admin).
3. Copy `agent_config.example.json` to **`agent_config.json`** in this folder and replace every `REPLACE-...` value.
   It holds no passwords (the agent refuses a config with secret-like keys).
4. Double-click **`1_set_secrets.cmd`** - creates `%LOCALAPPDATA%\\oregon_sync\\.env.config`, readable by you only, and opens it
   in Notepad. Fill in `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `PM_PASSWORD`, `EHR_PASSWORD` and save.
   Never copy, email or upload this file.
5. Double-click **`2_check.cmd`** - every line must say `PASS`. A `FAIL <CODE>` line names what to fix.
6. Double-click **`3_install_task.cmd`** - the agent then starts (no window) each time you log on. To start it right away:
   `schtasks /Run /TN "Oregon Sync Agent"`.

## PM connection encryption
`"pm_allow_unencrypted": true` lets the agent log in to the PM SQL Server without TLS (accepted for now). To encrypt, set
`"pm_cafile"` to the PEM file of the CA that signed the SQL Server certificate (needs the `pyOpenSSL` package; without it the
agent refuses to start with `PM_TLS_UNAVAILABLE` rather than log in unencrypted). With neither setting it refuses with
`PM_ENCRYPTION_NOT_CONFIGURED`.

## Stop / start
- Stop: double-click **`4_stop.cmd`** (creates `%LOCALAPPDATA%\\oregon_sync\\STOP`); the agent finishes the current command
  and exits.
- Start again: delete `%LOCALAPPDATA%\\oregon_sync\\STOP`, then log off/on or run `schtasks /Run /TN "Oregon Sync Agent"`.
  The agent refuses to start while the STOP file exists.
- Remove: `schtasks /Delete /TN "Oregon Sync Agent" /F`.

## Where things are
| Path | What |
|---|---|
| `%LOCALAPPDATA%\\oregon_sync\\agent.log` | log (size-rotated, a few MB; counts and codes only) |
| `%LOCALAPPDATA%\\oregon_sync\\journal.jsonl` | finished commands, so a repeated message is not run twice |
| `%LOCALAPPDATA%\\oregon_sync\\work\\` | temporary work files (deleted after each command) |
| `%LOCALAPPDATA%\\oregon_sync\\.env.config` | your secrets (created by step 4; not in this folder) |
"""

GENERATED = {"setup.cmd": SETUP_CMD, "1_set_secrets.cmd": SECRETS_CMD, "2_check.cmd": CHECK_CMD,
             "3_install_task.cmd": INSTALL_CMD, "4_stop.cmd": STOP_CMD}


def _package_files() -> list[Path]:
    out = []
    for part in PACKAGE_PARTS:
        base = HERE / part
        for p in sorted(base.rglob("*")) if base.is_dir() else [base]:
            if p.is_file() and p.suffix in CODE_SUFFIXES and not SKIP_DIRS & set(p.relative_to(HERE).parts):
                out.append(p)
    return out


def files_to_copy() -> list[tuple[Path, str]]:
    out = [(p, "oregon_sync/" + p.relative_to(HERE).as_posix()) for p in _package_files()]
    out += [(AGENT / name, name) for name in TOP_LEVEL]
    out += [(ROOT / "ehr_bridge" / name, f"ehr_bridge/{name}") for name in EHR_FILES]
    out += [(p, f"queries/3_ehr_extract/{p.name}") for p in sorted(SEGMENT_QUERIES.glob("*.sql"))]
    return out


def build(dist: Path, today: str | None = None) -> tuple[Path, Path]:
    built = today or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    target = dist / NAME
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for src, rel in files_to_copy():
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    for rel, text in {**GENERATED, "README.md": README.format(built=built)}.items():
        newline = "\r\n" if rel.endswith(".cmd") else "\n"  # cmd.exe needs CRLF
        (target / rel).write_text(text, encoding="utf-8", newline=newline)
    lines = [f"{NAME} built {built}", "sha256  path"]
    for p in sorted(x for x in target.rglob("*") if x.is_file()):
        lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(target).as_posix()}")
    (target / "MANIFEST.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    zpath = dist / f"{NAME}_{built[:10].replace('-', '')}.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(x for x in target.rglob("*") if x.is_file()):
            z.write(p, f"{NAME}/{p.relative_to(target).as_posix()}")
    return target, zpath


if __name__ == "__main__":
    folder, zp = build(ROOT / "dist")
    print(f"package: {folder}\nzip:     {zp}  ({zp.stat().st_size // 1024} KB)")
