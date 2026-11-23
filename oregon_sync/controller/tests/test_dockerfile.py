"""Checks the controller image recipe (oregon_sync/controller/Dockerfile, build context = repo root), its requirements and the
repo's .dockerignore from their text, against what the stack's task definition expects (aws/sync-stack.yaml). Docker is not
needed: nothing is built here.
   py -m pytest oregon_sync/controller/tests/test_dockerfile.py -q"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = ROOT / "oregon_sync" / "controller" / "Dockerfile"
REQUIREMENTS = ROOT / "oregon_sync" / "controller" / "requirements.txt"
DOCKERIGNORE = ROOT / ".dockerignore"
STACK = ROOT / "aws" / "sync-stack.yaml"


def instructions() -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments) per instruction, continuation lines joined, comments dropped."""
    text = re.sub(r"\\\n", " ", DOCKERFILE.read_text(encoding="utf-8"))
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    return [(line.split(None, 1)[0].upper(), line.split(None, 1)[1] if " " in line else "") for line in lines]


def args_of(name: str) -> list[str]:
    return [args for instruction, args in instructions() if instruction == name]


def stack_user() -> str:
    return re.search(r"User: '(\d+):(\d+)'", STACK.read_text(encoding="utf-8")).group(1)


def test_base_image_is_python_312_slim():
    assert instructions()[0] == ("FROM", "python:3.12-slim")
    assert len(args_of("FROM")) == 1


def test_requirements_installed_without_cache():
    runs = " ".join(args_of("RUN"))
    assert "pip install --no-cache-dir -r" in runs and "requirements.txt" in runs
    assert any("oregon_sync/controller/requirements.txt" in c for c in args_of("COPY"))


def test_requirements_pin_boto3_and_its_dependencies_exactly():
    pins = dict(line.split("==") for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#"))
    assert {"boto3", "botocore", "s3transfer", "jmespath", "python-dateutil", "six", "urllib3"} == set(pins)
    assert all(re.fullmatch(r"\d+(\.\d+)+(\.post\d+)?", version) for version in pins.values())


def test_copies_only_common_and_controller_code():
    sources = [c.split()[0] for c in args_of("COPY")]
    assert sorted(sources) == sorted([
        "oregon_sync/controller/requirements.txt", "oregon_sync/__init__.py", "oregon_sync/common/", "oregon_sync/controller/",
    ])
    assert not any("agent" in c or "ehr_bridge" in c for c in args_of("COPY"))
    assert not args_of("ADD")


def test_python_environment():
    env = " ".join(args_of("ENV"))
    assert "PYTHONDONTWRITEBYTECODE=1" in env and "PYTHONUNBUFFERED=1" in env


def test_runs_as_the_task_definition_user_with_its_own_tmp():
    uid = stack_user()
    assert args_of("USER") == [f"{uid}:{uid}"]
    runs = " ".join(args_of("RUN"))
    assert f"--uid {uid}" in runs
    assert re.search(rf"chown {uid}:{uid} /tmp", runs)          # the stack mounts a volume there; the root fs is read-only
    order = [i for i, _ in instructions()]
    assert order.index("USER") > max(i for i, (name, _) in enumerate(instructions()) if name in ("RUN", "COPY"))


def test_entrypoint_and_default_command():
    assert [json.loads(a) for a in args_of("ENTRYPOINT")] == [["python", "-m", "oregon_sync.controller.main"]]
    assert [json.loads(a) for a in args_of("CMD")] == [["run"]]


def test_dockerignore_keeps_secrets_data_and_tests_out_of_the_context():
    patterns = {line.strip() for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#")}
    assert {".git", ".superpowers", "dist", "**/tests", "**/__pycache__", "*.csv*", ".env*", "ehr_bridge/ona0067_*"} <= patterns


def test_tmp_is_declared_a_volume_after_its_chown():
    """Fargate gives a task volume mounted on /tmp the image's owner and mode only when the image declares the path as a
    VOLUME; otherwise it is root-owned 0755 and user 10001 cannot write a temp file."""
    order = [instruction for instruction, _ in instructions()]
    assert [json.loads(args) for args in args_of("VOLUME")] == [["/tmp"]]
    chown = next(i for i, (instruction, args) in enumerate(instructions()) if instruction == "RUN" and "chown" in args)
    assert chown < order.index("VOLUME") < order.index("USER")
    assert re.search(r"(?s)MountPoints:.*?ContainerPath: ([^,}\s]+)", STACK.read_text(encoding="utf-8")).group(1) == "/tmp"
