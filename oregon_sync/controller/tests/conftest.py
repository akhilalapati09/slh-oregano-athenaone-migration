"""Shared fixture of the controller tests: the in-memory environment (fakes of every port, a fake agent) and factories for a
Controller and an Operator wired to it."""
from __future__ import annotations

import dataclasses

import pytest

from oregon_sync.controller import service as svc
from oregon_sync.controller.operator import Operator
from oregon_sync.controller.tests.fakes import BUCKET, CLIENT, Clock, FakeAgent, FakeObjects, FakeQueue, FakeState, Ids


@pytest.fixture
def env():
    clock = Clock()
    state, queue, objects, ids = FakeState(), FakeQueue(), FakeObjects(clock), Ids()

    def controller(stages=None) -> svc.Controller:
        return svc.Controller(state, queue, objects, CLIENT, BUCKET, clock, ids, stages or {})

    def operator() -> Operator:
        return Operator(state, objects, CLIENT, clock)

    agent = FakeAgent(queue, objects)
    fields = ["state", "queue", "objects", "clock", "ids", "controller", "operator", "agent"]
    return dataclasses.make_dataclass("Env", fields)(state, queue, objects, clock, ids, controller, operator, agent)
