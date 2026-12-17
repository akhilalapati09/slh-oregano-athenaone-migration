"""Our side of agent self-updates: build a signed agent release from the agent bundle, publish it to S3, and tell the agent to
install it (update_agent over the command queue, then wait until the new version answers ping).

    py -m oregon_sync.tools.agent_release_tool build   --bump fix --note "one line: what changed"   # or enhancement / feature
    py -m oregon_sync.tools.agent_release_tool build   --current          # build the version already in version.py (2.0.0)
    py -m oregon_sync.tools.agent_release_tool publish --version 2.0.1 [--profile slh-oregano-agent] [--bucket slh-rpa]
    py -m oregon_sync.tools.agent_release_tool update  --version 2.0.1 [--wait 900] [--profile slh-oregano-agent]

The release version is the agent version (oregon_sync/agent/version.py AGENT_VERSION, semantic MAJOR.MINOR.PATCH).
build --bump computes the next one from version.py (fix -> PATCH+1; enhancement -> MINOR+1, PATCH 0; feature -> MAJOR+1,
MINOR and PATCH 0), writes it to version.py, appends "## <version> - <date> - <bump>" + the note to CHANGELOG.md next to it
(both put back if the build fails), then builds; commit both with the release. build runs build_agent_bundle into a temp
folder and writes dist/agent_releases/<version>/: agent.zip (the bundle zip), release.json (version = agent_version, zip
SHA-256 + size, SHA-256 of every file, requirements.txt SHA-256, created_at) and release.sig (HMAC with the query pack key
over b"agent-release\\n" + release.json, so a pack signature can never pass as a release). The bundle's version.py must name
the version being built. Versions are immutable and only go up: build refuses an existing or older one, publish an existing
one. publish uploads to <client>/query-packs/agent-releases/<version>/ (zip, signature, then release.json - its presence
makes the release visible); query-packs/ is where the operator may already write and list, so no IAM change is needed. The
key is read from the same file as query_pack_tool and is never printed, logged or passed on the command line."""
from __future__ import annotations

import argparse
import base64
import hashlib
import re
import shutil
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from oregon_sync import build_agent_bundle as bb
from oregon_sync.common import agent_release as ar
from oregon_sync.common import keys
from oregon_sync.common import query_pack as qp
from oregon_sync.common.protocol import Command, Result
from oregon_sync.tools import query_pack_tool as qpt
from oregon_sync.tools.query_pack_tool import ToolError

DEFAULT_OUT = qpt.APP / "dist" / "agent_releases"
VERSION_FILE = Path(__file__).resolve().parents[1] / "agent" / "version.py"
CHANGELOG = VERSION_FILE.with_name("CHANGELOG.md")
VERSION_REL = "oregon_sync/agent/version.py"           # inside the bundle
MAX_DETAILS_CHARS = 20_000
MAX_NOTE_CHARS = 200
_VERSION_LINE = re.compile(r'^AGENT_VERSION = "([^"\n]*)"$', re.MULTILINE)
RUN_ID = "updates"
UPDATE_WAIT_S = 900          # download + (pip) + self-check on the agent
RESTART_WAIT_S = 300         # the old agent exits, the launcher starts the new one
PING_WAIT_S = 30


# ---------- version.py and CHANGELOG.md

def _check_version(version: object) -> str:
    if not ar.is_release_version(version):
        raise ToolError("version must be MAJOR.MINOR.PATCH, e.g. 2.0.1")
    return version  # type: ignore[return-value]


def read_version(path: Path) -> str:
    """The AGENT_VERSION a version.py declares (ToolError when it holds no semantic version)."""
    match = _VERSION_LINE.search(path.read_text(encoding="utf-8"))
    if not match or not ar.is_release_version(match.group(1)):
        raise ToolError(f"{path.name} holds no AGENT_VERSION = \"MAJOR.MINOR.PATCH\"")
    return match.group(1)


def _write_version(path: Path, version: str) -> None:
    text = path.read_text(encoding="utf-8")
    path.write_text(_VERSION_LINE.sub(f'AGENT_VERSION = "{version}"', text, count=1), encoding="utf-8", newline="\n")


def _add_changelog(path: Path, version: str, bump: str, note: str, details: str, today: str) -> None:
    """Newest first: the entry goes above the previous newest ('## ' heading), under the file's intro."""
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n") if path.exists() else ""
    entry = f"## {version} - {today} - {bump}\n{note}\n" + (f"\n{details}\n" if details else "")
    at = text.find("\n## ")
    if at < 0:
        new = f"{text.rstrip()}\n\n{entry}" if text.strip() else entry
    else:
        new = f"{text[:at].rstrip()}\n\n{entry}\n{text[at + 1:]}"
    path.write_text(new, encoding="utf-8", newline="\n")


