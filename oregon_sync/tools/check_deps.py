"""Dependency check: runs deptry once per component, each against its OWN requirements file, so an import that is not
declared where it is used fails the check (and the test suite) instead of failing on the client machine or in the image.

    py -m oregon_sync.tools.check_deps            # all components; exit code 1 when anything is undeclared
    py -m oregon_sync.tools.check_deps agent      # one component

Rules: DEP001 (imported, not declared) and DEP003 (imported, but only present as someone else's dependency) are errors.
DEP002 (declared, not imported) is ignored on purpose: the shipped requirements pin every transitive package."""
from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FIRST_PARTY = ("oregon_sync", "ehr_bridge")
MODULE_NAMES = "python-tds=pytds,pillow=PIL,PyYAML=yaml"          # package name -> import name, where they differ
NOT_SOURCE = (r"\.git", "dist", r".*__pycache__")
TESTS = r".*tests"
TIMEOUT_S = 300


@dataclass(frozen=True)
class Component:
    name: str
    roots: tuple[str, ...]              # scanned folders; their top-level modules count as first party
    requirements: str
    with_tests: bool = False            # shipped components: tests are not part of the runtime


COMPONENTS = (
    # the agent bundle ships oregon_sync/agent, oregon_sync/common and the extract runner (ehr_bridge)
    Component("agent", ("oregon_sync/agent", "oregon_sync/common", "ehr_bridge"), "oregon_sync/agent/requirements.txt"),
    Component("controller", ("oregon_sync/controller", "oregon_sync/common"), "oregon_sync/controller/requirements.txt"),
    Component("ehr_bridge", ("ehr_bridge",), "ehr_bridge/requirements.txt"),
    # everything that runs on the workstation: ETL, monitor app, tools, and the tests of every component
    Component("workstation", ("etl", "etl/tests", "aws", "aws/monitor", "ehr_bridge", "ehr_bridge/tests", "oregon_sync"),
              "requirements-dev.txt", with_tests=True),
)


def command(component: Component) -> list[str]:
    cmd = [sys.executable, "-m", "deptry", *component.roots, "--no-ansi", "--ignore", "DEP002",
           "--requirements-files", component.requirements, "--package-module-name-map", MODULE_NAMES]
    for module in FIRST_PARTY:
        cmd += ["--known-first-party", module]
    for pattern in NOT_SOURCE + (() if component.with_tests else (TESTS,)):
        cmd += ["--exclude", pattern]
    return cmd


def check(component: Component, repo: Path = REPO) -> list[str]:
    """The issue lines deptry reports for one component (empty = clean). A deptry failure is itself an issue."""
    done = subprocess.run(command(component), cwd=repo, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    lines = [line.strip() for line in (done.stdout + done.stderr).splitlines()]
    issues = [line for line in lines if " DEP0" in line]
    if done.returncode != 0 and not issues:
        issues = [f"deptry failed (exit {done.returncode}): {lines[-1] if lines else 'no output'}"]
    return issues


def check_all(names: tuple[str, ...] = ()) -> dict[str, list[str]]:
    return {c.name: check(c) for c in COMPONENTS if not names or c.name in names}


def main(argv: list[str] | None = None) -> int:
    names = tuple(sys.argv[1:] if argv is None else argv)
    unknown = [n for n in names if n not in {c.name for c in COMPONENTS}]
    if unknown:
        print(f"unknown component(s): {', '.join(unknown)}; choose from {', '.join(c.name for c in COMPONENTS)}")
        return 2
    results = check_all(names)
    for name, issues in results.items():
        requirements = next(c.requirements for c in COMPONENTS if c.name == name)
        print(f"{'FAIL' if issues else 'OK  '} {name:<12} {requirements}")
        for line in issues:
            print(f"     {line}")
    return 1 if any(results.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
