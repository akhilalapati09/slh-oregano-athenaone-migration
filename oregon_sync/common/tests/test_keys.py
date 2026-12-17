"""Unit tests for oregon_sync/common/keys.py. Synthetic data only.
   py -m pytest oregon_sync -q"""
from __future__ import annotations

import pytest

from oregon_sync.common import keys

SHA = "ab" + "c" * 62


def test_keys_have_no_input_names():
    assert keys.batch_prefix("acme", "run1", "b0001") == "acme/sync/run1/batches/b0001/"
    assert keys.part_key("acme", "run1", "b0001", "pm", "part-0001.csv.gz") == "acme/sync/run1/batches/b0001/pm/part-0001.csv.gz"
    assert keys.snapshot_key("acme", "run1", "PATIENT") == "acme/sync/run1/snapshots/PATIENT.csv.gz"
    assert keys.document_key("acme", SHA, ".PDF") == f"acme/sync/documents/ab/{SHA}.pdf"
    assert keys.document_key("acme", SHA, "") == f"acme/sync/documents/ab/{SHA}"
    with pytest.raises(ValueError):
        keys.part_key("acme", "run1", "b0001", "pm", "TESTPATIENT, JOHN")
    with pytest.raises(ValueError):
        keys.snapshot_key("acme", "run1", "a/b")


@pytest.mark.parametrize("source", ["pm", "ehr", "attachments", "control"])
def test_part_key_accepts_known_sources(source):
    assert keys.part_key("acme", "r", "b", source, "x.gz").endswith(f"/{source}/x.gz")


def test_part_key_rejects_unknown_source():
    with pytest.raises(ValueError):
        keys.part_key("acme", "r", "b", "other", "x.gz")


@pytest.mark.parametrize("bad", ["TESTPATIENT, JOHN", "a/b", "a\b", "..", ".", "", "a b", "01/15/1970"])
def test_bad_id_components_rejected(bad):
    calls = [] if bad == "a/b" else [lambda: keys.batch_prefix(bad, "r", "b")]   # the client alone may be a folder path
    for call in calls + [
        lambda: keys.batch_prefix("c", bad, "b"),
        lambda: keys.batch_prefix("c", "r", bad),
        lambda: keys.snapshot_key("c", "r", bad),
    ]:
        with pytest.raises(ValueError):
            call()


@pytest.mark.parametrize("sha", ["", "AB" + "c" * 62, "ab" * 31, "ab" * 33, "g" * 64])
def test_bad_sha_rejected(sha):
    with pytest.raises(ValueError):
        keys.document_key("acme", sha, "")


@pytest.mark.parametrize("suffix", ["pdf", ".", "./x", ".p/f", ".pdf ", ".TESTPATIENT, JOHN"])
def test_bad_suffix_rejected(suffix):
    with pytest.raises(ValueError):
        keys.document_key("acme", SHA, suffix)


@pytest.mark.parametrize("value, expected", [
    ("D-1.a_b", True), ("DOC123", True), ("Smith J letter", False), ("a/b", False), ("", False), (".", False),
    ("..", False), (5, False), (None, False),
])
def test_is_id(value, expected):
    assert keys.is_id(value) is expected


# ---------- the client component may be a folder path inside a shared bucket (e.g. migration/Oregon) ----------

def test_client_may_be_a_folder_path_of_up_to_four_parts():
    assert keys.batch_prefix("migration/Oregon", "r1", "b0001") == "migration/Oregon/sync/r1/batches/b0001/"
    assert keys.snapshot_key("migration/Oregon", "r1", "PatientProfile") == \
        "migration/Oregon/sync/r1/snapshots/PatientProfile.csv.gz"
    assert keys.document_key("a/b/c/d", "0" * 64, ".PDF") == f"a/b/c/d/sync/documents/00/{'0' * 64}.pdf"
    assert keys.is_folder("migration/Oregon") and keys.is_folder("acme")


@pytest.mark.parametrize("client", ["", "/acme", "acme/", "a//b", "a/../b", "a/./b", "a/b/c/d/e", "a b/c", "a\b", "..", 7])
def test_client_folder_rejects_unsafe_paths(client):
    assert not keys.is_folder(client)
    if isinstance(client, str):
        with pytest.raises(ValueError):
            keys.batch_prefix(client, "r1", "b0001")


def test_other_components_still_reject_a_path_separator():
    for call in (lambda: keys.batch_prefix("acme", "r/1", "b0001"), lambda: keys.batch_prefix("acme", "r1", "b/1"),
                 lambda: keys.snapshot_key("acme", "r1", "a/b")):
        with pytest.raises(ValueError):
            call()


# ---------- extract_documents: <client>/sync/documents/<patient id>/<document id>_<original file name> ----------

@pytest.mark.parametrize("name, expected", [
    ("Scan 2020 (1).PDF", "Scan_2020_1.pdf"),            # unsafe characters -> '_', runs collapsed, extension lower case
    ("lab_result-03.04.2020.tif", "lab_result-03.04.2020.tif"),
    ("README", "README"),
    ("###.pdf", "file.pdf"),                              # nothing usable left -> 'file'
    ("..", "file"),
    (".hidden", "hidden"),
    ("a.p df", "a.pdf"),
])
def test_patient_document_key_keeps_the_original_name_made_safe(name, expected):
    assert keys.patient_document_key("migration/Oregon", "TP-1001", "48213977", name) == \
        f"migration/Oregon/sync/documents/TP-1001/48213977_{expected}"


def test_patient_document_key_takes_only_the_file_name_of_a_path():
    assert keys.patient_document_key("acme", "TP-1", "9", r"\server\share\2019\..\Scan.pdf").endswith("/TP-1/9_Scan.pdf")
    assert keys.patient_document_key("acme", "TP-1", "9", "a/b/c.jpg").endswith("/TP-1/9_c.jpg")


def test_patient_document_key_with_an_attachment_id_tells_two_files_of_one_document_apart():
    assert keys.patient_document_key("acme", "TP-1", "9", "Scan.pdf", attachment_id="7") == \
        "acme/sync/documents/TP-1/9-7_Scan.pdf"


def test_patient_document_key_caps_long_names():
    key = keys.patient_document_key("acme", "TP-1", "9", "x" * 500 + ".pdf")
    assert key.endswith(".pdf") and len(key.rsplit("/", 1)[1]) == len("9_") + keys.MAX_NAME_CHARS + len(".pdf")


@pytest.mark.parametrize("patient, doc, att", [("", "9", ""), ("TP 1", "9", ""), ("TP-1", "a/b", ""), ("TP-1", "..", ""),
                                               ("TP-1", "9", "x y")])
def test_patient_document_key_refuses_bad_ids(patient, doc, att):
    with pytest.raises(ValueError):
        keys.patient_document_key("acme", patient, doc, "Scan.pdf", attachment_id=att)
