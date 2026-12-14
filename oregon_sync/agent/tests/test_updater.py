"""Unit tests for oregon_sync/agent/updater.py (download, verify, install side by side, pip only when needed, self-check, then
the pointer switch) and the update_agent handler. S3 and the subprocess runner are fakes; synthetic files only.
   py -m pytest oregon_sync/agent/tests/test_updater.py -q"""
from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import datetime, time
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from oregon_sync.agent import handlers as h
from oregon_sync.agent import launcher as la
from oregon_sync.agent import updater as up
from oregon_sync.agent.loop import TransientFailure
from oregon_sync.agent.version import AGENT_VERSION
from oregon_sync.common import agent_release as ar
from oregon_sync.common import query_pack as qp
from oregon_sync.common.protocol import Command, decode_result, encode

KEY = bytes(range(32))
CLIENT, BUCKET = "migration/Oregon", "bucket"
_MAJ, _MIN, _PAT = map(int, AGENT_VERSION.split("."))
V1, V2 = f"{_MAJ}.{_MIN}.{_PAT + 1}", f"{_MAJ}.{_MIN + 1}.0"   # both newer than the root bundle's AGENT_VERSION
REQS = b"boto3==1.36.0\n"
FILES = {"README.md": b"# agent\n", "requirements.txt": REQS, "oregon_sync/__init__.py": b"",
         "oregon_sync/agent/main.py": b"print('agent')\n"}
CONFIG = b'{"client": "migration/Oregon"}'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _zip(files: dict[str, bytes], extra: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, data in files.items():
            z.writestr(f"oregon_sync_agent/{rel}", data)
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.gets: list[str] = []
        self.fail: Exception | None = None

    def get_object(self, Bucket, Key):
        assert Bucket == BUCKET
        self.gets.append(Key.rsplit("/", 1)[-1])
        if self.fail:
            raise self.fail
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


def _publish(s3: FakeS3, version: str = V2, files: dict[str, bytes] | None = None, zip_bytes: bytes | None = None,
             manifest_files: dict[str, bytes] | None = None, sign=ar.sign, doc_version: str | None = None) -> None:
    files = dict(FILES if files is None else files)
    data = zip_bytes if zip_bytes is not None else _zip(files)
    listed = files if manifest_files is None else manifest_files
    doc = {"format": ar.FORMAT, "kind": ar.KIND, "version": doc_version or version, "agent_version": doc_version or version,
           "zip_sha256": _sha(data), "zip_bytes": len(data), "requirements_sha256": _sha(listed["requirements.txt"]),
           "files": {rel: _sha(content) for rel, content in listed.items()}, "created_at": "2026-12-02T10:00:00Z"}
    manifest = ar.manifest_bytes(doc)
    prefix = ar.release_prefix(CLIENT, version)
    s3.objects[prefix + ar.RELEASE] = manifest
    s3.objects[prefix + ar.SIGNATURE] = sign(KEY, manifest).encode("ascii")
    s3.objects[prefix + ar.ZIP] = data


class Runner:
    """Fake subprocess runner: pip and the self-check answer with the given codes; the self-check reports the folder it
    imported the agent from (its working folder unless `selfcheck_dir` says otherwise)."""

    def __init__(self, pip=0, selfcheck=0, timeout_on=None, selfcheck_dir=None):
        self.pip, self.selfcheck, self.timeout_on, self.selfcheck_dir = pip, selfcheck, timeout_on, selfcheck_dir
        self.calls: list[tuple[str, Path, int]] = []

    def __call__(self, args, cwd, timeout):
        what = "pip" if args[1:3] == ["-m", "pip"] else "selfcheck"
        self.calls.append((what, Path(cwd), timeout))
        assert (Path(cwd) / "agent_config.json").read_bytes() == CONFIG       # config is in place before anything runs
        if self.timeout_on == what:
            raise TimeoutError(what)
        if what == "pip":
            assert "--user" in args and args[-2:] == ["-r", str(Path(cwd) / "requirements.txt")]
            return self.pip, "pip output"
        return self.selfcheck, f"{up.SELFCHECK_OK} {self.selfcheck_dir or cwd}\n"

    def kinds(self):
        return [what for what, _, _ in self.calls]


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "oregon_sync_agent"
    folder.mkdir()
    (folder / "requirements.txt").write_bytes(REQS)
    (folder / "agent_config.json").write_bytes(CONFIG)
    return folder


def _updater(s3, bundle_dir: Path, runner=None, **kw):
    return up.Updater(s3, BUCKET, CLIENT, KEY, bundle_dir, bundle_dir / "agent_config.json", run=runner or Runner(),
                      python="python.exe", **kw)


def _code(exc_info) -> str:
    return exc_info.value.code


def _nothing_switched(root: Path) -> None:
    assert la.read_pointer(root) == la.Pointer()
    versions = root / la.VERSIONS
    assert not versions.exists() or list(versions.iterdir()) == []


# ---------- happy paths
def test_install_from_the_root_bundle_verifies_installs_and_switches(root):
    s3, runner = FakeS3(), Runner()
    _publish(s3)
    installed = _updater(s3, root, runner).install(V2)
    folder = root / la.VERSIONS / V2
    assert installed == up.Installed(AGENT_VERSION, V2, False)          # the root bundle runs its own AGENT_VERSION
    assert {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()} == \
        {**FILES, "agent_config.json": CONFIG}
    assert la.read_pointer(root) == la.Pointer(V2, None)
    assert runner.kinds() == ["selfcheck"]                         # requirements unchanged: no pip
    assert runner.calls[0][1].name == f"{V2}.part" and runner.calls[0][2] == up.SELFCHECK_S
    assert sorted(p.name for p in (root / la.VERSIONS).iterdir()) == [V2]      # no .part / zip left over
    assert s3.gets == [ar.RELEASE, ar.SIGNATURE, ar.ZIP]


def test_install_from_a_version_keeps_it_as_previous(root):
    s3 = FakeS3()
    _publish(s3)
    running = root / la.VERSIONS / V1
    running.mkdir(parents=True)
    (running / "requirements.txt").write_bytes(REQS)
    (running / "agent_config.json").write_bytes(CONFIG)
    la.write_pointer(root, la.Pointer(V1, None))
    assert _updater(s3, running).install(V2) == up.Installed(V1, V2, False)
    assert la.read_pointer(root) == la.Pointer(V2, V1) and (running / "agent_config.json").exists()


def test_changed_requirements_run_pip_before_the_self_check(root):
    s3, runner = FakeS3(), Runner()
    _publish(s3, files={**FILES, "requirements.txt": b"boto3==1.37.0\n"})
    assert _updater(s3, root, runner).install(V2).pip is True
    assert runner.kinds() == ["pip", "selfcheck"] and runner.calls[0][2] == up.PIP_S


def test_an_interrupted_earlier_install_of_the_same_version_is_replaced(root):
    s3 = FakeS3()
    _publish(s3)
    stale = root / la.VERSIONS / V2
    stale.mkdir(parents=True)
    (stale / "half.py").write_text("x", encoding="utf-8")
    (root / la.VERSIONS / f"{V2}.part").mkdir()
    _updater(s3, root).install(V2)
    assert not (stale / "half.py").exists() and (stale / "oregon_sync" / "agent" / "main.py").is_file()


# ---------- refusals before anything is fetched
@pytest.mark.parametrize("version", ["x", "2026-12-02", "", None, "../2.1.0", "20261202.1", "2.1", "2.01.0"])
def test_malformed_version_is_bad_params(root, version):
    s3 = FakeS3()
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(version)
    assert _code(err) == "BAD_PARAMS" and s3.gets == []


@pytest.mark.parametrize("requested", [V1, V2])
def test_a_version_not_newer_than_the_running_one_is_refused(root, requested):
    s3 = FakeS3()
    _publish(s3, version=requested)
    running = root / la.VERSIONS / V2
    running.mkdir(parents=True)
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, running).install(requested)
    assert _code(err) == "VERSION_NOT_NEWER" and s3.gets == []


