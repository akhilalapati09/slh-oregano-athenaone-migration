"""Dependency check (deptry): every third-party import must be declared in the requirements file of the component that
uses it. No network, no AWS.   py -m pytest oregon_sync/tools/tests/test_check_deps.py -q"""
from __future__ import annotations

import pytest

from oregon_sync.tools import check_deps as cd


def test_every_component_points_at_existing_roots_and_requirements():
    assert [c.name for c in cd.COMPONENTS] == ["agent", "controller", "ehr_bridge", "workstation"]
    for c in cd.COMPONENTS:
        assert (cd.REPO / c.requirements).is_file(), c.requirements
        for root in c.roots:
            assert (cd.REPO / root).is_dir(), root


def test_command_scans_the_component_against_its_own_requirements_file():
    agent = next(c for c in cd.COMPONENTS if c.name == "agent")
    cmd = cd.command(agent)
    assert cmd[1:3] == ["-m", "deptry"]
    assert cmd[cmd.index("--requirements-files") + 1] == "oregon_sync/agent/requirements.txt"
    assert "oregon_sync/agent" in cmd and "ehr_bridge" in cmd            # the agent bundle ships the extract runner too
    assert cmd[cmd.index("--ignore") + 1] == "DEP002"                    # pinned transitive packages are intentional
    assert "python-tds=pytds" in cmd[cmd.index("--package-module-name-map") + 1]


def test_shipped_components_do_not_scan_their_tests_but_the_workstation_does():
    for c in cd.COMPONENTS:
        assert c.with_tests is (c.name == "workstation")


def test_all_components_are_clean():
    pytest.importorskip("deptry")
    results = cd.check_all()
    assert {name: issues for name, issues in results.items() if issues} == {}


def test_an_undeclared_import_is_reported(tmp_path):
    pytest.importorskip("deptry")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("import boto3\nimport undeclared_package_xyz\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("boto3==1.44.9\n", encoding="utf-8")
    probe = cd.Component("probe", ("pkg",), "requirements.txt")
    issues = cd.check(probe, repo=tmp_path)
    assert len(issues) == 1 and "DEP001" in issues[0] and "undeclared_package_xyz" in issues[0]
