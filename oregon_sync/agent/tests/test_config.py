"""Unit tests for oregon_sync/agent/config.py: the JSON agent config and the .env.config secrets file. Synthetic values only.
   py -m pytest oregon_sync/agent/tests/test_config.py -q"""
from __future__ import annotations

import json
import logging
from datetime import time
from pathlib import Path

import pytest

from oregon_sync.agent import config as cfg
from oregon_sync.agent.config import ConfigError

BASE = {
    "client": "acme", "region": "us-east-1", "bucket": "acme-sync", "command_queue_url": "https://sqs/1/cmd",
    "result_queue_url": "https://sqs/1/res", "pm_server": "pmhost", "pm_database": "PM", "pm_user": "reader",
    "ehr_tns_alias": "cpoemr.world", "pm_allow_unencrypted": True,
}
SECRET_VALUES = {"AWS_ACCESS_KEY_ID": "AKIATESTPATIENT0001", "AWS_SECRET_ACCESS_KEY": "s3cr3t-TESTPATIENT/value",
                 "PM_PASSWORD": "pm-pw-TESTPATIENT", "EHR_PASSWORD": "ehr-pw-TESTPATIENT"}


def _config(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "agent_config.json"
    data = {**BASE, **overrides}
    path.write_text(json.dumps({k: v for k, v in data.items() if v is not None}), encoding="utf-8")
    return path


def _secrets(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".env.config"
    path.write_text(text, encoding="utf-8")
    return path


def _secrets_text(**overrides) -> str:
    return "\n".join(f"{k}={v}" for k, v in {**SECRET_VALUES, **overrides}.items()) + "\n"


# ---------- config ----------

def test_config_loads_with_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    config = cfg.load_config(_config(tmp_path))
    assert config.client == "acme" and config.pm_port == 1433 and config.pm_cafile is None
    assert config.window == (time(19, 0), time(6, 0))
    assert config.state_dir == tmp_path / "local" / "oregon_sync"
    assert config.work_dir == tmp_path / "local" / "oregon_sync" / "work"
    assert config.attachments_root is None and config.manifest_file is None


def test_config_optional_values_are_typed(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    config = cfg.load_config(_config(
        tmp_path, pm_port=14330, window="22:30-23:45", attachments_root=str(tmp_path / "drop"),
        manifest_file=str(tmp_path / "drop" / "metadata.csv"), work_dir=str(tmp_path / "w"),
        pm_cafile=str(tmp_path / "ca.pem"), pm_allow_unencrypted=None))
    assert config.pm_port == 14330 and config.window == (time(22, 30), time(23, 45))
    assert config.attachments_root == tmp_path / "drop" and config.manifest_file == tmp_path / "drop" / "metadata.csv"
    assert config.work_dir == tmp_path / "w" and config.state_dir == tmp_path / "local" / "oregon_sync"
    assert config.pm_cafile == tmp_path / "ca.pem" and config.pm_allow_unencrypted is False


@pytest.mark.parametrize("key", ["aws_secret_access_key", "PM_PASSWORD", "aws_access_key_id", "EhrPassword", "my_Secret"])
def test_config_rejects_secret_keys(tmp_path, key):
    with pytest.raises(ConfigError) as err:
        cfg.load_config(_config(tmp_path, **{key: "TESTPATIENT-value"}))
    assert err.value.code == "CONFIG_SECRET_KEY" and err.value.key == key
    assert "TESTPATIENT" not in str(err.value)


def test_config_rejects_unknown_and_missing_keys(tmp_path):
    with pytest.raises(ConfigError) as err:
        cfg.load_config(_config(tmp_path, colour="blue"))
    assert (err.value.code, err.value.key) == ("CONFIG_UNKNOWN_KEY", "colour")
    with pytest.raises(ConfigError) as err:
        cfg.load_config(_config(tmp_path, bucket=None))
    assert (err.value.code, err.value.key) == ("CONFIG_MISSING_KEY", "bucket")


@pytest.mark.parametrize("key, value", [
    ("client", "acme/../x"), ("client", ""), ("pm_port", "1433"), ("pm_port", True), ("pm_allow_unencrypted", "yes"),
    ("window", "7pm-6am"), ("window", "19:00-19:00"), ("window", "25:00-06:00"), ("bucket", 5), ("work_dir", ""),
])
def test_config_rejects_bad_values(tmp_path, key, value):
    with pytest.raises(ConfigError) as err:
        cfg.load_config(_config(tmp_path, **{key: value}))
    assert (err.value.code, err.value.key) == ("CONFIG_BAD_VALUE", key)


def test_config_file_missing_or_not_json(tmp_path):
    with pytest.raises(ConfigError) as err:
        cfg.load_config(tmp_path / "nope.json")
    assert err.value.code == "CONFIG_MISSING"
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError) as err:
        cfg.load_config(bad)
    assert err.value.code == "CONFIG_INVALID_JSON"


def test_pm_encryption_policy(tmp_path):
    with pytest.raises(ConfigError) as err:
        cfg.load_config(_config(tmp_path, pm_allow_unencrypted=None))
    assert err.value.code == "PM_ENCRYPTION_NOT_CONFIGURED"
    assert cfg.pm_tls(cfg.load_config(_config(tmp_path)), openssl_available=False) is False
    with_ca = cfg.load_config(_config(tmp_path, pm_cafile="ca.pem"))
    assert cfg.pm_tls(with_ca, openssl_available=True) is True
    with pytest.raises(ConfigError) as err:
        cfg.pm_tls(with_ca, openssl_available=False)
    assert err.value.code == "PM_TLS_UNAVAILABLE"


@pytest.mark.parametrize("text, expected", [
    ("19:00-06:00", (time(19), time(6))), ("00:00-23:59", (time(0), time(23, 59))), ("07:05-07:06", (time(7, 5), time(7, 6))),
])
def test_parse_window(text, expected):
    assert cfg.parse_window(text) == expected


# ---------- secrets ----------

def test_secrets_file_loaded_values_never_printed(tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    path = _secrets(tmp_path, "# Oregon sync agent secrets\n\n" + _secrets_text(PM_PASSWORD='"pm-pw-TESTPATIENT"'))
    secrets = cfg.load_secrets(path)
    assert secrets.aws_access_key_id == SECRET_VALUES["AWS_ACCESS_KEY_ID"]
    assert secrets.aws_secret_access_key == SECRET_VALUES["AWS_SECRET_ACCESS_KEY"]
    assert secrets.pm_password == "pm-pw-TESTPATIENT" and secrets.ehr_password == SECRET_VALUES["EHR_PASSWORD"]
    shown = repr(secrets) + str(secrets) + caplog.text + "".join(capsys.readouterr())
    assert not [v for v in SECRET_VALUES.values() if v in shown]


@pytest.mark.parametrize("text, code, key", [
    (_secrets_text(EHR_PASSWORD=""), "SECRETS_EMPTY_VALUE", "EHR_PASSWORD"),
    (_secrets_text(EHR_PASSWORD='""'), "SECRETS_EMPTY_VALUE", "EHR_PASSWORD"),
    ("\n".join(f"{k}={v}" for k, v in SECRET_VALUES.items() if k != "PM_PASSWORD"), "SECRETS_MISSING_KEY", "PM_PASSWORD"),
    (_secrets_text() + "TESTPATIENT_pw=x\n", "SECRETS_UNKNOWN_KEY", "line 5"),
    (_secrets_text() + "PM_PASSWORD=TESTPATIENT2\n", "SECRETS_DUPLICATE_KEY", "PM_PASSWORD"),
    (_secrets_text() + "TESTPATIENT-no-equals\n", "SECRETS_BAD_LINE", "line 5"),
])
def test_secrets_file_errors_name_the_key_only(tmp_path, text, code, key):
    with pytest.raises(ConfigError) as err:
        cfg.load_secrets(_secrets(tmp_path, text))
    assert (err.value.code, err.value.key) == (code, key)
    assert not [v for v in [*SECRET_VALUES.values(), "TESTPATIENT"] if v in str(err.value) + err.value.key]


def test_secrets_file_missing(tmp_path):
    with pytest.raises(ConfigError) as err:
        cfg.load_secrets(tmp_path / ".env.config")
    assert err.value.code == "SECRETS_FILE_MISSING"


def test_example_files_are_valid_and_hold_no_values():
    agent = Path(cfg.__file__).resolve().parent
    config = cfg.load_config(agent / "agent_config.example.json")
    assert config.pm_allow_unencrypted is True and config.window == (time(19), time(6))
    with pytest.raises(ConfigError) as err:  # every key present, every value empty
        cfg.load_secrets(agent / "env.config.example")
    assert (err.value.code, err.value.key) == ("SECRETS_EMPTY_VALUE", "AWS_ACCESS_KEY_ID")


def test_default_secrets_path_is_in_local_appdata(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert cfg.default_secrets_path() == tmp_path / "oregon_sync" / ".env.config"


def test_state_dir_is_not_configurable(tmp_path):
    with pytest.raises(ConfigError) as err:
        cfg.load_config(_config(tmp_path, state_dir=str(tmp_path / "s")))
    assert (err.value.code, err.value.key) == ("CONFIG_UNKNOWN_KEY", "state_dir")


def test_unreadable_config_and_secrets_are_typed(tmp_path):
    (tmp_path / "dir.json").mkdir()
    (tmp_path / "latin1.json").write_bytes(b'{"client": "caf\xe9"}')
    for path in (tmp_path / "dir.json", tmp_path / "latin1.json"):
        with pytest.raises(ConfigError) as err:
            cfg.load_config(path)
        assert err.value.code == "CONFIG_UNREADABLE"
    (tmp_path / "secrets_dir").mkdir()
    (tmp_path / "latin1.env").write_bytes(b"PM_PASSWORD=caf\xe9\n")
    for path in (tmp_path / "secrets_dir", tmp_path / "latin1.env"):
        with pytest.raises(ConfigError) as err:
            cfg.load_secrets(path)
        assert err.value.code == "SECRETS_UNREADABLE" and "caf" not in str(err.value)


# ---------- PM Windows login (pm_windows_auth): no SQL login name, no PM password ----------

def test_windows_auth_needs_no_pm_user(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    config = cfg.load_config(_config(tmp_path, pm_user=None, pm_windows_auth=True))
    assert config.pm_windows_auth is True and config.pm_user == ""
    assert cfg.load_config(_config(tmp_path)).pm_windows_auth is False


@pytest.mark.parametrize("overrides, code, key", [
    ({"pm_windows_auth": True}, "CONFIG_BAD_VALUE", "pm_user"),              # a SQL login name AND Windows login: ambiguous
    ({"pm_user": None}, "CONFIG_MISSING_KEY", "pm_user"),                    # neither
    ({"pm_user": None, "pm_windows_auth": False}, "CONFIG_MISSING_KEY", "pm_user"),
    ({"pm_user": None, "pm_windows_auth": "yes"}, "CONFIG_BAD_VALUE", "pm_windows_auth"),
])
def test_windows_auth_config_errors(tmp_path, monkeypatch, overrides, code, key):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    with pytest.raises(ConfigError) as err:
        cfg.load_config(_config(tmp_path, **overrides))
    assert (err.value.code, err.value.key) == (code, key)


def test_secrets_without_pm_password_only_when_windows_auth(tmp_path):
    text = "".join(f"{k}={v}\n" for k, v in SECRET_VALUES.items() if k != "PM_PASSWORD")
    secrets = cfg.load_secrets(_secrets(tmp_path, text), pm_password_required=False)
    assert secrets.pm_password == "" and secrets.ehr_password == SECRET_VALUES["EHR_PASSWORD"]
    assert cfg.load_secrets(_secrets(tmp_path, text + "PM_PASSWORD=\n"), pm_password_required=False).pm_password == ""
    for required_text, code in ((text, "SECRETS_MISSING_KEY"), (text + "PM_PASSWORD=\n", "SECRETS_EMPTY_VALUE")):
        with pytest.raises(ConfigError) as err:
            cfg.load_secrets(_secrets(tmp_path, required_text))
        assert (err.value.code, err.value.key) == (code, "PM_PASSWORD")


# ---------- optional QUERY_PACK_KEY (run_report)
PACK_KEY = "ab" * 32


def test_query_pack_key_is_optional(tmp_path):
    assert cfg.load_secrets(_secrets(tmp_path, _secrets_text())).query_pack_key == ""
    assert cfg.load_secrets(_secrets(tmp_path, _secrets_text(QUERY_PACK_KEY=""))).query_pack_key == ""   # empty = not set


def test_query_pack_key_loaded_and_never_shown(tmp_path):
    secrets = cfg.load_secrets(_secrets(tmp_path, _secrets_text(QUERY_PACK_KEY=PACK_KEY)))
    assert secrets.query_pack_key == PACK_KEY and PACK_KEY not in repr(secrets)


@pytest.mark.parametrize("value", ["zz" * 32, "ab" * 31, "ab" * 33])
def test_query_pack_key_must_be_64_hex_characters(tmp_path, value):
    with pytest.raises(cfg.ConfigError) as err:
        cfg.load_secrets(_secrets(tmp_path, _secrets_text(QUERY_PACK_KEY=value)))
    assert (err.value.code, err.value.key) == ("SECRETS_BAD_VALUE", "QUERY_PACK_KEY")
    assert value[:8] not in str(err.value)


def test_document_roots_default_empty_and_typed(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert cfg.load_config(_config(tmp_path)).document_roots == ()
    roots = [r"\\FILESERVER.TEST.LOCAL\SCANS$", "//fileserver2/docs/", str(tmp_path / "share")]
    config = cfg.load_config(_config(tmp_path, document_roots=roots))
    assert config.document_roots == (r"\\FILESERVER.TEST.LOCAL\SCANS$", r"\\fileserver2\docs", str(tmp_path / "share"))


@pytest.mark.parametrize("value", [r"\\server\share", [], [""], [3], [r"relative\folder"], [r"\\server"], ["http://x/y"]])
def test_document_roots_bad_values(tmp_path, value):
    with pytest.raises(ConfigError) as err:
        cfg.load_config(_config(tmp_path, document_roots=value))
    assert (err.value.code, err.value.key) == ("CONFIG_BAD_VALUE", "document_roots")



def test_bundled_document_roots_are_read_skipping_comments_and_blanks(tmp_path):
    f = tmp_path / "document_roots.txt"
    f.write_text("# shares the EHR references\n\\\\SRV.EXAMPLE\\DOCS$\n\n\\\\SRV\\SCANS\\\n", encoding="utf-8")
    assert cfg.load_document_roots([tmp_path / "missing.txt", f]) == ("\\\\SRV.EXAMPLE\\DOCS$", "\\\\SRV\\SCANS")


def test_a_bad_bundled_root_is_a_config_error(tmp_path):
    f = tmp_path / "document_roots.txt"
    f.write_text("relative\\folder\n", encoding="utf-8")
    with pytest.raises(cfg.ConfigError):
        cfg.load_document_roots([f])


def test_no_bundled_roots_file_means_no_roots(tmp_path):
    assert cfg.load_document_roots([tmp_path / "missing.txt"]) == ()


def test_the_repo_roots_file_lists_both_server_names():
    roots = cfg.load_document_roots([cfg.DOCUMENT_ROOT_FILES[-1]])
    assert "\\\\NSCIMS01.NSC.LOCAL\\READDOCS1$" in roots and "\\\\NSCIMS01\\NSCPHREESIA" in roots
    assert len(roots) == len(set(r.casefold() for r in roots))