@pytest.mark.parametrize("requested", [AGENT_VERSION, "1.9.9"])
def test_the_root_bundle_compares_by_its_own_agent_version(root, requested):
    s3 = FakeS3()
    _publish(s3, version=requested)
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(requested)
    assert _code(err) == "VERSION_NOT_NEWER" and s3.gets == []


def test_ordering_is_numeric_not_text(root):
    s3 = FakeS3()
    _publish(s3, version="2.10.0")
    assert _updater(s3, root, running_version="2.9.3").install("2.10.0").new == "2.10.0"
    _publish(s3, version="2.9.4")
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root / la.VERSIONS / "2.10.0").install("2.9.4")
    assert _code(err) == "VERSION_NOT_NEWER"


# ---------- verification
def test_a_bad_signature_is_refused_before_the_zip_is_fetched(root):
    s3 = FakeS3()
    _publish(s3, sign=lambda key, data: ar.sign(bytes(32), data))      # signed with another key
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_SIGNATURE_INVALID" and ar.ZIP not in s3.gets
    _nothing_switched(root)


def test_a_query_pack_signature_does_not_pass_as_a_release(root):
    s3 = FakeS3()
    _publish(s3, sign=qp.sign)
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_SIGNATURE_INVALID"


def test_a_manifest_for_another_version_is_refused(root):
    s3 = FakeS3()
    _publish(s3, version=V2, doc_version=f"{_MAJ}.{_MIN + 2}.0")
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_INVALID"