def _check_details(details: str | None) -> str:
    """The detailed notes (markdown, optional): '### ' sub-headings and lists - a '# ' / '## ' line would read as a new
    version entry."""
    if details is None:
        return ""
    text = details.replace("\r\n", "\n").strip()
    if not text or len(text) > MAX_DETAILS_CHARS or any(ln.startswith(("# ", "## ")) for ln in text.split("\n")):
        raise ToolError(f"--details-file must be non-empty markdown (### sub-headings, lists), at most {MAX_DETAILS_CHARS}"
                        " characters, with no '# ' or '## ' line")
    return text


def _check_note(note: str | None) -> str:
    text = (note or "").strip()
    if not text or "\n" in text or "\r" in text or len(text) > MAX_NOTE_CHARS:
        raise ToolError(f"--note is required with --bump: one line, at most {MAX_NOTE_CHARS} characters")
    return text


# ---------- build

def _check_buildable(out_dir: Path, version: str) -> None:
    """Versions are immutable and only go up: refuse one that exists or is older than a release already built here."""
    if (out_dir / version).exists():
        raise ToolError(f"release {version} exists - versions are immutable, bump to the next version")
    built = [p.name for p in out_dir.glob("*") if ar.is_release_version(p.name)] if out_dir.is_dir() else []
    newer = [v for v in built if not ar.is_newer(version, v)]
    if newer:
        raise ToolError(f"release {version} is not newer than {max(newer, key=ar.version_key)} built in {out_dir}")


def build_release(out_dir: Path, key: bytes, bump: str | None, note: str | None, version_file: Path = VERSION_FILE,
                  changelog: Path = CHANGELOG, today: str | None = None, now: str | None = None,
                  bundle: Callable[[Path], tuple[Path, Path]] | None = None, details: str | None = None) -> Path:
    """bump None = build the version in version_file as it is; else write the next version + changelog entry, then build.
    version_file and changelog are put back when anything fails, so a failed build leaves no half-bumped version."""
    current = read_version(version_file)
    if bump is None:
        return build(out_dir, current, key, now=now, bundle=bundle)
    if bump not in ar.BUMPS:
        raise ToolError(f"--bump must be one of {', '.join(ar.BUMPS)}")
    text = _check_note(note)
    body = _check_details(details)
    version = ar.next_version(current, bump)
    _check_buildable(out_dir, version)
    saved = {path: path.read_bytes() if path.exists() else None for path in (version_file, changelog)}
    try:
        _write_version(version_file, version)
        _add_changelog(changelog, version, bump, text, body, today or datetime.now().strftime("%Y-%m-%d"))
        return build(out_dir, version, key, now=now, bundle=bundle)
    except BaseException:
        for path, data in saved.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        raise


