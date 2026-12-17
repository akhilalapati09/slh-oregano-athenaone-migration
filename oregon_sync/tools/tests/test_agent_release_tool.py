"""Unit tests for oregon_sync/tools/agent_release_tool.py: build + sign an agent release from the agent bundle, publish it to
(fake) S3 without ever overwriting, send update_agent through (fake) SQS. The last test feeds a release built from the real
bundle to the agent's own Updater. Nothing touches AWS.
   py -m pytest oregon_sync/tools/tests/test_agent_release_tool.py -q"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from oregon_sync import build_agent_bundle as bb
from oregon_sync.agent import handlers as h
from oregon_sync.agent import launcher as la
from oregon_sync.agent import updater as up
from oregon_sync.common import agent_release as ar
from oregon_sync.common.protocol import Result, decode_command, encode
from oregon_sync.tools import agent_release_tool as tool

KEY = bytes(range(32))
CLIENT, BUCKET = "migration/Oregon", "bucket"
V2 = "2.1.0"
TODAY = "2026-12-03"
FILES = {"README.md": b"# agent\n", "requirements.txt": b"boto3==1.36.0\n", "oregon_sync/agent/main.py": b"x = 1\n"}
VERSION_REL = "oregon_sync/agent/version.py"


def _version_py(version: str) -> bytes:
    return f'"""Agent version."""\n\nAGENT_VERSION = "{version}"\n'.encode()


def bundle_from(version_file: Path):
    """Same shape as build_agent_bundle.build (dist/oregon_sync_agent/ + a zip whose members sit under
    oregon_sync_agent/), with version.py copied from version_file when the bundle is built - like the real one."""
    def bundle(dist: Path, today: str | None = None) -> tuple[Path, Path]:
        files = {**FILES, VERSION_REL: version_file.read_bytes()}
        folder = dist / bb.NAME
        for rel, data in files.items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_bytes(data)
        zpath = dist / f"{bb.NAME}_20261203.zip"
        with zipfile.ZipFile(zpath, "w") as z:
            for rel, data in files.items():
                z.writestr(f"{bb.NAME}/{rel}", data)
        return folder, zpath
    return bundle


def _version_file(tmp_path, version: str = V2) -> Path:
    path = tmp_path / "src" / "version.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_version_py(version))
    return path


def _build(tmp_path, version=V2, bundled=None):
    bundle = bundle_from(_version_file(tmp_path, bundled or version))
    return tool.build(tmp_path / "releases", version, KEY, now="2026-12-02T10:00:00Z", bundle=bundle)


# ---------- build
def test_build_writes_a_signed_release_the_agent_rules_accept(tmp_path):
    folder = _build(tmp_path)
    assert folder == tmp_path / "releases" / V2
    assert sorted(p.name for p in folder.iterdir()) == sorted([ar.RELEASE, ar.SIGNATURE, ar.ZIP])
    data = (folder / ar.RELEASE).read_bytes()
    assert ar.verify(KEY, data, (folder / ar.SIGNATURE).read_text(encoding="ascii"))
    rel = ar.parse_release(data)
    zipped = (folder / ar.ZIP).read_bytes()
    assert rel.version == V2 and rel.agent_version == V2 and rel.created_at == "2026-12-02T10:00:00Z"
    assert rel.zip_sha256 == hashlib.sha256(zipped).hexdigest() and rel.zip_bytes == len(zipped)
    assert rel.files == {k: hashlib.sha256(v).hexdigest() for k, v in {**FILES, VERSION_REL: _version_py(V2)}.items()}
    assert rel.requirements_sha256 == hashlib.sha256(FILES["requirements.txt"]).hexdigest()
    assert not list((tmp_path / "releases").glob("*.part"))


def test_build_refuses_an_existing_version_and_a_malformed_version(tmp_path):
    _build(tmp_path)
    with pytest.raises(tool.ToolError, match="immutable"):
        _build(tmp_path)
    for bad in ("20261202.1", "2.1", "2.01.0", "v2.1.0"):
        with pytest.raises(tool.ToolError, match="MAJOR.MINOR.PATCH"):
            _build(tmp_path, version=bad)


def test_build_refuses_a_version_not_newer_than_a_release_already_built(tmp_path):
    _build(tmp_path, version="2.10.0")
    with pytest.raises(tool.ToolError, match="2.10.0"):
        _build(tmp_path, version="2.9.3")                       # numeric order: 2.9.3 < 2.10.0
    assert sorted(p.name for p in (tmp_path / "releases").iterdir()) == ["2.10.0"]


def test_build_refuses_a_bundle_whose_version_file_says_another_version(tmp_path):
    with pytest.raises(tool.ToolError, match="version.py"):
        _build(tmp_path, version=V2, bundled="2.0.0")
    assert not (tmp_path / "releases" / V2).exists() and not list((tmp_path / "releases").glob("*.part"))


def test_build_never_writes_the_key(tmp_path):
    folder = _build(tmp_path)
    for path in folder.iterdir():
        assert KEY.hex().encode() not in path.read_bytes()


# ---------- build with a version bump (version.py + CHANGELOG.md) or the current version
def _release_inputs(tmp_path, version="2.0.0"):
    version_file = _version_file(tmp_path, version)
    changelog = version_file.with_name("CHANGELOG.md")
    changelog.write_text("# versions\n\n## 2.0.0 - 2026-12-03 - feature\nfirst\n", encoding="utf-8")
    return version_file, changelog


def _bump(tmp_path, version_file, changelog, bump, note="fixed the thing", details=None):
    return tool.build_release(tmp_path / "releases", KEY, bump=bump, note=note, version_file=version_file,
                              changelog=changelog, today=TODAY, now="2026-12-03T10:00:00Z",
                              bundle=bundle_from(version_file), details=details)


@pytest.mark.parametrize("bump, expected", [("fix", "2.0.1"), ("enhancement", "2.1.0"), ("feature", "3.0.0")])
def test_bump_writes_the_next_version_appends_the_changelog_and_builds_it(tmp_path, bump, expected):
    version_file, changelog = _release_inputs(tmp_path)
    folder = _bump(tmp_path, version_file, changelog, bump)
    assert folder == tmp_path / "releases" / expected
    assert tool.read_version(version_file) == expected
    assert changelog.read_text(encoding="utf-8") == (f"# versions\n\n## {expected} - {TODAY} - {bump}\nfixed the thing\n\n"
                                                     "## 2.0.0 - 2026-12-03 - feature\nfirst\n")      # newest first
    rel = ar.parse_release((folder / ar.RELEASE).read_bytes())
    assert rel.version == expected and rel.files[VERSION_REL] == hashlib.sha256(_version_py(expected)).hexdigest()


def test_bump_refuses_a_release_that_already_exists_locally_and_changes_nothing(tmp_path):
    version_file, changelog = _release_inputs(tmp_path)
    (tmp_path / "releases" / "2.0.1").mkdir(parents=True)
    before = version_file.read_bytes(), changelog.read_bytes()
    with pytest.raises(tool.ToolError, match="2.0.1"):
        _bump(tmp_path, version_file, changelog, "fix")
    assert (version_file.read_bytes(), changelog.read_bytes()) == before


def test_bump_puts_version_and_changelog_back_when_the_build_fails(tmp_path):
    version_file, changelog = _release_inputs(tmp_path)
    before = version_file.read_bytes(), changelog.read_bytes()

    def broken(dist, today=None):
        raise tool.ToolError("bundle failed")

    with pytest.raises(tool.ToolError, match="bundle failed"):
        tool.build_release(tmp_path / "releases", KEY, bump="fix", note="x", version_file=version_file,
                           changelog=changelog, today=TODAY, bundle=broken)
    assert (version_file.read_bytes(), changelog.read_bytes()) == before


@pytest.mark.parametrize("bump, note", [("fix", ""), ("fix", "   "), ("fix", "two\nlines"), ("fix", None), ("patch", "x")])
def test_bump_needs_a_known_level_and_a_one_line_note(tmp_path, bump, note):
    version_file, changelog = _release_inputs(tmp_path)
    before = version_file.read_bytes(), changelog.read_bytes()
    with pytest.raises(tool.ToolError):
        _bump(tmp_path, version_file, changelog, bump, note=note)
    assert (version_file.read_bytes(), changelog.read_bytes()) == before and not (tmp_path / "releases").exists()


def test_bump_writes_the_detailed_notes_under_the_summary(tmp_path):
    version_file, changelog = _release_inputs(tmp_path)
    details = "### Changed\n- S06 pulls 75 terms\n- builder keeps the basics\n\n### Deploy\n- nothing on the box\n"
    _bump(tmp_path, version_file, changelog, "fix", details=details)
    text = changelog.read_text(encoding="utf-8")
    assert text.startswith(f"# versions\n\n## 2.0.1 - {TODAY} - fix\nfixed the thing\n\n### Changed\n- S06 pulls 75 terms\n")
    assert text.endswith("- nothing on the box\n\n## 2.0.0 - 2026-12-03 - feature\nfirst\n")


@pytest.mark.parametrize("details", ["", "   \n", "## 9.9.9 fake heading\n", "ok\n# top heading\n", "x" * 20001])
def test_details_that_would_break_the_changelog_are_refused(tmp_path, details):
    version_file, changelog = _release_inputs(tmp_path)
    before = version_file.read_bytes(), changelog.read_bytes()
    with pytest.raises(tool.ToolError):
        _bump(tmp_path, version_file, changelog, "fix", details=details)
    assert (version_file.read_bytes(), changelog.read_bytes()) == before


def test_current_builds_the_version_in_version_py_without_changing_it(tmp_path):
    version_file, changelog = _release_inputs(tmp_path)
    before = version_file.read_bytes(), changelog.read_bytes()
    folder = tool.build_release(tmp_path / "releases", KEY, bump=None, note=None, version_file=version_file,
                                changelog=changelog, today=TODAY, bundle=bundle_from(version_file))
    assert folder.name == "2.0.0" and (version_file.read_bytes(), changelog.read_bytes()) == before


def test_read_version_refuses_a_file_without_a_semantic_version(tmp_path):
    path = tmp_path / "version.py"
    for text in ("x = 1\n", 'AGENT_VERSION = "20261202.1"\n', "AGENT_VERSION = 1\n"):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(tool.ToolError):
            tool.read_version(path)


def test_the_real_version_file_holds_the_running_agent_version():
    assert tool.read_version(tool.VERSION_FILE) == h.AGENT_VERSION and ar.is_release_version(h.AGENT_VERSION)
    assert f"## {h.AGENT_VERSION} - " in tool.CHANGELOG.read_text(encoding="utf-8")


# ---------- publish
class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {}

    def put_object(self, Bucket, Key, Body, **kw):
        assert kw["ChecksumSHA256"]
        self.puts.append(Key)
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


def test_publish_uploads_zip_and_signature_first_and_the_manifest_last(tmp_path):
    folder = _build(tmp_path)
    s3 = FakeS3()
    tool.publish(s3, BUCKET, CLIENT, folder)
    prefix = f"{CLIENT}/query-packs/agent-releases/{V2}/"     # covered by the operator's query-packs grants
    assert s3.puts == [prefix + ar.ZIP, prefix + ar.SIGNATURE, prefix + ar.RELEASE]


def test_publish_never_overwrites_a_published_version(tmp_path):
    folder = _build(tmp_path)
    s3 = FakeS3()
    s3.objects[f"{CLIENT}/query-packs/agent-releases/{V2}/{ar.RELEASE}"] = b"{}"
    with pytest.raises(tool.ToolError, match="already published"):
        tool.publish(s3, BUCKET, CLIENT, folder)
    assert s3.puts == []


def test_publish_refuses_a_folder_that_does_not_match_its_manifest(tmp_path):
    folder = _build(tmp_path)
    moved = folder.rename(folder.with_name("2.2.0"))
    with pytest.raises(tool.ToolError):
        tool.publish(FakeS3(), BUCKET, CLIENT, moved)


# ---------- update
class FakeSqs:
    def __init__(self, replies):
        self.sent: list[tuple[str, str]] = []
        self.replies = list(replies)
        self.deleted: list[str] = []

    def send_message(self, QueueUrl, MessageBody):
        self.sent.append((QueueUrl, MessageBody))

    def receive_message(self, QueueUrl, **kw):
        bodies = self.replies.pop(0) if self.replies else []
        return {"Messages": [{"Body": b(self), "ReceiptHandle": f"r{len(self.sent)}"} for b in bodies]}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)

    def change_message_visibility(self, **kw):
        pass


def _reply(kind, status="ok", data=None, error_code=None, counts=None):
    def make(sqs):
        cmd = decode_command(sqs.sent[-1][1])
        return encode(Result(cmd.command_id, cmd.run_id, kind, status, counts or {}, data=data or {},
                             error_code=error_code, finished_at="2026-12-02T10:00:00Z"))
    return make


def test_update_sends_update_agent_and_returns_the_answer():
    sqs = FakeSqs([[_reply("update_agent", data={"old_version": "2.0.0", "new_version": V2}, counts={"pip_ran": 0})]])
    result = tool.update(sqs, "cmd-url", "res-url", V2, wait_s=900, clock=iter(range(0, 10_000, 20)).__next__,
                         stamp="20261202_100000")
    url, body = sqs.sent[0]
    cmd = decode_command(body)
    assert url == "cmd-url" and cmd.kind == "update_agent" and cmd.params == {"version": V2}
    assert cmd.run_id == "updates" and cmd.command_id == f"upd-{V2}-20261202_100000"
    assert result.data["new_version"] == V2 and tool.update_lines(result) == [f"agent updated 2.0.0 -> {V2} (pip: no)"]


def test_update_lines_for_a_refusal():
    result = Result("u", "updates", "update_agent", "failed", {}, error_code="VERSION_NOT_NEWER", finished_at="t")
    assert tool.update_lines(result) == ["update REFUSED: VERSION_NOT_NEWER"]


def test_update_refuses_a_bad_version_without_sending():
    sqs = FakeSqs([])
    for bad in ("x", "20261202.1", "2.1"):
        with pytest.raises(tool.ToolError):
            tool.update(sqs, "c", "r", bad, wait_s=1)
    assert sqs.sent == []


def test_running_release_waits_for_the_new_version_to_answer_ping():
    sqs = FakeSqs([[_reply("ping", data={"release": "root", "agent_version": "2.0.0"})], [],
                   [_reply("ping", data={"release": V2, "agent_version": V2})]])
    clock = iter(range(0, 10_000, 5)).__next__
    result = tool.wait_for_release(sqs, "c", "r", V2, wait_s=600, clock=clock, sleep=lambda s: None)
    assert result.data["agent_version"] == V2 and len(sqs.sent) == 2
    assert len({decode_command(b).command_id for _, b in sqs.sent}) == 2        # every ping has its own id (no replay)


def _cli(tmp_path, monkeypatch):
    key_file = tmp_path / "pack.key"
    key_file.write_text(KEY.hex(), encoding="ascii")
    version_file, changelog = _release_inputs(tmp_path)
    monkeypatch.setattr(tool, "VERSION_FILE", version_file)
    monkeypatch.setattr(tool, "CHANGELOG", changelog)
    monkeypatch.setattr(tool.bb, "build", bundle_from(version_file))
    return ["--out", str(tmp_path / "rel"), "--key-file", str(key_file)], version_file


def test_cli_build_bump_prints_the_release_and_never_the_key(tmp_path, capsys, monkeypatch):
    common, version_file = _cli(tmp_path, monkeypatch)
    assert tool.main(["build", "--bump", "fix", "--note", "retry the S11 copy", *common]) == 0
    out = capsys.readouterr().out
    assert "2.0.1" in out and "fix" in out and KEY.hex() not in out
    assert json.loads((tmp_path / "rel" / "2.0.1" / ar.RELEASE).read_text(encoding="ascii"))["version"] == "2.0.1"
    assert tool.read_version(version_file) == "2.0.1"


def test_cli_build_current_builds_the_version_in_version_py(tmp_path, capsys, monkeypatch):
    common, _ = _cli(tmp_path, monkeypatch)
    assert tool.main(["build", "--current", *common]) == 0
    assert (tmp_path / "rel" / "2.0.0" / ar.RELEASE).is_file()


@pytest.mark.parametrize("args", [["build"], ["build", "--bump", "fix", "--current"], ["build", "--version", "2.0.1"],
                                  ["build", "--bump", "major", "--note", "x"]])
def test_cli_build_needs_exactly_one_of_bump_or_current(tmp_path, monkeypatch, args):
    common, _ = _cli(tmp_path, monkeypatch)
    with pytest.raises(SystemExit):
        tool.main([*args, *common])


def test_cli_build_bump_without_a_note_is_refused(tmp_path, capsys, monkeypatch):
    common, version_file = _cli(tmp_path, monkeypatch)
    assert tool.main(["build", "--bump", "fix", *common]) == 1
    assert "note" in capsys.readouterr().err and tool.read_version(version_file) == "2.0.0"


# ---------- end to end: a release from the real bundle is accepted by the agent's updater
def test_a_release_built_from_the_real_bundle_installs_on_the_agent(tmp_path):
    folder = tool.build(tmp_path / "releases", h.AGENT_VERSION, KEY, now="2026-12-02T10:00:00Z")
    s3 = FakeS3()
    tool.publish(s3, BUCKET, CLIENT, folder)
    root = tmp_path / "C_oregon_sync_agent"
    root.mkdir()
    (root / "agent_config.json").write_text("{}", encoding="utf-8")
    (root / "requirements.txt").write_bytes((bb.AGENT / "requirements.txt").read_bytes())
    calls = []

    def runner(args, cwd, timeout):
        calls.append(args[1:3])
        return 0, f"{up.SELFCHECK_OK} {cwd}\n"

    installed = up.Updater(s3, BUCKET, CLIENT, KEY, root, root / "agent_config.json", run=runner,
                           python="python.exe", running_version="1.0.0").install(h.AGENT_VERSION)
    assert installed == up.Installed("1.0.0", h.AGENT_VERSION, False) and calls == [["-m", "oregon_sync.agent.main"]]
    assert (root / la.VERSIONS / h.AGENT_VERSION / "oregon_sync" / "agent" / "launcher.py").is_file()
    assert la.read_pointer(root) == la.Pointer(h.AGENT_VERSION, None)


def test_the_real_self_check_runs_the_new_version_in_a_child_process(tmp_path, monkeypatch):
    """No fakes below the S3 client: real bundle, real zip extraction, real `python -m oregon_sync.agent.main selfcheck`
    in the new folder (synthetic config and secrets; it connects to nothing)."""
    import sys
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    state = tmp_path / "local" / "oregon_sync"
    state.mkdir(parents=True)
    (state / ".env.config").write_text("AWS_ACCESS_KEY_ID=AKIASYNTHETIC\nAWS_SECRET_ACCESS_KEY=synthetic\nPM_PASSWORD=x\n"
                                       "EHR_PASSWORD=y\n", encoding="utf-8")
    folder = tool.build(tmp_path / "releases", h.AGENT_VERSION, KEY, now="2026-12-02T10:00:00Z")
    s3 = FakeS3()
    tool.publish(s3, BUCKET, CLIENT, folder)
    root = tmp_path / "agent"
    root.mkdir()
    config = {"client": "acme", "region": "us-east-1", "bucket": "acme-sync", "command_queue_url": "https://sqs/1/cmd",
              "result_queue_url": "https://sqs/1/res", "pm_server": "pmhost", "pm_database": "PM", "pm_user": "reader",
              "ehr_tns_alias": "test.world", "pm_allow_unencrypted": True}
    (root / "agent_config.json").write_text(json.dumps(config), encoding="utf-8")
    (root / "requirements.txt").write_bytes((bb.AGENT / "requirements.txt").read_bytes())
    updater = up.Updater(s3, BUCKET, CLIENT, KEY, root, root / "agent_config.json", python=sys.executable,
                         running_version="1.0.0")
    assert updater.install(h.AGENT_VERSION) == up.Installed("1.0.0", h.AGENT_VERSION, False)
    assert la.agent_dir(root, la.read_pointer(root)) == root / la.VERSIONS / h.AGENT_VERSION
