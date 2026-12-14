"""Agent settings: a JSON config file (no secrets allowed in it) and a KEY=VALUE secrets file kept in the user's profile.

    config = load_config(Path("agent_config.json"))          # AgentConfig; ConfigError(code, key) if unusable
    secrets = load_secrets(default_secrets_path())           # %LOCALAPPDATA%\\oregon_sync\\.env.config -> Secrets
    tls = pm_tls(config, openssl_available=True)             # True: connect to PM with TLS (pm_cafile); False: plain

The config rejects any key that looks like a secret (secret | password | key_id) and any unknown key. The secrets file holds
exactly AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, PM_PASSWORD and EHR_PASSWORD, plus the optional QUERY_PACK_KEY ('#'
comments and blank lines allowed, one pair of surrounding quotes stripped). ConfigError carries a code and a key NAME (or
line number) only - never a value - and Secrets never shows its values in repr/str."""
from __future__ import annotations

import json
import ntpath
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Any

from oregon_sync.common import keys

SECRET_KEY = re.compile(r"secret|password|key_id", re.IGNORECASE)
SECRET_NAMES = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "PM_PASSWORD", "EHR_PASSWORD")
OPTIONAL_SECRET_NAMES = ("QUERY_PACK_KEY",)   # run_report only: 64 hex characters; missing or empty = run_report refused
REQUIRED = ("client", "region", "bucket", "command_queue_url", "result_queue_url", "pm_server", "pm_database",
            "ehr_tns_alias")
# pm_user (SQL Server login) or pm_windows_auth true (log in as the Windows account that runs the agent): exactly one
OPTIONAL = ("attachments_root", "manifest_file", "window", "pm_port", "pm_allow_unencrypted", "pm_cafile", "work_dir",
            "pm_user", "pm_windows_auth", "document_roots")
STATE_DIR_NAME = "oregon_sync"  # always %LOCALAPPDATA%\oregon_sync: 4_stop.cmd and the bundle scripts use it too
DEFAULT_WINDOW = "19:00-06:00"
DEFAULT_PM_PORT = 1433
WINDOW = re.compile(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})")


class ConfigError(ValueError):
    def __init__(self, code: str, key: str = ""):
        super().__init__(f"{code}: {key}" if key else code)
        self.code = code
        self.key = key


@dataclass(frozen=True)
class AgentConfig:
    client: str
    region: str
    bucket: str
    command_queue_url: str
    result_queue_url: str
    pm_server: str
    pm_database: str
    pm_user: str
    ehr_tns_alias: str
    attachments_root: Path | None
    manifest_file: Path | None
    window: tuple[time, time]
    pm_port: int
    pm_allow_unencrypted: bool
    pm_cafile: Path | None
    work_dir: Path
    state_dir: Path
    pm_windows_auth: bool = False
    document_roots: tuple[str, ...] = ()   # file share roots extract_documents may read; empty = documents not enabled


@dataclass(frozen=True)
class Secrets:
    aws_access_key_id: str = field(repr=False)
    aws_secret_access_key: str = field(repr=False)
    pm_password: str = field(repr=False)
    ehr_password: str = field(repr=False)
    query_pack_key: str = field(default="", repr=False)


def local_app_dir() -> Path:
    """%LOCALAPPDATA%\\oregon_sync - the agent's state folder (journal, log, lock, STOP file, secrets); not configurable."""
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / STATE_DIR_NAME


def default_secrets_path() -> Path:
    return local_app_dir() / ".env.config"


def parse_window(text: str) -> tuple[time, time]:
    """'HH:MM-HH:MM' -> (start, end); the window may span midnight; start == end is refused (ambiguous)."""
    match = WINDOW.fullmatch(text) if isinstance(text, str) else None
    if not match:
        raise ValueError("window")
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    start, end = time(h1, m1), time(h2, m2)  # ValueError for 25:00 etc.
    if start == end:
        raise ValueError("window")
    return start, end


