"""The agent install package builds from the sources, imports on its own, and carries no secrets, tests or data.
   py -m pytest oregon_sync/agent/tests/test_bundle.py -q"""
from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from oregon_sync import build_agent_bundle as bb

CMDS = ("setup.cmd", "1_set_secrets.cmd", "2_check.cmd", "3_install_task.cmd", "4_stop.cmd")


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
    for rel in ("README.md", "requirements.txt", "agent_config.example.json", "env.config.example",
                "oregon_sync/__init__.py", "oregon_sync/agent/main.py", "oregon_sync/agent/handlers.py",
                "oregon_sync/agent/sql/ehr/changed_patients.sql", "oregon_sync/common/protocol.py",
                "ehr_bridge/clinical_extract.py", "ehr_bridge/segment_test.py", "queries/3_ehr_extract/EHR_S01_problems.sql"):
        assert (folder / rel).is_file(), rel
    assert not (folder / "oregon_sync" / "build_agent_bundle.py").exists()
    assert not (folder / "oregon_sync" / "agent" / "requirements.txt").exists()
    data = re.compile(r"\.(csv|gz|xlsx|log|jsonl|pem|key|txt)$", re.IGNORECASE)
    assert not [p for p in folder.rglob("*") if data.search(p.name) and p.name not in ("MANIFEST.txt", "requirements.txt")]


def test_env_example_has_keys_without_values(bundle):
    folder, _ = bundle
    pairs = [ln.split("=", 1) for ln in (folder / "env.config.example").read_text(encoding="utf-8").splitlines()
             if ln and not ln.startswith("#")]
    assert [k for k, _ in pairs] == ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "PM_PASSWORD", "EHR_PASSWORD"]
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
    assert "/inheritance:r" in text["1_set_secrets.cmd"] and '"%USERNAME%":F' in text["1_set_secrets.cmd"]
    assert "notepad" in text["1_set_secrets.cmd"] and r"%LOCALAPPDATA%\oregon_sync" in text["1_set_secrets.cmd"]
    assert "-m oregon_sync.agent.main check --config" in text["2_check.cmd"]
    assert 'schtasks /Create /TN "Oregon Sync Agent" /SC ONLOGON' in text["3_install_task.cmd"]
    assert "-m oregon_sync.agent.main run" in text["3_install_task.cmd"] and "/F" in text["3_install_task.cmd"]
    assert r"%LOCALAPPDATA%\oregon_sync\STOP" in text["4_stop.cmd"]


def test_bundle_imports_with_only_the_bundle_on_path(bundle, tmp_path):
    folder, _ = bundle
    code = (f"import sys; sys.path.insert(0, r'{folder}'); import oregon_sync.agent.main as m; "
            "from ehr_bridge import clinical_extract as ce; print(m.__file__); print(ce.st.PACK); "
            "print(len(sorted(ce.SEGMENT_DIR.glob('EHR_S0*.sql'))))")
    out = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, check=True,
                         cwd=tmp_path).stdout.split("\n")
    assert Path(out[0]).is_relative_to(folder) and Path(out[1]) == folder / "queries" and int(out[2]) == 10
