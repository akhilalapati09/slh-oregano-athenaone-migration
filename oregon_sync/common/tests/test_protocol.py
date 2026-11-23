"""Unit tests for oregon_sync/common/protocol.py. Synthetic data only.
   py -m pytest oregon_sync -q"""
from __future__ import annotations

import json

import pytest

from oregon_sync.common import protocol as p

SHA = "a" * 64


def _command(**kw) -> p.Command:
    base = dict(command_id="c1", run_id="r1", kind="ping", params={"n": 1}, issued_at="2026-11-23T00:00:00Z")
    return p.Command(**{**base, **kw})


def _result(**kw) -> p.Result:
    base = dict(command_id="c1", run_id="r1", kind="extract_pm", status="ok", counts={"rows": 3})
    return p.Result(**{**base, **kw})


def _code(fn, *args) -> str:
    with pytest.raises(p.ProtocolError) as exc:
        fn(*args)
    return exc.value.code


def test_command_round_trip():
    cmd = _command()
    body = p.encode(cmd)
    assert p.decode_command(body) == cmd
    assert body == p.encode(_command())
    assert " " not in body and body.index('"command_id"') < body.index('"kind"')


def test_result_round_trip_with_artifacts_and_items():
    res = _result(
        status="partial",
        artifacts=(p.Artifact("acme/sync/r1/x.gz", SHA, 10, 3),),
        items=(p.Item("D1", "ok"), p.Item("D2", "failed", "FILE_MISSING")),
        data={"watermark": "2026-11-23T00:00:00Z"},
        error_code="QueryError",
        finished_at="2026-11-23T01:00:00Z",
    )
    back = p.decode_result(p.encode(res))
    assert back == res
    assert isinstance(back.artifacts, tuple) and isinstance(back.items[0], p.Item)
    assert json.loads(p.encode(res))["version"] == p.PROTOCOL_VERSION


@pytest.mark.parametrize(
    "body, code",
    [
        ("{", "BAD_JSON"),
        ("[1]", "BAD_JSON"),
        (json.dumps({**json.loads(p.encode(_command())), "version": 2}), "BAD_VERSION"),
        (json.dumps({**json.loads(p.encode(_command())), "kind": "rm -rf"}), "UNKNOWN_KIND"),
        (json.dumps({k: v for k, v in json.loads(p.encode(_command())).items() if k != "run_id"}), "MISSING_FIELD"),
        (json.dumps({**json.loads(p.encode(_command())), "params": []}), "MISSING_FIELD"),
    ],
)
def test_bad_messages_raise_typed_error(body, code):
    assert _code(p.decode_command, body) == code


def test_bad_result_messages_raise_typed_error():
    good = json.loads(p.encode(_result()))
    assert _code(p.decode_result, json.dumps({**good, "version": 2})) == "BAD_VERSION"
    assert _code(p.decode_result, json.dumps({**good, "status": "weird"})) == "BAD_REASON"
    assert _code(p.decode_result, json.dumps({**good, "counts": {"rows": "3"}})) == "MISSING_FIELD"
    assert _code(p.decode_result, json.dumps({**good, "artifacts": [{"s3_key": "k"}]})) == "MISSING_FIELD"
    assert _code(p.decode_result, json.dumps({k: v for k, v in good.items() if k != "counts"})) == "MISSING_FIELD"


def test_free_text_reason_rejected():
    assert _code(p.encode, _result(items=(p.Item("D1", "failed", "Smith, John"),))) == "BAD_REASON"
    assert _code(p.encode, _result(error_code="Smith, John")) == "BAD_REASON"
    assert _code(p.encode, _result(items=(p.Item("D1", "Smith, John"),))) == "BAD_REASON"
    wire = json.loads(p.encode(_result(items=(p.Item("D1", "failed", "FILE_MISSING"),))))
    wire["items"][0]["reason"] = "Smith, John"
    assert _code(p.decode_result, json.dumps(wire)) == "BAD_REASON"
    wire["items"][0]["reason"] = "NOT_A_REASON"
    assert _code(p.decode_result, json.dumps(wire)) == "BAD_REASON"


def test_error_message_never_contains_the_offending_value():
    with pytest.raises(p.ProtocolError) as exc:
        p.encode(_result(error_code="Smith, John"))
    assert "Smith" not in str(exc.value) and "BAD_REASON" in str(exc.value) and "error_code" in str(exc.value)


def test_encode_rejects_invalid_messages():
    assert _code(p.encode, _command(kind="rm -rf")) == "UNKNOWN_KIND"
    assert _code(p.encode, _command(version=2)) == "BAD_VERSION"
    assert _code(p.encode, _result(status="weird")) == "BAD_REASON"
    assert _code(p.encode, _result(counts={"rows": "3"})) == "MISSING_FIELD"


def test_oversize_message_rejected():
    big = _command(params={"ids": "x" * (240 * 1024)})
    assert _code(p.encode, big) == "TOO_LARGE"
    body = json.dumps({**json.loads(p.encode(_command())), "params": {"ids": "x" * (240 * 1024)}})
    assert _code(p.decode_command, body) == "TOO_LARGE"


def test_result_kind_accepts_unknown_but_command_does_not():
    res = _result(kind="unknown", status="failed", error_code="UNKNOWN_KIND")
    assert p.decode_result(p.encode(res)) == res
    assert _code(p.encode, _command(kind="unknown")) == "UNKNOWN_KIND"
    assert _code(p.encode, _result(kind="rm -rf")) == "UNKNOWN_KIND"


def test_deeply_nested_body_is_bad_json_not_a_crash():
    body = "[" * 100_000 + "]" * 100_000
    assert _code(p.decode_command, body) == "BAD_JSON"
