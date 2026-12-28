"""Unit tests for the documents_bucket command option (agent 3.8.0, user 12/28): the document FILES of a run go to the bucket
the controller names - slh-rpa-intg for tests, slh-rpa (PROD) for athena loads, Identity Name = bucket name - while the
metadata parts, query packs and updates stay in the configured bucket. Any other bucket is refused before anything is read.
Synthetic PM files (TESTPATIENT); fake uploaders.
   py -m pytest oregon_sync/agent/tests/test_documents_bucket.py -q"""
from __future__ import annotations

from oregon_sync.agent import handlers as h
from oregon_sync.agent.tests.test_extract_pm_files import CLIENT, RUN, FakePmFiles, _ctx, _file, _key, _pdf, _run
from oregon_sync.agent.tests.test_handlers import FakeUploader
from oregon_sync.common import keys

PART = keys.part_key(CLIENT, RUN, "b1", "pm_files", "documents.csv.gz")


def _setup(tmp_path):
    pdf = _pdf()
    pm = FakePmFiles([(_file(11, "Scan_TESTPATIENT.pdf", pdf), pdf)])
    config, prod = FakeUploader(), FakeUploader()
    ctx = _ctx(tmp_path, pm, config)
    ctx.uploader_for = lambda bucket: {"slh-rpa": prod}[bucket]
    return ctx, pm, config, prod


def test_document_files_go_to_the_named_bucket_and_the_part_stays_in_the_config_bucket(tmp_path):
    ctx, _pm, config, prod = _setup(tmp_path)
    result = _run(ctx, documents_bucket="slh-rpa")
    assert result.status == "ok"
    assert prod.uploaded_keys() == [_key(11, "Scan_TESTPATIENT.pdf")]
    assert config.uploaded_keys() == [PART]


def test_without_the_option_everything_goes_to_the_config_bucket(tmp_path):
    ctx, _pm, config, prod = _setup(tmp_path)
    _run(ctx)
    assert config.uploaded_keys() == [_key(11, "Scan_TESTPATIENT.pdf"), PART] and prod.uploaded_keys() == []


def test_the_config_bucket_by_name_uses_the_config_uploader(tmp_path):
    ctx, _pm, config, prod = _setup(tmp_path)
    ctx.config_bucket = "slh-rpa-intg"
    _run(ctx, documents_bucket="slh-rpa-intg")
    assert config.uploaded_keys() == [_key(11, "Scan_TESTPATIENT.pdf"), PART] and prod.uploaded_keys() == []


def test_an_unknown_bucket_is_refused_before_any_patient_data_is_read(tmp_path):
    ctx, pm, config, prod = _setup(tmp_path)
    result = _run(ctx, documents_bucket="someone-elses-bucket")
    assert (result.status, result.error_code) == ("failed", "BUCKET_NOT_ALLOWED")
    assert pm.calls == [] and config.uploaded_keys() == [] and prod.uploaded_keys() == []


def test_a_named_bucket_without_an_uploader_factory_is_refused(tmp_path):
    ctx, pm, _config, _prod = _setup(tmp_path)
    ctx.uploader_for = None
    result = _run(ctx, documents_bucket="slh-rpa")
    assert (result.status, result.error_code) == ("failed", "BUCKET_NOT_ALLOWED") and pm.calls == []


def test_only_the_two_oregon_buckets_are_allowed():
    assert h.DOCUMENT_BUCKETS == ("slh-rpa-intg", "slh-rpa")


def test_a_command_that_moves_no_documents_refuses_the_option(tmp_path):
    from oregon_sync.common.protocol import Command
    ctx, *_ = _setup(tmp_path)
    result = h.REGISTRY["ping"](Command("c1", RUN, "ping", {"documents_bucket": "slh-rpa"}, "2026-12-02T00:00:00Z"), ctx)
    assert (result.status, result.error_code) == ("failed", "BAD_PARAMS")


def test_every_document_command_takes_the_option():
    assert h.DOCUMENT_KINDS == {"extract_documents", "extract_pm_files", "extract_ehr_images", "extract_note_text"}
