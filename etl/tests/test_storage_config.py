"""Where the migration files live in S3: one bucket setting (slh-rpa-intg for testing, slh-rpa for production) and the
client's folder inside it (aws/monitor/storage.json). No AWS.   python -m pytest etl/tests/test_storage_config.py -q"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ETL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ETL.parent / "aws" / "monitor"))
sys.path.insert(0, str(ETL))
import client_box  # noqa: E402


def write(tmp_path, **doc) -> Path:
    p = tmp_path / "storage.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def test_shipped_setting_is_the_testing_bucket_and_the_oregano_folder():
    bucket, folders = client_box.load_storage()
    assert bucket == "slh-rpa-intg" and folders == {"oregano": "migration/Oregano"}
    assert client_box.data_root("oregano") == "s3://slh-rpa-intg/migration/Oregano/"


def test_production_is_one_value_change(tmp_path):
    bucket, folders = client_box.load_storage(write(tmp_path, bucket="slh-rpa", folders={"oregano": "migration/Oregano"}))
    assert (bucket, folders["oregano"]) == ("slh-rpa", "migration/Oregano")


@pytest.mark.parametrize("doc", [
    {"bucket": "some-other-bucket", "folders": {"oregano": "migration/Oregano"}},     # only the two known buckets
    {"bucket": "slh-rpa", "folders": {"oregano": "/migration/Oregano"}},
    {"bucket": "slh-rpa", "folders": {"oregano": "migration/Oregano/"}},
    {"bucket": "slh-rpa", "folders": {"oregano": "migration/../x"}},
    {"bucket": "slh-rpa", "folders": {"oregano": ""}},
    {"bucket": "slh-rpa"},
])
def test_bad_settings_are_refused(tmp_path, doc):
    with pytest.raises(ValueError):
        client_box.load_storage(write(tmp_path, **doc))


def test_a_client_without_a_folder_setting_is_refused():
    with pytest.raises(ValueError):
        client_box.data_root("unknownclient")


def test_etl_exports_and_crosswalk_use_the_configured_location():
    import run_etl
    cfg = run_etl.CLIENTS["oregano"]
    assert cfg["s3"] == "s3://slh-rpa-intg/migration/Oregano/extracts/"
    assert cfg["ehr_mrn_file"] == "s3://slh-rpa-intg/migration/Oregano/inbound/ehr_mrn_crosswalk.csv"
