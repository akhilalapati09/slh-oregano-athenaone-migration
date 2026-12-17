"""The client package builds from the sources, is self-contained, and carries no data or secrets.
   python -m pytest ehr_bridge/tests -q"""
from __future__ import annotations

import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build_bundle as bb  # noqa: E402


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    return bb.build(tmp_path_factory.mktemp("dist"), today="2026-11-20 10:00")


def test_package_has_the_expected_layout(bundle):
    folder, _ = bundle
    for rel in ("README.md", "requirements.txt", "setup.cmd", "1_test_queries.cmd", "2_extract_by_person.cmd",
                "3_extract_all_patients.cmd", "4_run_audits.cmd", "5_test_file_access.cmd", "6_match_appointments.cmd",
                "MANIFEST.txt", "app/segment_test.py",
                "app/clinical_extract.py", "app/run_audit.py", "queries/4_ehr_audit/EHR_A6_history_sources.sql",
                "queries/README_clinical_signoff.md", "queries/3_ehr_extract/EHR_S09_documents_index.sql",
                "queries/3_ehr_extract_all_patients/EHR_S09_documents_index.sql",
                "queries/1_pm_extract/PM_E04_included_patient_ids.sql", "queries/4_ehr_audit/EHR_A0_access_check.sql"):
        assert (folder / rel).is_file(), rel
    assert not list(folder.rglob("__pycache__"))


def test_requirements_are_pinned_and_include_oracledb(bundle):
    folder, _ = bundle
    reqs = [ln for ln in (folder / "requirements.txt").read_text(encoding="utf-8").splitlines() if ln and ln[0] != "#"]
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*", r) for r in reqs), reqs
    assert "oracledb==26.1.0" in reqs


def test_cmd_files_use_crlf_and_relative_paths(bundle):
    folder, _ = bundle
    for f in folder.glob("*.cmd"):
        raw = f.read_bytes()
        assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""), f.name
        assert b'cd /d "%~dp0"' in raw and b"tsclient" not in raw.lower(), f.name


def test_app_inside_the_package_uses_the_package_queries(bundle):
    folder, _ = bundle
    code = ("import sys; sys.path.insert(0, r'%s'); import clinical_extract as ce; "
            "print(ce.st.PACK); print(len(ce.query_jobs(sorted(ce.SEGMENT_DIR.glob('EHR_S0*.sql'))))); "
            "print(len(ce.all_jobs(sorted(ce.ALL_DIR.glob('EHR_S0*.sql')))))") % (folder / "app")
    out = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert Path(out[0]) == folder / "queries" and int(out[1]) == int(out[2]) == 12


def test_manifest_lists_every_file_with_its_checksum(bundle):
    folder, _ = bundle
    listed = {ln.split("  ", 1)[1] for ln in (folder / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()[2:]}
    actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file() and p.name != "MANIFEST.txt"}
    assert listed == actual


def test_zip_mirrors_the_folder_and_holds_no_data_or_secrets(bundle):
    folder, zpath = bundle
    with zipfile.ZipFile(zpath) as z:
        names = z.namelist()
        assert len(names) == sum(1 for p in folder.rglob("*") if p.is_file())
        assert not [n for n in names if re.search(r"\.(csv|xlsx|txt\.bak|env|pem|key)$|password|credential", n, re.I)]
        assert all(n.startswith("oregon_ehr_extract/") for n in names)


def test_launchers_hold_no_control_characters_and_call_files_that_are_in_the_package(tmp_path):
    """2026-11-25: the file access launcher was written with a form feed instead of a backslash-f and could not start."""
    import re
    folder, _ = bb.build(tmp_path)
    seen = set()
    for cmd in folder.glob("*.cmd"):
        data = cmd.read_bytes()
        assert not [b for b in data if b < 32 and b not in (9, 10, 13)], cmd.name
        for script in re.findall(r"py app\\(\w+[.]py)", data.decode("utf-8")):
            seen.add(script)
            assert (folder / "app" / script).is_file(), (cmd.name, script)
    assert {"file_access_test.py", "run_audit.py", "match_appointments.py"} <= seen
