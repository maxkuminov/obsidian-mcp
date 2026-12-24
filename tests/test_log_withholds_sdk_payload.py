"""A malformed MCP message never puts its content in the log.

The SDK's session loop reports it through the root logger, with the pydantic
error (which quotes the input) at WARNING and the whole message at DEBUG.
"""
from __future__ import annotations

import logging

import anyio
import pytest
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_client_server_memory_streams
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage, JSONRPCRequest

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
    out = "\n".join(capture.lines)
    assert CANARY not in out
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


def test_configuring_twice_installs_one_filter(capture):
    logging_setup.configure_logging(level="DEBUG", fmt="json")
    assert sum(isinstance(f, SdkPayloadFilter) for f in logging.getLogger().filters) == 1
