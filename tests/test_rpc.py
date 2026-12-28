"""JSON-RPC dispatcher (plan Task 8): the plan's tests verbatim, then the failure modes of the spec."""

import asyncio
import json
import logging
from datetime import datetime

import pytest
from pydantic import BaseModel, ConfigDict, Field, model_validator

from assistantd.rpc import (
    APP_ERR_NOT_FOUND,
    JSONRPC_INTERNAL_ERROR,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    RpcDispatcher,
    RpcError,
)


# --- tests from the plan ---------------------------------------------------


async def test_dispatcher_roundtrip_and_errors():
    d = RpcDispatcher()
    async def add(p): return p["a"] + p["b"]
    d.register("add", add)
    ok = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":1,"method":"add","params":{"a":1,"b":2}}'))
    assert ok == {"jsonrpc": "2.0", "id": 1, "result": 3}
    pe = json.loads(await d.handle_line("not json"))
    assert pe["error"]["code"] == -32700 and pe["id"] is None
    ir = json.loads(await d.handle_line('{"id":2,"method":"add"}'))
    assert ir["error"]["code"] == JSONRPC_INVALID_REQUEST
    nf = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":3,"method":"nope","params":{}}'))
    assert nf["error"]["code"] == JSONRPC_METHOD_NOT_FOUND


async def test_rpc_error_and_internal_error_do_not_leak():
    d = RpcDispatcher()
    def bad(p): raise RuntimeError("secret detail")
    def known(p): raise RpcError(-32001, "not found")
    d.register("bad", bad); d.register("known", known)
    r = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":1,"method":"bad","params":{}}'))
    assert r["error"] == {"code": JSONRPC_INTERNAL_ERROR, "message": "Internal error"}
    r2 = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":2,"method":"known","params":{}}'))
    assert r2["error"] == {"code": -32001, "message": "not found"}


# --- what counts as a request ----------------------------------------------


def request(**members):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "echo", "params": {}, **members})


@pytest.mark.parametrize("raw, expected_id", [
    (request(jsonrpc="1.0"), 1),
    ('{"id":1,"method":"echo"}', 1),                          # no jsonrpc at all
    (request(method=5), 1),                                   # the method is not a string
    (request(params=[1]), 1),                                 # the params are not an object
    (request(params="x"), 1),
    ('{"jsonrpc":"2.0","method":"echo"}', None),              # a notification, which has no answer
    (request(id=[1]), None),                                  # an object or a list is no id
    (request(id={"a": 1}), None),
    (request(id=True), None),                                 # a bool is not a JSON number
    ("[{}]", None),                                           # a batch is not a request
    ("null", None), ('"text"', None), ("5", None),
])
async def test_what_is_not_a_request_is_answered_as_invalid_with_the_id_it_managed_to_have(raw, expected_id):
    answer = json.loads(await RpcDispatcher().handle_line(raw))
    assert answer == {"jsonrpc": "2.0", "id": expected_id,
                      "error": {"code": JSONRPC_INVALID_REQUEST, "message": "Invalid Request"}}


async def test_a_null_id_is_an_id_so_that_request_stands():
    answer = json.loads(await RpcDispatcher().handle_line(request(id=None)))
    assert answer == {"jsonrpc": "2.0", "id": None,
                      "error": {"code": JSONRPC_METHOD_NOT_FOUND, "message": "Method not found"}}


@pytest.mark.parametrize("raw", ["", "{", '{"jsonrpc":', "[1,]", b"\xff", "[" * 100_000 + "]" * 100_000])
async def test_what_is_not_json_is_a_parse_error_and_has_no_id(raw):
    # The last one nests deeper than the parser is allowed to recurse: an error of the input, not a crash.
    answer = json.loads(await RpcDispatcher().handle_line(raw))
    assert answer == {"jsonrpc": "2.0", "id": None, "error": {"code": JSONRPC_PARSE_ERROR, "message": "Parse error"}}


async def test_the_id_comes_back_as_it_was_sent_and_the_line_is_plain_utf8():
    d = RpcDispatcher()
    d.register("echo", lambda p: p)
    value = "первая строка\nвторая строка"
    for sent in (0, -7, 1.5, "abc", None):
        line = await d.handle_line(request(id=sent, params={"k": value}))
        assert json.loads(line) == {"jsonrpc": "2.0", "id": sent, "result": {"k": value}}
        assert b"\n" not in line and rb"\n" in line     # the newline of the value is escaped: it is still one line
        assert "строка".encode() in line                # and Cyrillic is not escaped into \u


async def test_without_params_the_handler_sees_an_empty_object():
    seen = []
    d = RpcDispatcher()
    d.register("echo", lambda p: seen.append(p) or "ok")
    assert json.loads(await d.handle_line('{"jsonrpc":"2.0","id":1,"method":"echo"}'))["result"] == "ok"
    assert seen == [{}]


# --- handlers and their errors ---------------------------------------------