def test_a_tampered_zip_is_refused(root):
    s3 = FakeS3()
    _publish(s3)
    key = ar.release_prefix(CLIENT, V2) + ar.ZIP
    s3.objects[key] = s3.objects[key][:-1] + bytes([s3.objects[key][-1] ^ 1])
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_ZIP_CHANGED"
    _nothing_switched(root)


def test_a_zip_larger_than_announced_is_refused(root):
    s3 = FakeS3()
    _publish(s3)
    key = ar.release_prefix(CLIENT, V2) + ar.ZIP
    s3.objects[key] += b"padding"
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_ZIP_CHANGED"


def test_a_file_that_differs_from_the_manifest_is_refused(root):
    s3 = FakeS3()
    _publish(s3, files={**FILES, "oregon_sync/agent/main.py": b"print('evil')\n"}, manifest_files=FILES)
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_FILE_CHANGED"
    _nothing_switched(root)


@pytest.mark.parametrize("files", [{**FILES, "oregon_sync/agent/extra.py": b"x"},
                                   {k: v for k, v in FILES.items() if k != "README.md"}])
def test_an_extra_or_missing_file_is_refused(root, files):
    s3 = FakeS3()
    _publish(s3, zip_bytes=_zip(files), manifest_files=FILES)
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_FILE_CHANGED"


@pytest.mark.parametrize("name", ["oregon_sync_agent/../evil.py", "oregon_sync_agent/../../evil.py", "/evil.py",
                                  "oregon_sync_agent/C:/evil.py"])
def test_zip_slip_members_are_refused_and_nothing_is_written_outside(root, name):
    s3 = FakeS3()
    _publish(s3, zip_bytes=_zip(FILES, extra={name: b"evil"}), manifest_files=FILES)
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_UNSAFE_PATH"
    assert not list(root.parent.rglob("evil.py"))
    _nothing_switched(root)


def test_missing_release_and_transient_s3_faults(root):
    s3 = FakeS3()
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "RELEASE_NOT_FOUND"
    s3.fail = EndpointConnectionError(endpoint_url="https://s3")
    with pytest.raises(up.ReleaseUnavailable):
        _updater(s3, root).install(V2)


def test_a_slow_download_is_stopped_by_its_time_limit(root):
    s3 = FakeS3()
    _publish(s3)
    ticks = iter(range(0, 10_000, up.DOWNLOAD_S // 2))
    updater = up.Updater(s3, BUCKET, CLIENT, KEY, root, root / "agent_config.json", run=Runner(), python="python.exe",
                         clock=lambda: next(ticks), chunk=16)
    with pytest.raises(up.ReleaseUnavailable):
        updater.install(V2)
    _nothing_switched(root)


# ---------- pip and self-check failures leave the running version in charge
@pytest.mark.parametrize("runner, code", [
    (Runner(pip=1), "UPDATE_PIP_FAILED"), (Runner(timeout_on="pip"), "UPDATE_PIP_TIMEOUT"),
])
def test_pip_failure_means_no_switch(root, runner, code):
    s3 = FakeS3()
    _publish(s3, files={**FILES, "requirements.txt": b"boto3==1.37.0\n"})
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root, runner).install(V2)
    assert _code(err) == code and "selfcheck" not in runner.kinds()
    _nothing_switched(root)


@pytest.mark.parametrize("runner, code", [
    (Runner(selfcheck=1), "UPDATE_SELFCHECK_FAILED"), (Runner(timeout_on="selfcheck"), "UPDATE_SELFCHECK_TIMEOUT"),
    (Runner(selfcheck_dir="C:/somewhere/else"), "UPDATE_SELFCHECK_FAILED"),     # it imported another copy of the agent
])
def test_self_check_failure_means_no_switch(root, runner, code):
    s3 = FakeS3()
    _publish(s3)
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root, runner).install(V2)
    assert _code(err) == code
    _nothing_switched(root)


def test_missing_running_config_is_refused(root):
    s3 = FakeS3()
    _publish(s3)
    (root / "agent_config.json").unlink()
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "UPDATE_CONFIG_MISSING"
    _nothing_switched(root)


def test_console_python_prefers_python_exe_next_to_pythonw(tmp_path):
    (tmp_path / "pythonw.exe").write_text("", encoding="utf-8")
    assert up.console_python(str(tmp_path / "pythonw.exe")) == str(tmp_path / "pythonw.exe")
    (tmp_path / "python.exe").write_text("", encoding="utf-8")
    assert up.console_python(str(tmp_path / "pythonw.exe")) == str(tmp_path / "python.exe")
    assert up.console_python(str(tmp_path / "python.exe")) == str(tmp_path / "python.exe")


