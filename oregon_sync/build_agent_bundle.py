"""Builds the install package of the Oregon sync agent for the client machine - one folder (and zip) assembled from the real
sources, so it can never drift from what was reviewed (same approach as ehr_bridge/build_bundle.py):

    dist/oregon_sync_agent/
      README.md                    install steps, what the agent does and does not do, how to stop it, where the log is
      requirements.txt             pinned Python packages (boto3, oracledb, python-tds + all their dependencies)
      agent_config.example.json    settings template (no secrets) - copy to agent_config.json and fill in
      env.config.example           the four secret names, empty - 1_set_secrets.cmd copies it to the user profile
      agent_task.xml               scheduled-task template (UTF-16 with BOM), filled in by 3_install_task.cmd
      setup.cmd                    installs requirements into the user profile (no admin)
      1_set_secrets.cmd            creates %LOCALAPPDATA%\\oregon_sync\\.env.config (current user only) and opens it
      2_check.cmd                  PASS / FAIL check of config, secrets, queues, PM, EHR, work folder
      3_install_task.cmd           autostart at logon: per-user scheduled task, else a HKCU ...\\Run startup entry; both start
                                   the launcher (oregon_sync.agent.launcher), which runs the current version (self-update)
      4_stop.cmd                   creates %LOCALAPPDATA%\\oregon_sync\\STOP - the agent stops after the current command
      5_uninstall.cmd              removes the scheduled task and the startup entry
      6_restart.cmd                stop, wait until the agent has exited, clear STOP, start again (one step)
      oregon_sync/                 agent + common package code (no tests, no controller code)
      ehr_bridge/                  clinical_extract.py + segment_test.py (the signed-off EHR runner the agent reuses)
      queries/3_ehr_extract/       the by-person EHR segment queries (segment_test.PACK resolves <bundle>/queries)
      ref/ona_user_pvids.csv       the client's user list for the ona CTE of S09 / S11 (one column PVID - IDs, no names)
      ref/document_roots.txt       the network share roots extract_documents may read (share paths only)
      MANIFEST.txt                 build time + sha256 of every file

Contains code, queries, templates and the user ID list only - no patient data, no secrets file, no passwords.
    py -m oregon_sync.build_agent_bundle       -> dist/oregon_sync_agent/ + dist/oregon_sync_agent_<date>.zip"""
from __future__ import annotations

import datetime
import hashlib
import shutil
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from oregon_sync.agent.config import STATE_DIR_NAME
from oregon_sync.agent.version import AGENT_VERSION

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
REFERENCE_FILES = ((ROOT / "etl" / "ref" / "oregano" / "ona_user_pvids.csv", "ref/ona_user_pvids.csv"),  # ehr.USER_LIST_FILES
                   (ROOT / "etl" / "ref" / "oregano" / "document_roots.txt", "ref/document_roots.txt"))  # config.DOCUMENT_ROOT_FILES
STATE = rf"%LOCALAPPDATA%\{STATE_DIR_NAME}"     # the agent's fixed state folder (config.local_app_dir), as cmd.exe writes it
TASK_NAME = "Oregon Sync Agent"
RUN_ARGS = "-m oregon_sync.agent.launcher"      # the launcher starts `-m oregon_sync.agent.main run` from the current version
TASK_TEMPLATE = "agent_task.xml"
ALWAYS_ON_TEMPLATE = "agent_task_always_on.xml"

# Fills the task template at install time from environment variables (USERDOMAIN, USERNAME, PYW, APP), XML-escaped, and
# writes UTF-16 with BOM (what schtasks /XML expects). Runs as  py -c "<RENDER_PY>" template out  inside 3_install_task.cmd,
# so it holds no % " & | < > ^ (chr(92) is a backslash).
RENDER_PY = (
    "import os,sys;from xml.sax.saxutils import escape as e;v=lambda k:e(os.environ[k]);"
    "t=open(sys.argv[1],encoding='utf-16').read();"
    "t=t.replace('@USER@',v('USERDOMAIN')+chr(92)+v('USERNAME')).replace('@PYTHONW@',v('PYW')).replace('@APP@',v('APP'));"
    "open(sys.argv[2],'w',encoding='utf-16').write(t)"
)