async def test_a_handler_may_be_sync_or_async_and_an_unknown_method_is_named_so():
    d = RpcDispatcher()
    async def later(p):
        await asyncio.sleep(0)
        return "later"
    d.register("later", later)
    d.register("now", lambda p: "now")
    assert await d.dispatch("later", {}) == "later"
    assert await d.dispatch("now", {}) == "now"
    with pytest.raises(RpcError) as exc:
        await d.dispatch("never", {})
    assert (exc.value.code, exc.value.message, exc.value.data) == (JSONRPC_METHOD_NOT_FOUND, "Method not found", None)


async def test_a_method_cannot_be_registered_twice():
    d = RpcDispatcher()
    d.register("m", lambda p: 1)
    with pytest.raises(ValueError, match="already registered"):
        d.register("m", lambda p: 2)
    assert await d.dispatch("m", {}) == 1            # the first one stays


async def test_an_rpc_error_passes_its_code_message_and_data():
    d = RpcDispatcher()
    def gone(p): raise RpcError(APP_ERR_NOT_FOUND, "reminder 5 does not exist", {"id": 5})
    d.register("gone", gone)
    answer = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":"c","method":"gone"}'))
    assert answer == {"jsonrpc": "2.0", "id": "c",
                      "error": {"code": APP_ERR_NOT_FOUND, "message": "reminder 5 does not exist", "data": {"id": 5}}}


async def test_a_validation_error_names_the_fields_and_rules_but_never_the_values():
    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")
        minutes: int
    d = RpcDispatcher()
    d.register("snooze", lambda p: Params.model_validate(p))
    raw = '{"jsonrpc":"2.0","id":1,"method":"snooze","params":{"minutes":"hunter2","extra":1}}'
    answer = json.loads(await d.handle_line(raw))
    assert answer["error"]["code"] == JSONRPC_INVALID_PARAMS
    minutes_rule, extra_rule = answer["error"]["message"].split("; ")
    assert minutes_rule.startswith("minutes: ") and extra_rule == "extra: Extra inputs are not permitted"
    assert "hunter2" not in answer["error"]["message"]


async def test_a_rule_of_the_model_itself_is_said_as_it_is():
    class Params(BaseModel):
        model_config = ConfigDict(extra="forbid")
        at: str | None = None
        in_: str | None = Field(default=None, alias="in")

        @model_validator(mode="after")
        def one_way_to_say_when(self) -> "Params":
            if (self.at is None) == (self.in_ is None):
                raise ValueError("exactly one of 'at' or 'in' is needed")
            return self

    d = RpcDispatcher()
    d.register("add", lambda p: Params.model_validate(p))
    for params in ({"at": "tomorrow", "in": "5m"}, {}):
        answer = json.loads(await d.handle_line(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "add", "params": params})))
        assert answer["error"]["message"] == "exactly one of 'at' or 'in' is needed"


async def test_any_other_exception_is_an_internal_error_and_the_log_names_the_method_not_the_detail(caplog):
    d = RpcDispatcher()
    def broken(p): raise KeyError("secret detail")
    async def broken_async(p): raise OSError("secret detail")
    d.register("broken", broken)
    d.register("broken_async", broken_async)
    with caplog.at_level(logging.ERROR, logger="assistantd.rpc"):
        for method in ("broken", "broken_async"):
            raw = json.dumps({"jsonrpc": "2.0", "id": 9, "method": method, "params": {}})
            answer = json.loads(await d.handle_line(raw))
            assert answer == {"jsonrpc": "2.0", "id": 9,
                              "error": {"code": JSONRPC_INTERNAL_ERROR, "message": "Internal error"}}
    assert [record.getMessage() for record in caplog.records] == [
        "rpc method broken failed", "rpc method broken_async failed"]


@pytest.mark.parametrize("result", [datetime(2026, 1, 1), float("nan"), object()])
async def test_a_result_that_is_not_json_is_an_internal_error_too(caplog, result):
    d = RpcDispatcher()
    d.register("when", lambda p: result)
    with caplog.at_level(logging.ERROR, logger="assistantd.rpc"):
        answer = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":1,"method":"when"}'))
    assert answer["error"] == {"code": JSONRPC_INTERNAL_ERROR, "message": "Internal error"}
    assert "returned a value that is not JSON" in caplog.text


async def test_rpc_depth_limit_is_independent_of_json_implementation():
    from assistantd.rpc import MAX_JSON_DEPTH

    d = RpcDispatcher()
    received = []
    d.register("echo", lambda params: received.append(params) or "ok")
    nested = "[" * MAX_JSON_DEPTH + "0" + "]" * MAX_JSON_DEPTH
    raw = '{"jsonrpc":"2.0","id":1,"method":"echo","params":{"nested":' + nested + '}}'
    answer = json.loads(await d.handle_line(raw.encode()))
    assert answer["error"]["code"] == JSONRPC_PARSE_ERROR and received == []
    # Brackets and escaped quotes inside text do not consume nesting depth.
    ordinary = '[' * 1000 + '\\"' + '}' * 1000
    result = json.loads(await d.handle_line(request(params={"text": ordinary}).encode()))
    assert result["result"] == "ok" and received == [{"text": ordinary}]
