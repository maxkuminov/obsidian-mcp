"""A malformed MCP message never puts its content in the log.

The SDK's session loop reports it through the root logger, with the pydantic
error (which quotes the input) at WARNING and the whole message at DEBUG.
"""
from __future__ import annotations

import json
import logging

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage, JSONRPCRequest, JSONRPCResponse

from src import logging_setup
from src.logging_setup import SdkPayloadFilter, StructuredFormatter

CANARY = "note-text-that-must-not-be-logged"


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.setFormatter(StructuredFormatter("json"))
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(self.format(record))


@pytest.fixture()
def capture():
    """`configure_logging` at DEBUG, with the root logger restored afterwards."""
    root = logging.getLogger()
    handlers, filters, level = list(root.handlers), list(root.filters), root.level
    root.handlers = []
    handler = _Capture()
    try:
        assert logging_setup.configure_logging(level="DEBUG", fmt="json") is not None
        root.addHandler(handler)
        yield handler
    finally:
        root.handlers, root.filters = handlers, filters
        root.setLevel(level)


def _send_malformed_tool_call() -> None:
    async def main():
        server = Server("probe")
        async with create_client_server_memory_streams() as (client, served):
            async with anyio.create_task_group() as tg:
                tg.start_soon(lambda: server.run(
                    *served, server.create_initialization_options(), stateless=True))
                await client[1].send(SessionMessage(JSONRPCMessage(JSONRPCRequest(
                    jsonrpc="2.0", id=1, method="tools/call",
                    params={"name": "create_note", "arguments": CANARY},
                ))))
                with anyio.fail_after(10):
                    answer = await client[0].receive()
                assert answer.message.root.error.message == "Invalid request parameters"
                tg.cancel_scope.cancel()

    anyio.run(main)


def test_a_malformed_tool_call_is_logged_without_its_content(capture):
    _send_malformed_tool_call()
    assert CANARY not in "\n".join(capture.lines)
    out = "\n".join(line for line in capture.lines if json.loads(line)["logger"] == "root")
    assert out.count(SdkPayloadFilter.WITHHELD) == 2  # the WARNING and the DEBUG line
    assert out.count("(session.py:") == 2 and out.count(", ValidationError)") == 2


def test_the_probe_reaches_the_sdk_lines_the_filter_is_for(capture):
    """Guard the guard: without the filter the same call does leak."""
    root = logging.getLogger()
    root.filters = [f for f in root.filters if not isinstance(f, SdkPayloadFilter)]
    _send_malformed_tool_call()
    assert CANARY in "\n".join(capture.lines)


def _record(path: str, name: str = "root") -> logging.LogRecord:
    try:
        raise ValueError(CANARY)
    except ValueError as exc:
        info = (type(exc), exc, exc.__traceback__)
    return logging.LogRecord(name, logging.ERROR, path, 1, "failed: %s", (CANARY,), info)


def test_an_sdk_exception_keeps_only_its_class():
    record = _record("/usr/lib/python3.12/site-packages/mcp/shared/session.py")
    assert SdkPayloadFilter().filter(record)
    line = StructuredFormatter("json").format(record)
    assert CANARY not in line and "(session.py:1, ValueError)" in line and record.levelno == logging.ERROR


@pytest.mark.parametrize("path, name", [
    ("/app/src/mcp_server/tools.py", "root"),
    ("/usr/lib/python3.12/site-packages/mcp/server/streamable_http.py", "mcp.server"),
])
def test_other_records_are_left_alone(path, name):
    record = _record(path, name)
    assert SdkPayloadFilter().filter(record)
    assert record.getMessage() == f"failed: {CANARY}" and record.exc_info


def test_a_python_warning_keeps_its_class():
    record = logging.LogRecord(
        "mcp.server.lowlevel.server", logging.INFO, "/x/mcp/server/lowlevel/server.py", 7,
        "Warning: %s: %s", ("RuntimeWarning", CANARY), None)
    assert SdkPayloadFilter().filter(record)
    assert record.getMessage() == f"{SdkPayloadFilter.WITHHELD} (server.py:7, RuntimeWarning)"


def test_a_message_that_is_not_a_string_is_withheld():
    record = logging.LogRecord(
        "mcp.server.lowlevel.server", logging.ERROR, "/x/mcp/server/lowlevel/server.py", 7,
        {"note": CANARY}, None, None)
    assert SdkPayloadFilter().filter(record)
    assert CANARY not in record.getMessage()


def test_configuring_twice_installs_one_filter(capture):
    logging_setup.configure_logging(level="DEBUG", fmt="json")
    assert sum(isinstance(f, SdkPayloadFilter) for f in logging.getLogger().filters) == 1


# ── the SDK's named loggers ─────────────────────────────────────────────────


def _send_to_fastmcp(message) -> None:
    """One message, then a ping whose answer proves the message was handled."""
    async def main():
        server = FastMCP("probe")._mcp_server
        async with create_client_server_memory_streams() as (client, served):
            async with anyio.create_task_group() as tg:
                tg.start_soon(lambda: server.run(
                    *served, server.create_initialization_options(), stateless=True))
                for item in (message, JSONRPCRequest(jsonrpc="2.0", id=99, method="ping")):
                    await client[1].send(SessionMessage(JSONRPCMessage(item)))
                with anyio.fail_after(10):
                    while (await client[0].receive()).message.root.model_dump().get("id") != 99:
                        pass
                tg.cancel_scope.cancel()

    anyio.run(main)


@pytest.mark.parametrize("filtered", [True, False])
@pytest.mark.parametrize("message, logger, level", [
    (JSONRPCResponse(jsonrpc="2.0", id="x", result={"note": CANARY}),
     "mcp.server.lowlevel.server", "ERROR"),
    (JSONRPCRequest(jsonrpc="2.0", id=1, method="tools/call",
                    params={"name": CANARY, "arguments": {}}),
     "mcp.server.lowlevel.server", "WARNING"),
    (JSONRPCRequest(jsonrpc="2.0", id=1, method="prompts/get", params={"name": CANARY}),
     "mcp.server.fastmcp.server", "ERROR"),
], ids=["unsolicited-response", "unknown-tool", "unknown-prompt"])
def test_the_named_loggers_do_not_quote_the_caller(
    capture, monkeypatch, message, logger, level, filtered
):
    """`filtered=False` guards the guard: without the filter the line leaks."""
    if not filtered:
        monkeypatch.setattr(logging.getLogger(logger), "filters", [])
    _send_to_fastmcp(message)
    lines = [line for line in map(json.loads, capture.lines)
             if line["logger"] == logger and line["level"] == level]
    assert lines, capture.lines
    assert (CANARY in json.dumps(lines)) is not filtered
    if filtered:
        assert CANARY not in "\n".join(capture.lines)
        assert "Processing request of type PingRequest" in "\n".join(capture.lines)