SETUP_CMD = r"""@echo off
rem Installs the Python packages of the sync agent into YOUR user profile (no admin rights needed).
rem Needs outbound HTTPS to pypi.org and files.pythonhosted.org this once.
cd /d "%~dp0"
py -m pip install --user --disable-pip-version-check -r requirements.txt || goto :failed
py -c "import boto3, oracledb, pytds, pypdf, PIL; print('OK - packages installed')" || goto :failed
pause
exit /b 0
:failed
echo.
echo Setup FAILED - send the messages above (they contain no patient data).
pause
exit /b 1
"""

SECRETS_CMD = r"""@echo off
rem Creates your secrets file @STATE@\.env.config (once), makes it readable by YOU only, and opens it
rem in Notepad: fill in the four values after the '=' and save. The file never leaves this machine and is not in this folder.
cd /d "%~dp0"
set "STATE=@STATE@"
set "SECRETS=%STATE%\.env.config"
if not exist "%STATE%" mkdir "%STATE%" || goto :failed
if not exist "%SECRETS%" copy /y "env.config.example" "%SECRETS%" >nul || goto :failed
icacls "%SECRETS%" /inheritance:r /grant:r "%USERDOMAIN%\%USERNAME%":F >nul || goto :failed
notepad "%SECRETS%"
exit /b 0
:failed
echo Could not create or protect the secrets file.
pause
exit /b 1
"""

CHECK_CMD = r"""@echo off
rem Checks settings, secrets, both queues, PM read-only login, EHR read and the work folder. PASS / FAIL lines only.
rem Checks the version the agent runs: this folder, or versions\<version> after an update (current.json).
cd /d "%~dp0"
set "AGENTDIR=%~dp0."
for /f "delims=" %%D in ('py -m oregon_sync.agent.launcher where') do set "AGENTDIR=%%D"
cd /d "%AGENTDIR%"
py -m oregon_sync.agent.main check --config "%AGENTDIR%\agent_config.json"
pause
"""

INSTALL_CMD = r"""@echo off
rem Makes the agent start (no window) when YOU log on, with this folder as its working folder. No admin rights needed.
rem First choice: a scheduled task for your user only (@TASK_TEMPLATE@ filled in, registered with schtasks /XML).
rem If Task Scheduler refuses: a startup entry in your registry (HKCU ...\Run, value OregonSyncAgent).
rem 5_uninstall.cmd removes both.
cd /d "%~dp0"
for /f "delims=" %%P in ('py -c "import os, sys; print(os.path.join(sys.exec_prefix, 'pythonw.exe'))"') do set "PYW=%%P"
if not exist "%PYW%" goto :failed
set "APP=%~dp0"
set "APP=%APP:~0,-1%"
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v OregonSyncAgentIcon /f >nul 2>&1
set "TASKXML=%TEMP%\oregon_sync_agent_task.xml"
py -c "@RENDER_PY@" "@TASK_TEMPLATE@" "%TASKXML%" || goto :failed
schtasks /Create /TN "@TASK_NAME@" /XML "%TASKXML%" /F
if errorlevel 1 goto :runkey
del "%TASKXML%" >nul 2>&1
echo Installed as scheduled task "@TASK_NAME@" - starts at your logon.
goto :done
:runkey
del "%TASKXML%" >nul 2>&1
set "RUNKEY=HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
reg add "%RUNKEY%" /v OregonSyncAgent /t REG_SZ /d "cmd /c start \"\" /D \"%APP%\" \"%PYW%\" @RUN_ARGS@" /f || goto :failed
echo Task Scheduler refused - installed as a startup entry (HKCU Run value OregonSyncAgent) - starts at your logon.
:done
pause
exit /b 0
:failed
if defined TASKXML del "%TASKXML%" >nul 2>&1
echo.
echo Could not install the agent - send the messages above (they contain no patient data).
pause
exit /b 1
"""

