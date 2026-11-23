"""Unit tests for oregon_sync/controller/faults.py: which faults are worth retrying later. No network.
   py -m pytest oregon_sync/controller/tests/test_faults.py -q"""
from __future__ import annotations

import pytest
from botocore import exceptions as bexc

from oregon_sync.controller import faults


@pytest.mark.parametrize("exc", [
    bexc.IncompleteReadError(actual_bytes=1, expected_bytes=2),          # a body cut short while streaming
    bexc.ResponseStreamingError(error=ConnectionError("reset")),
    bexc.EndpointConnectionError(endpoint_url="https://s3.example"),
    ConnectionError("reset"), TimeoutError(),
])
def test_dropped_connections_while_streaming_are_transient(exc):
    assert faults.is_transient(exc)


@pytest.mark.parametrize("exc", [ValueError("x"), bexc.ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")])
def test_permanent_faults_are_not_transient(exc):
    assert not faults.is_transient(exc)