def build(out_dir: Path, version: str, key: bytes, now: str | None = None,
          bundle: Callable[[Path], tuple[Path, Path]] | None = None) -> Path:
    """bundle(dist) -> (bundle folder, zip): build_agent_bundle.build unless given."""
    _check_version(version)
    _check_buildable(out_dir, version)
    folder = out_dir / version
    part = out_dir / f"{version}.part"
    shutil.rmtree(part, ignore_errors=True)
    part.mkdir(parents=True)
    try:
        bundle_dir, zip_path = (bundle or bb.build)(part / "bundle")
        bundled = bundle_dir / VERSION_REL
        if not bundled.is_file() or read_version(bundled) != version:
            raise ToolError(f"the bundle's version.py does not say {version} - build with --bump or --current")
        files = {p.relative_to(bundle_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(bundle_dir.rglob("*")) if p.is_file()}
        zipped = zip_path.read_bytes()
        (part / ar.ZIP).write_bytes(zipped)
        manifest = ar.manifest_bytes({
            "format": ar.FORMAT, "kind": ar.KIND, "version": version, "agent_version": version,
            "zip_sha256": hashlib.sha256(zipped).hexdigest(), "zip_bytes": len(zipped),
            "requirements_sha256": files.get(ar.REQUIREMENTS, ""), "files": files,
            "created_at": now or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
        ar.parse_release(manifest)                                    # the agent's own rules
        shutil.rmtree(part / "bundle")
        (part / ar.SIGNATURE).write_text(ar.sign(key, manifest), encoding="ascii")
        (part / ar.RELEASE).write_bytes(manifest)
        part.rename(folder)
    except ar.ReleaseError as exc:
        raise ToolError(f"the bundle does not make a valid release ({exc.code})") from None
    finally:
        shutil.rmtree(part, ignore_errors=True)
    return folder


# ---------- publish

def publish(s3: Any, bucket: str, client: str, release_dir: Path) -> list[str]:
    """Uploads the zip, then the signature, then release.json (whose presence makes the release visible to the agent)."""
    version = release_dir.name
    try:
        release = ar.parse_release((release_dir / ar.RELEASE).read_bytes())
    except (OSError, ar.ReleaseError):
        raise ToolError(f"{release_dir} is not a built release") from None
    if release.version != version or not keys.is_folder(client):
        raise ToolError("release folder and manifest do not match")
    prefix = ar.release_prefix(client, version)
    if qpt._exists(s3, bucket, prefix + ar.RELEASE):
        raise ToolError(f"release {version} is already published - versions are immutable, bump to the next version")
    uploaded = []
    for name in (ar.ZIP, ar.SIGNATURE, ar.RELEASE):
        data = (release_dir / name).read_bytes()
        checksum = base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")
        s3.put_object(Bucket=bucket, Key=prefix + name, Body=data, ChecksumSHA256=checksum)
        uploaded.append(prefix + name)
    return uploaded


# ---------- update

def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def update(sqs: Any, command_url: str, result_url: str, version: str, wait_s: int = UPDATE_WAIT_S,
           clock: Callable[[], float] = time.monotonic, stamp: str | None = None) -> Result:
    """Send update_agent and wait for its answer (the agent answers before it restarts)."""
    _check_version(version)
    command = Command(f"upd-{version}-{stamp or _stamp()}", RUN_ID, "update_agent", {"version": version}, qpt._issued())
    return qpt._send_and_wait(sqs, command_url, result_url, command, wait_s, clock)


def update_lines(result: Result) -> list[str]:
    if result.status != "ok":
        return [f"update REFUSED: {result.error_code or result.status}"]
    d = result.data
    pip = "yes" if result.counts.get("pip_ran") else "no"
    return [f"agent updated {d.get('old_version', '?')} -> {d.get('new_version', '?')} (pip: {pip})"]


def wait_for_release(sqs: Any, command_url: str, result_url: str, version: str, wait_s: int = RESTART_WAIT_S,
                     clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> Result:
    """Ping until the agent reports agent_version == `version` (each ping has its own id: a journaled answer is never
    replayed)."""
    deadline = clock() + wait_s
    n = 0
    while clock() < deadline:
        n += 1
        try:
            result = qpt.health(sqs, command_url, result_url, wait_s=PING_WAIT_S, clock=clock, stamp=f"{_stamp()}-{n}")
        except ToolError:
            continue                                   # restarting: no answer yet
        if result.data.get("agent_version") == version:
            return result
        sleep(10)
    raise ToolError(f"the agent did not report version {version} within {wait_s}s - check launcher.log on the box "
                    "(update_rolled_back means the new version did not start)")


# ---------- command line

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    level = b.add_mutually_exclusive_group(required=True)
    level.add_argument("--bump", choices=ar.BUMPS, help="fix -> PATCH, enhancement -> MINOR, feature -> MAJOR")
    level.add_argument("--current", action="store_true", help="build the version in version.py without a bump")
    b.add_argument("--note", default=None, help="one line for CHANGELOG.md (required with --bump)")
    b.add_argument("--details-file", type=Path, default=None,
                   help="markdown with the detailed changes (### Added / Changed / Fixed / Deploy ...) under the note")
    b.add_argument("--out", type=Path, default=DEFAULT_OUT)
    b.add_argument("--key-file", type=Path, default=qpt.DEFAULT_KEY_FILE)
    for name in ("publish", "update"):
        p = sub.add_parser(name)
        p.add_argument("--version", required=True)
        p.add_argument("--out", type=Path, default=DEFAULT_OUT)
        p.add_argument("--profile", default=None, help="AWS profile (default: the normal AWS credential chain)")
        for setting, value in qpt.DEFAULTS.items():
            p.add_argument(f"--{setting.replace('_', '-')}", default=value)
    sub.choices["update"].add_argument("--wait", type=int, default=UPDATE_WAIT_S, help="seconds to wait for the answer")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "build":
            details = a.details_file.read_text(encoding="utf-8") if a.details_file else None
            folder = build_release(a.out, qpt.read_key(a.key_file), a.bump, a.note, VERSION_FILE, CHANGELOG,
                                   details=details)
            release = ar.parse_release((folder / ar.RELEASE).read_bytes())
            print(f"release {release.version} ({a.bump or 'current'}): {len(release.files)} files, "
                  f"zip {release.zip_bytes // 1024} KB -> {folder}")
            if a.bump:
                print(f"{VERSION_FILE.name} and {CHANGELOG.name} now say {release.version} - commit them with the release")
        elif a.cmd == "publish":
            s3, _ = qpt._session(a.profile, a.region)
            done = publish(s3, a.bucket, a.client, a.out / a.version)
            print(f"published {len(done)} files to s3://{a.bucket}/{ar.release_prefix(a.client, a.version)}")
        else:
            _, sqs = qpt._session(a.profile, a.region)
            print(f"sent update_agent {a.version}; waiting up to {a.wait}s for the answer ...")
            result = update(sqs, a.command_queue_url, a.result_queue_url, a.version, a.wait)
            print(*update_lines(result), sep="\n")
            if result.status != "ok":
                return 1
            print(f"waiting up to {RESTART_WAIT_S}s for release {a.version} to answer ping ...")
            print(*qpt.health_lines(wait_for_release(sqs, a.command_queue_url, a.result_queue_url, a.version)), sep="\n")
    except (ToolError, qp.PackError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