STOP_CMD = r"""@echo off
rem Asks the agent to stop: it finishes the command in progress, then exits. Delete the STOP file before starting it again.
cd /d "%~dp0"
if not exist "@STATE@" mkdir "@STATE@"
type nul > "@STATE@\STOP"
echo Stop requested. Before the next start delete @STATE@\STOP
pause
"""

RESTART_CMD = r"""@echo off
rem Restarts the agent in one step: asks it to stop, waits until it has exited (it first finishes a running command, up to
rem 15 minutes), removes the STOP file and starts it again (scheduled task, else directly). Use after changing
rem agent_config.json, the secrets file or the package files.
cd /d "%~dp0"
if not exist "@STATE@" mkdir "@STATE@"
py -m oregon_sync.agent.main is-running >nul 2>&1 || goto :stopped
type nul > "@STATE@\STOP"
echo Stop requested - waiting for the agent to finish its current command and exit ...
set /a WAITED=0
:wait
py -m oregon_sync.agent.main is-running >nul 2>&1 || goto :stopped
if %WAITED% GEQ 900 goto :timeout
timeout /t 5 /nobreak >nul
set /a WAITED+=5
goto :wait
:stopped
del "@STATE@\STOP" >nul 2>&1
schtasks /Run /TN "@TASK_NAME@" >nul 2>&1 && goto :started
for /f "delims=" %%P in ('py -c "import os, sys; print(os.path.join(sys.exec_prefix, 'pythonw.exe'))"') do set "PYW=%%P"
if not exist "%PYW%" goto :failed
start "" /D "%~dp0." "%PYW%" @RUN_ARGS@
:started
timeout /t 10 /nobreak >nul
py -m oregon_sync.agent.main is-running >nul 2>&1 || goto :failed
echo Agent restarted. The SmartLink icon next to the clock turns green within a minute.
pause
exit /b 0
:timeout
echo The agent is still busy after 15 minutes. It stops by itself when the command ends (STOP is set);
echo run 6_restart.cmd again later to start it.
pause
exit /b 1
:failed
echo The agent did not start. Run 2_check.cmd and send the FAIL lines, or the last lines of @STATE@\agent.log
echo (they contain no patient data).
pause
exit /b 1
"""

