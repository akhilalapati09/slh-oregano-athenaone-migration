"""Installs a signed agent release side by side for the update_agent handler; the launcher (oregon_sync/agent/launcher.py)
starts it after the running agent exits.

    updater = Updater(s3, bucket, "migration/Oregon", key, BUNDLE_DIR, Path("agent_config.json"))   # key = QUERY_PACK_KEY
    installed = updater.install("2.0.1")           # Installed(old="2.0.0", new="2.0.1", pip=False)

Order (nothing is switched until every step passed; any failure leaves the running version in charge):
 1. the version must be a semantic version (BAD_PARAMS) and numerically newer than the running agent's version
    (launcher.version_of: the release folder's name, or the root bundle's own AGENT_VERSION; VERSION_NOT_NEWER) -
    nothing fetched yet;
 2. release.json + release.sig are downloaded and the domain-separated HMAC verified BEFORE the zip is fetched;
 3. agent.zip is streamed to versions/<v>.zip.part (at most the announced size, DOWNLOAD_S in all), its SHA-256 checked;
 4. every member is extracted into versions/<v>.part only under its bundle-relative path (zip-slip safe) and must match
    the manifest's SHA-256; the member set must equal the manifest's file set;
 5. agent_config.json is copied from the running version;
 6. pip install --user -r requirements.txt runs only when requirements.txt differs from the running version's (PIP_S);
 7. a self-check of the new version in a subprocess (`main selfcheck`: imports + config + secrets + runtime wiring,
    SELFCHECK_S) must report SELFCHECK_OK from the new folder;
 8. versions/<v>.part is renamed to versions/<v> and current.json is switched atomically (previous = the running version).
Errors: agent_release.ReleaseError(code) for permanent faults; ReleaseUnavailable for transient S3 / network faults and a
download over its time limit (the command is retried later). Re-running after a crash is safe: every step starts clean.
Note: pip installs into the user's site-packages, shared by all versions - a rollback does not undo it."""
from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from botocore import exceptions as bexc

from oregon_sync.agent import launcher
from oregon_sync.agent.uploader import is_transient
from oregon_sync.common import agent_release as ar
from oregon_sync.common import keys

BUNDLE_DIR = Path(__file__).resolve().parents[2]      # the folder the running agent was started from
DOWNLOAD_S = 600
PIP_S = 900
SELFCHECK_S = 180
MAX_SMALL_BYTES = 1 << 20                             # release.json / release.sig
CHUNK = 1 << 20
SELFCHECK_OK = "SELFCHECK_OK"
CONFIG_NAME = "agent_config.json"

log = logging.getLogger(__name__)

Runner = Callable[[list[str], Path, int], tuple[int, str]]   # (args, cwd, timeout_s) -> (exit code, stdout); TimeoutError


class ReleaseUnavailable(RuntimeError):
    """A transient S3 / network fault (or a download over its time limit); the message is the cause's class name."""


@dataclass(frozen=True)
class Installed:
    old: str                   # the version that ran before (root bundle: its AGENT_VERSION)
    new: str
    pip: bool


def console_python(executable: str) -> str:
    """python.exe next to pythonw.exe when there is one (child output is read through pipes), else the given interpreter."""
    path = Path(executable)
    console = path.with_name("python.exe")
    return str(console) if path.name.lower() == "pythonw.exe" and console.is_file() else executable


