"""The agent install package builds from the sources, imports on its own, and carries no secrets, tests or data.
   py -m pytest oregon_sync/agent/tests/test_bundle.py -q"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from oregon_sync import build_agent_bundle as bb
from oregon_sync.agent.version import AGENT_VERSION

CMDS = ("setup.cmd", "1_set_secrets.cmd", "2_check.cmd", "3_install_task.cmd", "4_stop.cmd", "5_uninstall.cmd",
        "6_restart.cmd", "7_always_on.cmd", "8_status_icon.cmd")
TASK_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    return bb.build(tmp_path_factory.mktemp("dist"), today="2026-11-23 10:00")


def test_bundle_contains_cmds_with_crlf_and_manifest(bundle):
    folder, zpath = bundle
    for name in CMDS:
        raw = (folder / name).read_bytes()
        assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""), name
        assert b'cd /d "%~dp0"' in raw, name
    assert not list(folder.rglob(".env*")) and not list(folder.rglob("*.env.config"))
    assert not [p for p in folder.rglob("*") if p.is_dir() and p.name in ("tests", "__pycache__")]
    lines = (folder / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()[2:]
    listed = dict(reversed(line.split("  ", 1)) for line in lines)
    actual = {p.relative_to(folder).as_posix(): p for p in folder.rglob("*") if p.is_file() and p.name != "MANIFEST.txt"}
    assert set(listed) == set(actual)
    assert all(hashlib.sha256(actual[rel].read_bytes()).hexdigest() == sha for rel, sha in listed.items())
    with zipfile.ZipFile(zpath) as z:
        assert sorted(z.namelist()) == sorted(f"oregon_sync_agent/{p.relative_to(folder).as_posix()}"
                                              for p in folder.rglob("*") if p.is_file())
    assert zpath.name == "oregon_sync_agent_20261123.zip"


def test_bundle_layout(bundle):
    folder, _ = bundle
    for rel in ("README.md", "requirements.txt", "agent_config.example.json", "env.config.example", "agent_task.xml",
                "oregon_sync/__init__.py", "oregon_sync/agent/main.py", "oregon_sync/agent/handlers.py",
                "oregon_sync/agent/sql/ehr/changed_patients.sql", "oregon_sync/common/protocol.py",
                "ehr_bridge/clinical_extract.py", "ehr_bridge/segment_test.py", "queries/3_ehr_extract/EHR_S01_problems.sql"):
        assert (folder / rel).is_file(), rel
    assert not (folder / "oregon_sync" / "build_agent_bundle.py").exists()
    assert not (folder / "oregon_sync" / "agent" / "requirements.txt").exists()
    data = re.compile(r"\.(csv|gz|xlsx|log|jsonl|pem|key|txt)$", re.IGNORECASE)
    allowed = ("MANIFEST.txt", "requirements.txt", "ona_user_pvids.csv", "document_roots.txt")
    roots = (folder / "ref" / "document_roots.txt").read_text(encoding="utf-8").splitlines()       # share paths only
    assert roots and all(r.startswith(("#", "\\\\")) for r in roots if r)
    assert not [p for p in folder.rglob("*") if data.search(p.name) and p.name not in allowed]
    users = (folder / "ref" / "ona_user_pvids.csv").read_text(encoding="utf-8").splitlines()   # user IDs only, no names
    assert users[0] == "PVID" and all(u.isdigit() for u in users[1:]) and len(users) > 1


def test_env_example_has_keys_without_values(bundle):
    folder, _ = bundle
    pairs = [ln.split("=", 1) for ln in (folder / "env.config.example").read_text(encoding="utf-8").splitlines()
             if ln and not ln.startswith("#")]
    assert [k for k, _ in pairs] == ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "PM_PASSWORD", "EHR_PASSWORD",
                                     "QUERY_PACK_KEY"]
    assert all(v == "" for _, v in pairs)


def test_requirements_pinned_with_botocore_new_enough(bundle):
    folder, _ = bundle
    reqs = [ln for ln in (folder / "requirements.txt").read_text(encoding="utf-8").splitlines() if ln and ln[0] != "#"]
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*", r) for r in reqs), reqs
    pins = dict(r.split("==") for r in reqs)
    assert {"boto3", "botocore", "oracledb", "python-tds"} <= set(pins)
    assert tuple(int(x) for x in pins["botocore"].split(".")[:2]) >= (1, 36)


def test_cmds_do_what_the_readme_says(bundle):
    folder, _ = bundle
    text = {name: (folder / name).read_text(encoding="utf-8") for name in CMDS}
    assert "py -m pip install --user" in text["setup.cmd"] and "-r requirements.txt" in text["setup.cmd"]
    assert "/inheritance:r" in text["1_set_secrets.cmd"] and r'"%USERDOMAIN%\%USERNAME%":F' in text["1_set_secrets.cmd"]
    assert "notepad" in text["1_set_secrets.cmd"] and r"%LOCALAPPDATA%\oregon_sync" in text["1_set_secrets.cmd"]
    assert "-m oregon_sync.agent.main check --config" in text["2_check.cmd"]
    install = text["3_install_task.cmd"]
    assert 'schtasks /Create /TN "Oregon Sync Agent" /XML "%TASKXML%" /F' in install and "/SC ONLOGON" not in install
    assert bb.RENDER_PY in install and r"%TEMP%" in install and 'del "%TASKXML%"' in install
    assert r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run" in install and "/v OregonSyncAgent" in install
    assert "-m oregon_sync.agent.launcher" in install and "scheduled task" in install and "startup entry" in install
    assert "-m oregon_sync.agent.main run" not in install          # autostart goes through the launcher (self-update)
    assert r"%LOCALAPPDATA%\oregon_sync\STOP" in text["4_stop.cmd"]
    uninstall = text["5_uninstall.cmd"]
    assert 'schtasks /Delete /TN "Oregon Sync Agent" /F' in uninstall and "reg delete" in uninstall
    assert "/v OregonSyncAgent" in uninstall


def test_readme_states_network_and_untested_install():
    readme = bb.readme("x")
    assert "pypi.org" in readme and "files.pythonhosted.org" in readme and "SQS and S3 only" in readme
    assert "Neither method has been run on the client machine yet" in readme and "5_uninstall.cmd" in readme


def test_task_xml_is_well_formed_and_escapes_values():
    root = ET.fromstring(bb.task_xml(r"DOM\TEST&USER", r"C:\Py <3>\pythonw.exe", r"C:\a&b"))
    assert root.find("t:Triggers/t:LogonTrigger/t:UserId", TASK_NS).text == r"DOM\TEST&USER"
    principal = root.find("t:Principals/t:Principal", TASK_NS)
    assert principal.find("t:UserId", TASK_NS).text == r"DOM\TEST&USER"
    assert principal.find("t:LogonType", TASK_NS).text == "InteractiveToken"
    assert principal.find("t:RunLevel", TASK_NS).text == "LeastPrivilege"
    settings = root.find("t:Settings", TASK_NS)
    assert settings.find("t:MultipleInstancesPolicy", TASK_NS).text == "IgnoreNew"
    assert settings.find("t:ExecutionTimeLimit", TASK_NS).text == "PT0S"
    exec_ = root.find("t:Actions/t:Exec", TASK_NS)
    assert exec_.find("t:Command", TASK_NS).text == r"C:\Py <3>\pythonw.exe"
    assert exec_.find("t:Arguments", TASK_NS).text == "-m oregon_sync.agent.launcher"
    assert exec_.find("t:WorkingDirectory", TASK_NS).text == r"C:\a&b"


def test_bundle_task_template_is_utf16_with_bom_and_renders_from_environment(bundle, tmp_path):
    folder, _ = bundle
    raw = (folder / "agent_task.xml").read_bytes()
    assert raw.startswith(b"\xff\xfe") and raw.decode("utf-16").count("@USER@") == 2
    out = tmp_path / "task.xml"
    env = {**os.environ, "USERDOMAIN": "DOM", "USERNAME": "test&user", "PYW": r"C:\Py\pythonw.exe", "APP": r"C:\agent"}
    subprocess.run([sys.executable, "-I", "-B", "-c", bb.RENDER_PY, str(folder / "agent_task.xml"), str(out)], env=env,
                   check=True, cwd=tmp_path)
    rendered = out.read_bytes()
    assert rendered.startswith(b"\xff\xfe") and "@" not in rendered.decode("utf-16")
    root = ET.fromstring(rendered)
    assert root.find("t:Triggers/t:LogonTrigger/t:UserId", TASK_NS).text == r"DOM\test&user"
    assert root.find("t:Actions/t:Exec/t:Command", TASK_NS).text == r"C:\Py\pythonw.exe"
    assert root.find("t:Actions/t:Exec/t:WorkingDirectory", TASK_NS).text == r"C:\agent"
    assert not [c for c in '%"&|<>^' if c in bb.RENDER_PY]  # safe inside: py -c "..." on a cmd line


def test_bundle_imports_with_only_the_bundle_on_path(bundle, tmp_path):
    folder, _ = bundle
    code = (f"import sys; sys.path.insert(0, r'{folder}'); import oregon_sync.agent.main as m; "
            "from ehr_bridge import clinical_extract as ce; print(m.__file__); print(ce.st.PACK); "
            "print(len(sorted(ce.SEGMENT_DIR.glob('EHR_S0*.sql'))))")
    out = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, check=True,
                         cwd=tmp_path).stdout.split("\n")
    assert Path(out[0]).is_relative_to(folder) and Path(out[1]) == folder / "queries" and int(out[2]) == 10


def test_restart_cmd_stops_waits_clears_and_starts(bundle):
    folder, _ = bundle
    text = (folder / "6_restart.cmd").read_text(encoding="utf-8")
    stop = text.index(r'type nul > "')
    order = [stop] + [text.index(s, stop) for s in (":wait", "is-running", ":stopped", r'del "', "schtasks /Run",
                                                       "-m oregon_sync.agent.launcher")]
    assert order == sorted(order)
    assert "GEQ 900" in text and r"oregon_sync\STOP" in text and "Oregon Sync Agent" in text and "@" not in text.replace("@echo", "")


def test_check_cmd_checks_the_current_version(bundle):
    folder, _ = bundle
    text = (folder / "2_check.cmd").read_text(encoding="utf-8")
    assert "-m oregon_sync.agent.launcher where" in text and "-m oregon_sync.agent.main check --config" in text
    assert text.index("launcher where") < text.index("main check")


def test_launcher_is_in_the_bundle_and_the_readme_explains_updates(bundle):
    folder, _ = bundle
    assert (folder / "oregon_sync" / "agent" / "launcher.py").is_file()
    readme = (folder / "README.md").read_text(encoding="utf-8")
    assert "versions" in readme and "current.json" in readme and "launcher.log" in readme


def test_the_readme_and_manifest_name_the_agent_version(bundle):
    folder, _ = bundle
    readme = (folder / "README.md").read_text(encoding="utf-8")
    assert f"Agent version {AGENT_VERSION}" in readme and "semantic" in readme      # Updates: how versions are named
    assert f"agent version {AGENT_VERSION}" in (folder / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()[0]
    assert (folder / "oregon_sync" / "agent" / "version.py").is_file()


def test_always_on_task_runs_signed_out_and_is_started_every_five_minutes_without_a_boot_trigger():
    root = ET.fromstring(bb.task_xml(r"DOM\user", "pythonw.exe", r"C:\agent", always_on=True))
    principal = root.find("t:Principals/t:Principal", TASK_NS)
    assert principal.find("t:LogonType", TASK_NS).text == "Password"          # S4U would have no access to the file shares
    assert principal.find("t:RunLevel", TASK_NS).text == "LeastPrivilege"
    assert root.find("t:Triggers/t:BootTrigger", TASK_NS) is None   # Windows lets only administrators register a boot trigger
    repeat = root.find("t:Triggers/t:TimeTrigger/t:Repetition", TASK_NS)
    assert repeat.find("t:Interval", TASK_NS).text == "PT5M" and repeat.find("t:Duration", TASK_NS) is None   # no end
    assert root.find("t:Triggers/t:LogonTrigger", TASK_NS) is None
    assert root.find("t:Settings/t:MultipleInstancesPolicy", TASK_NS).text == "IgnoreNew"


def test_always_on_cmd_registers_first_then_swaps_the_running_agent(bundle):
    folder, _ = bundle
    text = (folder / "7_always_on.cmd").read_text(encoding="utf-8")
    order = [text.index(s) for s in (r"oregon_sync\.env.config", "schtasks /Create", "if errorlevel 1 goto :refused",
                                     "reg delete", 'type nul > "', "\n:wait", "\n:stopped", "schtasks /Run")]
    assert order == sorted(order)                                # a refused registration leaves the old setup running
    assert '/RU "%USERDOMAIN%\\%USERNAME%" /RP *' in text          # Windows asks for the password: never in the file or a log
    assert "agent_task_always_on.xml" in text and bb.RENDER_PY in text
    assert (folder / "agent_task_always_on.xml").read_bytes().startswith(b"\xff\xfe")


def test_always_on_cmd_does_not_ask_for_administrator_rights(bundle):
    text = (bundle[0] / "7_always_on.cmd").read_text(encoding="utf-8")
    assert "Run as administrator" not in text and "Log on as a batch job" in text


def test_always_on_cmd_uses_the_fixed_folder_when_started_from_an_installed_version(bundle):
    text = (bundle[0] / "7_always_on.cmd").read_text(encoding="utf-8")
    assert 'if /i "%%~nxI"=="versions"' in text