ALWAYS_ON_CMD = r"""@echo off
rem Makes the agent run 24x7: nobody has to be signed in, and it is started within 5 minutes after a reboot or if it ends.
rem Run it signed in as the agent's Windows user; that user needs the "Log on as a batch job" right, no administrator rights.
rem Windows asks for that user's password and keeps it in Task Scheduler: this file never sees it. Run it again after a
rem password change.
rem 4_stop.cmd still stops the agent (it stays stopped while the STOP file exists); 3_install_task.cmd goes back.
cd /d "%~dp0"
set "APP=%~dp0"
set "APP=%APP:~0,-1%"
for %%I in ("%APP%\..") do if /i "%%~nxI"=="versions" for %%R in ("%APP%\..\..") do set "APP=%%~fR"
if not exist "%LOCALAPPDATA%\oregon_sync\.env.config" goto :wronguser
for /f "delims=" %%P in ('py -c "import os, sys; print(os.path.join(sys.exec_prefix, 'pythonw.exe'))"') do set "PYW=%%P"
if not exist "%PYW%" goto :failed
set "TASKXML=%TEMP%\oregon_sync_agent_task.xml"
py -c "@RENDER_PY@" "@ALWAYS_ON_TEMPLATE@" "%TASKXML%" || goto :failed
echo Type the Windows password of %USERDOMAIN%\%USERNAME% when asked (nothing is shown while you type).
schtasks /Create /TN "@TASK_NAME@" /XML "%TASKXML%" /RU "%USERDOMAIN%\%USERNAME%" /RP * /F
if errorlevel 1 goto :refused
del "%TASKXML%" >nul 2>&1
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v OregonSyncAgent /f >nul 2>&1
py -m oregon_sync.agent.status_icon install "%APP%"
start "" "%PYW%" -m oregon_sync.agent.status_icon run
py -m oregon_sync.agent.main is-running >nul 2>&1 || goto :stopped
type nul > "@STATE@\STOP"
echo Waiting for the running agent to finish its current command ...
set /a WAITED=0
:wait
py -m oregon_sync.agent.main is-running >nul 2>&1 || goto :stopped
if %WAITED% GEQ 900 goto :timeout
timeout /t 5 /nobreak >nul
set /a WAITED+=5
goto :wait
:stopped
del "@STATE@\STOP" >nul 2>&1
schtasks /Run /TN "@TASK_NAME@" || goto :notstarted
timeout /t 20 /nobreak >nul
py -m oregon_sync.agent.main is-running >nul 2>&1 || goto :notstarted
echo Done: the agent runs 24x7. The icon next to the clock now shows its status. Now SIGN OUT and have the agent checked.
pause
exit /b 0
:wronguser
echo This Windows user has no agent settings. Sign in as the user the agent runs as, then run this file again.
pause
exit /b 1
:refused
del "%TASKXML%" >nul 2>&1
echo.
echo Windows refused the task; the agent was left as it was. Wrong password, or the user lacks the "Log on as a batch job"
echo right: ask the server administrator.
pause
exit /b 1
:timeout
echo The agent is still busy after 15 minutes. When its command ends, run 6_restart.cmd: it starts the new task.
pause
exit /b 1
:notstarted
echo The task is registered but the agent did not start. Run 2_check.cmd and send the FAIL lines, or the last lines of
echo @STATE@\agent.log and launcher.log (they contain no patient data).
pause
exit /b 1
:failed
echo Could not prepare the task - nothing was changed. Send the messages above (they contain no patient data).
pause
exit /b 1
"""

STATUS_ICON_CMD = r"""@echo off
rem Shows the agent's status next to the clock when the agent runs 24x7 (7_always_on.cmd: no icon of its own). Run it once,
rem signed in as the agent's Windows user: the icon starts now and at every sign-in. No password, no administrator rights.
rem Red = the agent is not running or not answering. 3_install_task.cmd and 5_uninstall.cmd remove the sign-in entry.
cd /d "%~dp0"
set "APP=%~dp0"
set "APP=%APP:~0,-1%"
for %%I in ("%APP%\..") do if /i "%%~nxI"=="versions" for %%R in ("%APP%\..\..") do set "APP=%%~fR"
for /f "delims=" %%P in ('py -c "import os, sys; print(os.path.join(sys.exec_prefix, 'pythonw.exe'))"') do set "PYW=%%P"
if not exist "%PYW%" goto :failed
py -m oregon_sync.agent.status_icon install "%APP%" || goto :failed
start "" "%PYW%" -m oregon_sync.agent.status_icon run
echo Done: the status icon is next to the clock (it may be in the hidden icons, the ^ arrow).
pause
exit /b 0
:failed
echo Could not set up the status icon - the agent itself is not affected. Send the messages above.
pause
exit /b 1
"""

UNINSTALL_CMD = r"""@echo off
rem Removes the agent's autostart: the scheduled task and the startup entry ("not found" is fine). Stop it with 4_stop.cmd.
rem This folder and @STATE@ (log, journal, secrets) are kept.
cd /d "%~dp0"
schtasks /Delete /TN "@TASK_NAME@" /F >nul 2>&1
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v OregonSyncAgent /f >nul 2>&1
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v OregonSyncAgentIcon /f >nul 2>&1
echo Autostart removed (scheduled task, startup entry and status icon entry, where present).
pause
"""