def _text(raw: dict[str, Any], key: str) -> str:
    value = raw[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("CONFIG_BAD_VALUE", key)
    return value.strip()


def _path(raw: dict[str, Any], key: str) -> Path | None:
    return Path(_text(raw, key)) if key in raw else None


def _flag(raw: dict[str, Any], key: str) -> bool:
    value = raw.get(key, False)
    if not isinstance(value, bool):
        raise ConfigError("CONFIG_BAD_VALUE", key)
    return value


def _port(raw: dict[str, Any]) -> int:
    value = raw.get("pm_port", DEFAULT_PM_PORT)
    if type(value) is not int or not 0 < value < 65536:
        raise ConfigError("CONFIG_BAD_VALUE", "pm_port")
    return value


def _client(raw: dict[str, Any]) -> str:
    client = _text(raw, "client")
    try:
        keys.batch_prefix(client, "run", "batch")  # the client name is the first component of every S3 key
    except ValueError:
        raise ConfigError("CONFIG_BAD_VALUE", "client") from None
    return client


UNC_ROOT = re.compile(r"\\\\[^\\/:*?\"<>|]+\\[^\\/:*?\"<>|]+(\\.*)?")    # \\server\share[\folder]
DRIVE_ROOT = re.compile(r"[A-Za-z]:\\.*")                                  # X:\folder


_BUNDLE = Path(__file__).resolve().parents[2]       # the bundle folder (or the repo root)
DOCUMENT_ROOT_FILES = (_BUNDLE / "ref" / "document_roots.txt",                        # in the agent bundle
                       _BUNDLE / "etl" / "ref" / "oregano" / "document_roots.txt")    # in the repo


def _parse_roots(value: list[str]) -> tuple[str, ...]:
    """Absolute folders - a UNC share root (UNC_ROOT) or a local drive folder (DRIVE_ROOT); '/' is read as a backslash, a
    trailing separator is dropped, a repeat (any case) is dropped."""
    roots: dict[str, str] = {}
    for v in value:
        root = v.strip().replace("/", "\\")
        root = ntpath.normpath(root).rstrip("\\") if root else ""
        if not (UNC_ROOT.fullmatch(root) or DRIVE_ROOT.fullmatch(root + "\\")):
            raise ConfigError("CONFIG_BAD_VALUE", "document_roots")
        roots.setdefault(root.casefold(), root)
    return tuple(roots.values())


def _document_roots(raw: dict[str, Any]) -> tuple[str, ...]:
    """agent_config.json document_roots: optional; when set (a non-empty list) it replaces the bundled list."""
    if "document_roots" not in raw:
        return ()
    value = raw["document_roots"]
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise ConfigError("CONFIG_BAD_VALUE", "document_roots")
    return _parse_roots(value)


def load_document_roots(candidates: Sequence[Path] = DOCUMENT_ROOT_FILES) -> tuple[str, ...]:
    """The share roots shipped with the bundle (first file found; '#' comments and blank lines skipped); () if none."""
    for path in candidates:
        if path.is_file():
            lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]
            return _parse_roots([ln for ln in lines if ln and not ln.startswith("#")])
    return ()


def _window(raw: dict[str, Any]) -> tuple[time, time]:
    try:
        return parse_window(raw.get("window", DEFAULT_WINDOW))
    except ValueError:
        raise ConfigError("CONFIG_BAD_VALUE", "window") from None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError("CONFIG_MISSING") from None
    except (OSError, UnicodeDecodeError):  # a folder, no access, not UTF-8 (the decode error text quotes bytes)
        raise ConfigError("CONFIG_UNREADABLE") from None
    try:
        raw = json.loads(text)
    except ValueError:
        raise ConfigError("CONFIG_INVALID_JSON") from None
    if not isinstance(raw, dict):
        raise ConfigError("CONFIG_INVALID_JSON")
    return raw