def run_process(args: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    """subprocess.run with a hard timeout (TimeoutError), no window, stdout captured (stderr dropped: it may quote paths)."""
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    try:
        done = subprocess.run(args, cwd=cwd, timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, text=True, errors="replace", check=False, **flags)
    except subprocess.TimeoutExpired:
        raise TimeoutError(args[1:3]) from None
    return done.returncode, done.stdout or ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


RENAME_TRIES, RENAME_WAIT_S = 5, 2.0       # a new folder briefly held by antivirus / the search indexer (2.2.0 install)


class Updater:
    def __init__(self, s3: Any, bucket: str, client: str, key: bytes, bundle_dir: Path, config_path: Path,
                 run: Runner = run_process, python: str | None = None, clock: Callable[[], float] = time.monotonic,
                 chunk: int = CHUNK, running_version: str | None = None, sleep: Callable[[float], None] = time.sleep):
        self._sleep = sleep
        ar.sign(key, b"")                        # PackError(PACK_KEY_INVALID) for a wrong-sized key
        if not keys.is_folder(client):
            raise ValueError("invalid client")
        self._s3, self._bucket, self._client, self._key = s3, bucket, client, key
        self._bundle, self._config, self._run, self._clock, self._chunk = bundle_dir, config_path, run, clock, chunk
        self._python = python or console_python(sys.executable)
        self.root = launcher.install_root(bundle_dir)
        self.release = launcher.release_of(bundle_dir)                       # pointer value: None = the root bundle
        self.running = running_version or launcher.version_of(bundle_dir)     # compared with the requested version

    def install(self, version: str) -> Installed:
        if not ar.is_release_version(version):
            raise ar.ReleaseError("BAD_PARAMS")
        if not ar.is_newer(version, self.running):
            raise ar.ReleaseError("VERSION_NOT_NEWER")
        versions = self.root / launcher.VERSIONS
        part, zip_part, final = versions / f"{version}.part", versions / f"{version}.zip.part", versions / version
        shutil.rmtree(part, ignore_errors=True)
        try:
            release = self._release(version)
            part.mkdir(parents=True)
            self._download_zip(version, release, zip_part)
            self._extract(zip_part, release, part)
            self._copy_config(part)
            pip = self._pip_if_needed(release, part)
            self._selfcheck(part)
            shutil.rmtree(final, ignore_errors=True)
            self._rename(part, final)
            launcher.write_pointer(self.root, launcher.Pointer(version, self.release))
        except (ConnectionError, TimeoutError):
            raise                                                # network faults keep their own handling
        except OSError as exc:                                   # a local file error: typed code, nothing switched
            log.warning("agent_update_io_error code=%s", type(exc).__name__)
            raise ar.ReleaseError("UPDATE_IO_ERROR") from None
        finally:
            shutil.rmtree(part, ignore_errors=True)
            zip_part.unlink(missing_ok=True)
        log.info("agent_update_installed from=%s folder=%s to=%s pip=%d", self.running, self.release or "root", version, pip)
        return Installed(self.running, version, pip)

    # ---------- steps

    def _rename(self, part: Path, final: Path) -> None:
        """versions/<v>.part -> versions/<v>, retried while Windows reports the folder in use; UPDATE_FOLDER_LOCKED after
        RENAME_TRIES."""
        for attempt in range(1, RENAME_TRIES + 1):
            try:
                part.rename(final)
                return
            except PermissionError:
                if attempt == RENAME_TRIES:
                    log.warning("agent_update_folder_locked attempts=%d", attempt)
                    raise ar.ReleaseError("UPDATE_FOLDER_LOCKED") from None
                self._sleep(RENAME_WAIT_S)

    def _release(self, version: str) -> ar.Release:
        prefix = ar.release_prefix(self._client, version)
        data = self._get_small(prefix + ar.RELEASE)
        signature = self._get_small(prefix + ar.SIGNATURE).decode("ascii", errors="replace").strip()
        if not ar.verify(self._key, data, signature):
            raise ar.ReleaseError("RELEASE_SIGNATURE_INVALID")
        release = ar.parse_release(data)
        if release.version != version:
            raise ar.ReleaseError("RELEASE_INVALID")
        return release

    def _body(self, key: str) -> Any:
        try:
            return self._s3.get_object(Bucket=self._bucket, Key=key)["Body"]
        except bexc.ClientError as exc:
            if is_transient(exc):
                raise ReleaseUnavailable(type(exc).__name__) from exc
            code = str(exc.response.get("Error", {}).get("Code") or "ClientError")
            log.warning("agent_release_get_refused key=%s code=%s", key, code)    # key built from ids only
            raise ar.ReleaseError("RELEASE_NOT_FOUND") from None
        except Exception as exc:  # connection faults are transient, anything else propagates
            if is_transient(exc):
                raise ReleaseUnavailable(type(exc).__name__) from exc
            raise

    def _read(self, body: Any, size: int) -> bytes:
        try:
            return body.read(size)
        except Exception as exc:  # a broken stream is transient, anything else propagates
            if is_transient(exc):
                raise ReleaseUnavailable(type(exc).__name__) from exc
            raise

    def _get_small(self, key: str) -> bytes:
        data = self._read(self._body(key), MAX_SMALL_BYTES + 1)
        if len(data) > MAX_SMALL_BYTES:
            raise ar.ReleaseError("RELEASE_INVALID")
        return data

    def _download_zip(self, version: str, release: ar.Release, target: Path) -> None:
        body = self._body(ar.release_prefix(self._client, version) + ar.ZIP)
        deadline = self._clock() + DOWNLOAD_S
        digest, size = hashlib.sha256(), 0
        with target.open("wb") as fh:
            while block := self._read(body, self._chunk):
                size += len(block)
                if size > release.zip_bytes:
                    raise ar.ReleaseError("RELEASE_ZIP_CHANGED")
                digest.update(block)
                fh.write(block)
                if self._clock() > deadline:
                    raise ReleaseUnavailable("DownloadTimeout")
        if size != release.zip_bytes or digest.hexdigest() != release.zip_sha256:
            raise ar.ReleaseError("RELEASE_ZIP_CHANGED")

    def _extract(self, zip_path: Path, release: ar.Release, part: Path) -> None:
        try:
            archive = zipfile.ZipFile(zip_path)
        except zipfile.BadZipFile:
            raise ar.ReleaseError("RELEASE_INVALID") from None
        seen: set[str] = set()
        total = 0
        base = part.resolve()
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                rel = ar.member_path(info.filename)
                target = (part / rel).resolve()
                if not target.is_relative_to(base) or rel in seen:
                    raise ar.ReleaseError("RELEASE_UNSAFE_PATH")
                if rel not in release.files or info.file_size > ar.MAX_FILE_BYTES:
                    raise ar.ReleaseError("RELEASE_FILE_CHANGED")
                total += info.file_size
                if total > ar.MAX_TOTAL_BYTES:
                    raise ar.ReleaseError("RELEASE_INVALID")
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, CHUNK)
                if _sha256(target) != release.files[rel]:
                    raise ar.ReleaseError("RELEASE_FILE_CHANGED")
                seen.add(rel)
        if seen != set(release.files):
            raise ar.ReleaseError("RELEASE_FILE_CHANGED")

    def _copy_config(self, part: Path) -> None:
        if not self._config.is_file():
            raise ar.ReleaseError("UPDATE_CONFIG_MISSING")
        shutil.copyfile(self._config, part / CONFIG_NAME)

    def _pip_if_needed(self, release: ar.Release, part: Path) -> bool:
        current = self._bundle / ar.REQUIREMENTS
        if current.is_file() and _sha256(current) == release.requirements_sha256:
            return False
        args = [self._python, "-m", "pip", "install", "--user", "--disable-pip-version-check", "--no-input",
                "-r", str(part / ar.REQUIREMENTS)]
        code = self._call(args, part, PIP_S, "UPDATE_PIP_TIMEOUT")
        if code != 0:
            log.warning("agent_update_pip_failed exit=%d", code)
            raise ar.ReleaseError("UPDATE_PIP_FAILED")
        return True

    def _selfcheck(self, part: Path) -> None:
        args = [self._python, "-m", "oregon_sync.agent.main", "selfcheck", "--config", str(part / CONFIG_NAME)]
        code, out = self._run_checked(args, part, SELFCHECK_S, "UPDATE_SELFCHECK_TIMEOUT")
        reported = [line.split(" ", 1)[1].strip() for line in out.splitlines()
                    if line.startswith(SELFCHECK_OK + " ") and len(line.split(" ", 1)) == 2]
        same = bool(reported) and Path(reported[-1]).resolve() == part.resolve()
        if code != 0 or not same:
            log.warning("agent_update_selfcheck_failed exit=%d own_folder=%d", code, int(same))
            raise ar.ReleaseError("UPDATE_SELFCHECK_FAILED")

    def _run_checked(self, args: list[str], cwd: Path, timeout: int, timeout_code: str) -> tuple[int, str]:
        try:
            return self._run(args, cwd, timeout)
        except TimeoutError:
            raise ar.ReleaseError(timeout_code) from None

    def _call(self, args: list[str], cwd: Path, timeout: int, timeout_code: str) -> int:
        return self._run_checked(args, cwd, timeout, timeout_code)[0]