README = """# Oregon - sync agent package

Agent version @VERSION@, built @BUILT@ from the project sources - see `MANIFEST.txt` for the checksum of every file.

## What the agent does
It runs in your Windows session on this machine, asks an AWS queue (SQS) for work, and for each command reads the PM database
(SQL Server), the EHR (Oracle) or the document drop folder, writes the result to compressed files in a local work folder,
uploads them to the project's S3 bucket and sends back a small result message (counts, codes, file keys - no patient data).
Local work files are deleted after every command, also when it fails. Only one agent runs per user (a second start exits).

## What it does NOT do
- It never changes PM or EHR: read-only logins, **SELECT statements only** (`oregon_sync/agent/sql`, `queries/`), read-only
  transactions on the EHR. The check refuses a PM login that can INSERT / UPDATE / DELETE.
- Network at run time: **outbound HTTPS (443) to AWS SQS and S3 only**, plus the PM and EHR database connections on the
  local network. Nothing listens for incoming connections. (`setup.cmd` needs outbound HTTPS to pypi.org and
  files.pythonhosted.org once, to download the packages.)
- No patient data in its log, its messages or on screen.
- Large extracts (`extract_*` commands) run only inside the configured window (default 19:00-06:00).

## Install (once)
1. Copy this folder to the machine, e.g. `C:\\oregon_sync_agent`.
2. Double-click **`setup.cmd`** - installs the pinned packages in `requirements.txt` into your user profile (no admin).
3. Copy `agent_config.example.json` to **`agent_config.json`** in this folder and replace every `REPLACE-...` value.
   It holds no passwords (the agent refuses a config with secret-like keys).
4. Double-click **`1_set_secrets.cmd`** - creates `@STATE@\\.env.config`, readable by you only, and opens it
   in Notepad. Fill in `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `PM_PASSWORD`, `EHR_PASSWORD` and save.
   Never copy, email or upload this file.
5. Double-click **`2_check.cmd`** - every line must say `PASS`. A `FAIL <CODE>` line names what to fix.
6. Double-click **`3_install_task.cmd`** - the agent then starts (no window) each time you log on. It registers a scheduled
   task "Oregon Sync Agent" for your user only; if Task Scheduler refuses, it adds a startup entry to your registry
   (`HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run`, value `OregonSyncAgent`) instead, and says which one it used.
   **Neither method has been run on the client machine yet** - check the message it prints.
   To start right away: `schtasks /Run /TN "Oregon Sync Agent"` (task) or log off and on (startup entry).

## PM connection encryption
`"pm_allow_unencrypted": true` lets the agent log in to the PM SQL Server without TLS (accepted for now). To encrypt, set
`"pm_cafile"` to the PEM file of the CA that signed the SQL Server certificate (needs the `pyOpenSSL` package; without it the
agent refuses to start with `PM_TLS_UNAVAILABLE` rather than log in unencrypted). With neither setting it refuses with
`PM_ENCRYPTION_NOT_CONFIGURED`.

## Stop / start / remove
- Stop: double-click **`4_stop.cmd`** (creates `@STATE@\\STOP`); the agent finishes the current command and exits.
- Restart in one step (after changing `agent_config.json`, the secrets or the package files): **`6_restart.cmd`**.
- Start again by hand: delete `@STATE@\\STOP`, then log off/on or run `schtasks /Run /TN "Oregon Sync Agent"`.
  The agent refuses to start while the STOP file exists or while another agent of yours is running.
- Run 24x7, nobody signed in: **`7_always_on.cmd`**, signed in as the agent's user, who needs the "Log on as a batch job" right
  (no administrator rights). It is started every 5 minutes, also after a reboot. Windows asks for that user's password; run it again
  after a password change. There is no tray icon then. `3_install_task.cmd` goes back to "only while signed in".
- Status icon for the 24x7 agent: **`8_status_icon.cmd`** (once, no password; `7_always_on.cmd` also does it). The icon next to
  the clock shows the agent's colour and hover text from `@STATE@\\status.json`; red = not running or not answering.
- Remove the autostart: **`5_uninstall.cmd`** (deletes the scheduled task and the startup entry, where present).

## Updates
Versions are semantic, MAJOR.MINOR.PATCH (this folder: @VERSION@): a new feature raises MAJOR, a minor enhancement
MINOR, a bug fix PATCH. The tray tooltip and `agent.log` (`agent_started ... version=`) show the version running.
The agent can update itself from signed releases (command `update_agent`, only to a newer version): a new version is
installed next to this one in `versions\\<version>\\` (e.g. `versions\\2.0.1\\`, with a copy of `agent_config.json`),
checked, and named in `current.json`; the autostart runs the launcher, which starts the version named there and goes back
to the previous one if the new one does not start (`@STATE@\\launcher.log`). This folder is never changed by an update.
After an update, change settings in `versions\\<version>\\agent_config.json` (`2_check.cmd` checks that one). Delete
`current.json` to run this folder again.

## Where things are
| Path | What |
|---|---|
| `@STATE@\\agent.log` | log (size-rotated, a few MB; counts and codes only) |
| `@STATE@\\journal.jsonl` | finished commands, so a repeated message is not run twice |
| `@STATE@\\work\\` | temporary work files (deleted after each command) |
| `@STATE@\\.env.config` | your secrets (created by step 4; not in this folder) |
"""