# ---------- the update_agent handler
class FakeUpdater:
    def __init__(self, error: Exception | None = None, old=AGENT_VERSION, pip=False):
        self.error, self.old, self.pip, self.calls = error, old, pip, []

    def install(self, version):
        self.calls.append(version)
        if self.error is not None:
            raise self.error
        return up.Installed(self.old, version, self.pip)


def _ctx(tmp_path, updater=None):
    return h.AgentContext(client="acme", pm=None, ehr=None, attachments_root=None, manifest_file=None, uploader=None,
                          work_dir=tmp_path / "work", window=(time(19), time(6)), now=lambda: datetime(2026, 12, 2, 12),
                          updater=updater)


def _run(ctx, command_id="upd-1", **params):
    result = h.REGISTRY["update_agent"](Command(command_id, "updates", "update_agent", params, "t"), ctx)
    assert decode_result(encode(result)) == result
    return result


def test_update_agent_answers_ok_and_asks_for_a_restart(tmp_path):
    ctx = _ctx(tmp_path, FakeUpdater(old=V1, pip=True))
    result = _run(ctx, version=V2)
    assert result.status == "ok" and result.data == {"old_version": V1, "new_version": V2}
    assert result.counts == {"pip_ran": 1} and ctx.restart_requested is True


def test_update_agent_from_the_root_bundle_reports_its_version(tmp_path):
    assert _run(_ctx(tmp_path, FakeUpdater()), version=V2).data == {"old_version": AGENT_VERSION, "new_version": V2}


@pytest.mark.parametrize("params", [{}, {"version": "x"}, {"version": 20261202}, {"version": "20261202.1"},
                                    {"version": V2, "force": True}])
def test_update_agent_bad_params(tmp_path, params):
    ctx = _ctx(tmp_path, FakeUpdater())
    result = _run(ctx, **params)
    assert result.error_code == "BAD_PARAMS" and ctx.updater.calls == [] and not ctx.restart_requested


def test_update_agent_without_the_key_is_refused(tmp_path):
    assert _run(_ctx(tmp_path), version=V2).error_code == "UPDATE_NOT_CONFIGURED"


@pytest.mark.parametrize("code", ["VERSION_NOT_NEWER", "RELEASE_SIGNATURE_INVALID", "UPDATE_SELFCHECK_FAILED"])
def test_update_agent_refusals_keep_the_agent_running(tmp_path, code):
    ctx = _ctx(tmp_path, FakeUpdater(error=ar.ReleaseError(code)))
    result = _run(ctx, version=V2)
    assert (result.status, result.error_code) == ("failed", code) and not ctx.restart_requested


def test_update_agent_transient_fault_keeps_the_message(tmp_path):
    ctx = _ctx(tmp_path, FakeUpdater(error=up.ReleaseUnavailable("EndpointConnectionError")))
    with pytest.raises(TransientFailure):
        h.REGISTRY["update_agent"](Command("upd-1", "updates", "update_agent", {"version": V2}, "t"), ctx)
    assert not ctx.restart_requested


def test_ping_reports_the_running_release_when_known(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.release = V2
    result = h.REGISTRY["ping"](Command("p1", "checks", "ping", {}, "t"), ctx)
    assert result.data == {"release": V2, "agent_version": AGENT_VERSION}


# ---------- Windows file locks (2.2.0 install first failed with a bare PermissionError)
def test_a_briefly_locked_new_folder_is_renamed_on_a_retry(root, monkeypatch):
    s3 = FakeS3()
    _publish(s3)
    real, calls, waits = Path.rename, [], []

    def flaky(self, target):
        calls.append(self.name)
        if len(calls) < 3:
            raise PermissionError(5, "Access is denied")          # antivirus / indexer still holds a new file
        return real(self, target)
    monkeypatch.setattr(Path, "rename", flaky)
    _updater(s3, root, sleep=waits.append).install(V2)
    assert la.read_pointer(root) == la.Pointer(V2, None) and len(calls) == 3 and waits == [up.RENAME_WAIT_S] * 2


def test_a_folder_that_stays_locked_is_update_folder_locked_and_nothing_switched(root, monkeypatch):
    s3 = FakeS3()
    _publish(s3)

    def locked(self, target):
        raise PermissionError(5, "Access is denied")
    monkeypatch.setattr(Path, "rename", locked)
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root, sleep=lambda s: None).install(V2)
    assert _code(err) == "UPDATE_FOLDER_LOCKED"
    _nothing_switched(root)


def test_any_other_file_error_is_update_io_error_and_nothing_switched(root, monkeypatch):
    s3 = FakeS3()
    _publish(s3)
    monkeypatch.setattr(up.Updater, "_copy_config", lambda self, part: (_ for _ in ()).throw(PermissionError(13, "x")))
    with pytest.raises(ar.ReleaseError) as err:
        _updater(s3, root).install(V2)
    assert _code(err) == "UPDATE_IO_ERROR"
    _nothing_switched(root)