def load_config(path: Path) -> AgentConfig:
    raw = _read_json(path)
    for key in raw:
        if SECRET_KEY.search(key):
            raise ConfigError("CONFIG_SECRET_KEY", key)
        if key not in REQUIRED + OPTIONAL:
            raise ConfigError("CONFIG_UNKNOWN_KEY", key)
    for key in REQUIRED:
        if key not in raw:
            raise ConfigError("CONFIG_MISSING_KEY", key)
    windows_auth = _flag(raw, "pm_windows_auth")
    if windows_auth and "pm_user" in raw:
        raise ConfigError("CONFIG_BAD_VALUE", "pm_user")      # a SQL login name and Windows login together: ambiguous
    if not windows_auth and "pm_user" not in raw:
        raise ConfigError("CONFIG_MISSING_KEY", "pm_user")
    state_dir = local_app_dir()
    config = AgentConfig(
        client=_client(raw), region=_text(raw, "region"), bucket=_text(raw, "bucket"),
        command_queue_url=_text(raw, "command_queue_url"), result_queue_url=_text(raw, "result_queue_url"),
        pm_server=_text(raw, "pm_server"), pm_database=_text(raw, "pm_database"),
        pm_user="" if windows_auth else _text(raw, "pm_user"), pm_windows_auth=windows_auth,
        ehr_tns_alias=_text(raw, "ehr_tns_alias"), attachments_root=_path(raw, "attachments_root"),
        manifest_file=_path(raw, "manifest_file"), window=_window(raw), pm_port=_port(raw),
        pm_allow_unencrypted=_flag(raw, "pm_allow_unencrypted"), pm_cafile=_path(raw, "pm_cafile"),
        work_dir=_path(raw, "work_dir") or state_dir / "work", state_dir=state_dir,
        document_roots=_document_roots(raw),
    )
    if config.pm_cafile is None and not config.pm_allow_unencrypted:
        raise ConfigError("PM_ENCRYPTION_NOT_CONFIGURED")
    return config


def pm_tls(config: AgentConfig, openssl_available: bool) -> bool:
    """TLS when a CA file is configured (python-tds encrypts only with pyOpenSSL importable - otherwise it would silently
    send the login in clear, so that is refused); plain only when explicitly allowed (load_config enforces one of the two)."""
    if config.pm_cafile is None:
        return False
    if not openssl_available:
        raise ConfigError("PM_TLS_UNAVAILABLE")
    return True


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def load_secrets(path: Path, pm_password_required: bool = True) -> Secrets:
    """pm_password_required False (PM Windows login): PM_PASSWORD may be missing or empty."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError("SECRETS_FILE_MISSING") from None
    except (OSError, UnicodeDecodeError):
        raise ConfigError("SECRETS_UNREADABLE") from None
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not name:
            raise ConfigError("SECRETS_BAD_LINE", f"line {number}")
        if name not in SECRET_NAMES + OPTIONAL_SECRET_NAMES:
            raise ConfigError("SECRETS_UNKNOWN_KEY", f"line {number}")  # the name could be a pasted secret fragment
        if name in values:
            raise ConfigError("SECRETS_DUPLICATE_KEY", name)
        values[name] = _unquote(value.strip())
    for name in SECRET_NAMES:
        if name == "PM_PASSWORD" and not pm_password_required:
            values.setdefault(name, "")
            continue
        if name not in values:
            raise ConfigError("SECRETS_MISSING_KEY", name)
        if not values[name]:
            raise ConfigError("SECRETS_EMPTY_VALUE", name)
    pack_key = values.get("QUERY_PACK_KEY", "")
    if pack_key and not re.fullmatch(r"[0-9a-fA-F]{64}", pack_key):
        raise ConfigError("SECRETS_BAD_VALUE", "QUERY_PACK_KEY")
    return Secrets(*(values[name] for name in SECRET_NAMES), query_pack_key=pack_key)