def task_xml(user: str, pythonw: str, app: str, always_on: bool = False) -> str:
    """Task Scheduler 1.2 definition, running as `user` (least privilege): at that user's logon only, or with always_on signed in
    or not - every 5 minutes, which also covers a reboot and does nothing while the agent runs (no boot trigger: Windows lets
    only administrators register one, and the agent's user only has "Log on as a batch job"). One
    instance at a time, no execution time limit: `pythonw -m oregon_sync.agent.launcher` in folder `app`. Values are
    XML-escaped; the bundle ships it with @USER@ / @PYTHONW@ / @APP@ placeholders that RENDER_PY fills in at install time."""
    user, pythonw, app = escape(user), escape(pythonw), escape(app)
    triggers = """    <TimeTrigger>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>""" if always_on else f"""    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
    </LogonTrigger>"""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Oregon sync agent: read-only PM / EHR / document extracts to S3, commands from SQS</Description>
  </RegistrationInfo>
  <Triggers>
{triggers}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>{"Password" if always_on else "InteractiveToken"}</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{pythonw}</Command>
      <Arguments>{RUN_ARGS}</Arguments>
      <WorkingDirectory>{app}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _fill(text: str, built: str = "") -> str:
    values = {"@STATE@": STATE, "@TASK_NAME@": TASK_NAME, "@TASK_TEMPLATE@": TASK_TEMPLATE, "@ALWAYS_ON_TEMPLATE@": ALWAYS_ON_TEMPLATE, "@RUN_ARGS@": RUN_ARGS,
              "@RENDER_PY@": RENDER_PY, "@BUILT@": built, "@VERSION@": AGENT_VERSION}
    for placeholder, value in values.items():
        text = text.replace(placeholder, value)
    return text


def readme(built: str) -> str:
    return _fill(README, built)


GENERATED = {"setup.cmd": SETUP_CMD, "1_set_secrets.cmd": SECRETS_CMD, "2_check.cmd": CHECK_CMD,
             "3_install_task.cmd": INSTALL_CMD, "4_stop.cmd": STOP_CMD, "5_uninstall.cmd": UNINSTALL_CMD,
             "6_restart.cmd": RESTART_CMD, "7_always_on.cmd": ALWAYS_ON_CMD,
             "8_status_icon.cmd": STATUS_ICON_CMD}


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
    out += list(REFERENCE_FILES)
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
    for rel, text in {**GENERATED, "README.md": README}.items():
        newline = "\r\n" if rel.endswith(".cmd") else "\n"  # cmd.exe needs CRLF
        (target / rel).write_text(_fill(text, built), encoding="utf-8", newline=newline)
    for name, always_on in ((TASK_TEMPLATE, False), (ALWAYS_ON_TEMPLATE, True)):
        template = task_xml("@USER@", "@PYTHONW@", "@APP@", always_on)  # utf-16-le + explicit BOM: fixed whatever the host
        (target / name).write_text("\ufeff" + template, encoding="utf-16-le", newline="\r\n")
    lines = [f"{NAME} agent version {AGENT_VERSION} built {built}", "sha256  path"]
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
