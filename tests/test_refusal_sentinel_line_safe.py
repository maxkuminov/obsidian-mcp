"""The sentinel line and `read_note`'s JSON text block are line-safe (#442 part A).

`json.dumps(..., ensure_ascii=False)` and `pydantic_core.to_json` leave
U+0085, U+2028, U+2029, DEL, the rest of C1 and surrogates raw. A path that
holds one, which a canonical path through a symlinked folder can do without
the caller ever typing it, could split the one machine-readable line or push a
forged line after it. The change (`openspec/changes/refusal-sentinel-line-safe/`)
escapes exactly that set inside JSON text, keeping every decoded value and every
ordinary byte.

What is pinned here:

  * the serializer: escape set, decode equality on the stated domain, byte
    identity for ordinary payloads (a seeded generator, not hypothesis);
  * the sentinel: canonical paths, `task_move_incomplete` with both paths and
    field order, `move_note`'s self-rewrite `concurrent_write`, idempotence;
  * the JSON text block, through a real MCP client session: title, content,
    the real `not_found` refusal, `response_size`, ordinary byte identity, the
    string-tool negative control, the hook's invocation, the direct
    `call_tool` pair, and the installed set;
  * installation independent of `MCP_REJECT_UNKNOWN_ARGUMENTS` (subprocess).

Offline: a `tmp_path` vault, `_log_usage` captured, no DB.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pydantic_core
import pytest

import _scoped_tools_harness as h
import src.mcp_server.server as server
import src.mcp_server.tools as tools
from src.mcp_server.auth import current_permission
from src.mcp_server.read_result import ReadNoteResult
from src.mcp_server.server import LINE_SAFE_JSON_TEXT_TOOLS, LineSafeJsonTextMetadata, mcp
from src.services import refusals
from src.services import vault as vault_service

ROOT = Path(__file__).resolve().parent.parent
SEPARATORS = ("\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
ESCAPED = set(chr(c) for c in range(0x7F, 0xA0)) | {"\u2028", "\u2029"}


def _old_sentinel(refusal: refusals.Refusal) -> str:
    """The pre-change rendering, as the byte-identity oracle."""
    return f"{refusals.SENTINEL} " + json.dumps(
        refusal.as_payload(), ensure_ascii=False, separators=(",", ":")
    )


def _sentinel_json(line: str) -> dict:
    assert line.startswith(refusals.SENTINEL + " ")
    return json.loads(line[len(refusals.SENTINEL) + 1:])


# ══════════════════════════════════════════════════════════════════════════
# 1. The serializer
# ══════════════════════════════════════════════════════════════════════════


def _draw(rng: random.Random) -> str:
    """A string in the decode-equality domain: Unicode scalars, the escape set,
    quotes and backslashes, and isolated surrogates (U+DC80–U+DCFF, which a
    `surrogateescape` decode produces; never a high-low pair)."""
    pools = [
        lambda: chr(rng.randrange(0x20, 0x7F)),
        lambda: chr(rng.randrange(0x00, 0x20)),
        lambda: chr(rng.randrange(0x7F, 0xA0)),
        lambda: rng.choice("\u2028\u2029\"\\é中😀\u00a0\u3000"),
        lambda: chr(rng.randrange(0xDC80, 0xDD00)),
        lambda: chr(rng.choice([rng.randrange(0xA0, 0xD800), rng.randrange(0xE000, 0x110000)])),
    ]
    return "".join(rng.choice(pools)() for _ in range(rng.randrange(0, 24)))


def test_line_safe_json_round_trips_and_has_no_line_break_over_the_domain():
    rng = random.Random(442)
    for _ in range(4000):
        value = {"path": _draw(rng), "n": 1}
        text = refusals.line_safe_json(value, separators=(",", ":"))
        assert json.loads(text) == value
        assert len(text.splitlines()) == 1
        assert not ESCAPED & set(text)
        assert not any(0xD800 <= ord(c) <= 0xDFFF for c in text)
        text.encode("utf-8")  # never raises
        plain = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if not any(c in ESCAPED or 0xD800 <= ord(c) <= 0xDFFF for c in value["path"]):
            assert text == plain


def test_each_member_of_the_set_is_spelled_lowercase_u_escape():
    for cp in [*range(0x7F, 0xA0), 0x2028, 0x2029, 0xDCFF]:
        text = refusals.line_safe_json({"p": f"a{chr(cp)}b"})
        assert f"\\u{cp:04x}" in text, hex(cp)


def test_line_safe_text_is_the_identity_without_the_set():
    raw = pydantic_core.to_json({"t": "Plan é 中 😀 \t\n x"}, indent=2).decode()
    assert refusals.line_safe_text(raw) == raw


# ══════════════════════════════════════════════════════════════════════════
# 2. The sentinel line
# ══════════════════════════════════════════════════════════════════════════


CANONICAL = "dir\u2028- forged\u2028end/A.md"


def test_a_canonical_path_with_a_line_separator_stays_on_the_sentinel_line():
    refusal = refusals.Refusal(code="task_not_found", path=CANONICAL, nothing_written=True)
    text = refusals.render("prose naming nothing", refusal)
    line = refusals.sentinel_line(refusal)
    assert line.count("\\u2028") == 2 and "\u2028" not in line
    assert _sentinel_json(line)["path"] == CANONICAL
    lines = text.splitlines()
    assert "- forged" not in lines
    assert lines[-1] == line == text.split("\n")[-1]


def test_an_incomplete_task_move_keeps_both_paths_and_the_field_order():
    refusal = refusals.Refusal(
        code=refusals.TASK_MOVE_INCOMPLETE,
        path="src\x85A.md",
        destination_path="dst\x85B.md",
        reason="destination_unverified",
    )
    line = refusals.sentinel_line(refusal)
    assert line.count("\\u0085") == 2 and "\x85" not in line
    decoded = _sentinel_json(line)
    assert decoded["path"] == "src\x85A.md" and decoded["destination_path"] == "dst\x85B.md"
    assert list(decoded) == list(refusal.as_payload())
    assert list(decoded) == list(_sentinel_json(_old_sentinel(refusal)))


def test_del_c1_and_an_isolated_surrogate_in_a_destination_path():
    dest = "x\x7fy\x9bz\udcff.md"
    refusal = refusals.Refusal(
        code=refusals.TASK_MOVE_INCOMPLETE, path="a.md", destination_path=dest,
        reason="destination_unverified",
    )
    line = refusals.sentinel_line(refusal)
    for esc in ("\\u007f", "\\u009b", "\\udcff"):
        assert esc in line
    line.encode("utf-8")
    assert _sentinel_json(line)["destination_path"] == dest


def test_move_note_self_rewrite_conflict_carries_its_destination_as_path():
    dest = "new\u2029folder/B.md"
    outcome = tools._concurrent_write_refusal("Moved A.md → B.md — (conflict)", dest,
                                              nothing_written=None)
    text = str(outcome)
    last = text.splitlines()[-1]
    decoded = _sentinel_json(last)
    assert decoded["code"] == refusals.CONCURRENT_WRITE
    assert decoded["path"] == dest and "\\u2029" in last
    assert "destination_path" not in decoded and "nothing_written" not in decoded


@pytest.mark.parametrize("refusal", [
    refusals.Refusal(code=refusals.RATE_LIMITED, scope="principal", limit=600,
                     limit_unit=refusals.CALLS_PER_MINUTE, retry_after_seconds=1),
    refusals.Refusal(code="not_found"),
    refusals.Refusal(code="task_not_found", path='Notes/é 中 😀 "q" a\\b.md', nothing_written=True),
    refusals.Refusal(code=refusals.TASK_MOVE_INCOMPLETE, path="Inbox/Ünï.md",
                     destination_path="Done/日本.md", reason="io_failure"),
])
def test_an_ordinary_refusal_is_byte_identical(refusal):
    assert refusals.sentinel_line(refusal) == _old_sentinel(refusal)


def test_rendering_is_still_idempotent_with_an_escaped_separator():
    refusal = refusals.Refusal(code="task_not_found", path=CANONICAL, nothing_written=True)
    once = refusals.render("prose", refusal)
    assert refusals.render(once, refusal) == once


# ══════════════════════════════════════════════════════════════════════════
# 3. The JSON text block, through a real MCP client session
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture
def vault_root(tmp_path, monkeypatch):
    monkeypatch.setattr(tools.settings, "vault_path", str(tmp_path))
    monkeypatch.setattr(vault_service.settings, "vault_path", str(tmp_path))
    vault_service.clear_user_vault_cache()
    return tmp_path


@pytest.fixture
def usage(monkeypatch):
    rows: list[dict] = []

    async def capture(tool, params, duration_ms, response_size):
        rows.append({"tool": tool, "params": dict(params), "response_size": response_size})
        return True

    monkeypatch.setattr(tools, "_log_usage", capture)
    return rows


class _Spy(list):
    """Type names of each `convert_result` call; `.returned` holds the objects
    the tool actually returned, captured at the seam (the byte-identity
    oracle serializes those, never a re-validated `structuredContent`)."""

    def __init__(self):
        super().__init__()
        self.returned: list = []


@pytest.fixture
def invocations(monkeypatch):
    spy = _Spy()
    real = LineSafeJsonTextMetadata.convert_result

    def counted(self, result):
        spy.append(type(result).__name__)
        spy.returned.append(result)
        return real(self, result)

    monkeypatch.setattr(LineSafeJsonTextMetadata, "convert_result", counted)
    return spy


async def _call(client, name: str, arguments: dict) -> dict:
    """`h.call_tool`, but the SSE frame is split on `\\n` only: the JSON-RPC
    envelope's `structuredContent` legitimately carries raw U+2028 (transport
    JSON, outside this change), which `str.splitlines` would cut."""
    response = await h.post(
        client, h.READ_KEY, h.rpc("tools/call", {"name": name, "arguments": arguments})
    )
    assert response.status_code == 200, response.text[:300]
    if response.headers.get("content-type", "").startswith("application/json"):
        return response.json()
    for line in response.text.split("\n"):
        if line.startswith("data: "):
            return json.loads(line[len("data: "):])
    raise AssertionError(response.text[:300])


async def _read(vault_root, arguments: dict) -> tuple[str, dict]:
    async with h.running_client(mcp, vault_root) as client:
        message = await _call(client, "read_note", arguments)
    result = message["result"]
    assert len(result["content"]) == 1
    return result["content"][0]["text"], result["structuredContent"]


async def test_a_filename_title_cannot_forge_a_line_in_the_text_block(vault_root, usage, invocations):
    name = "a\x85- forged\x85b.md"
    (vault_root / name).write_text("body\n", encoding="utf-8")
    text, structured = await _read(vault_root, {"path": name})
    assert "\x85" not in text and "\\u0085" in text
    assert "- forged" not in [line.strip() for line in text.splitlines()]
    assert json.loads(text) == structured
    assert structured["title"] == "a\x85- forged\x85b" and structured["path"] == name
    assert invocations == ["ReadNoteResult"]


async def test_content_with_line_separators_keeps_its_value(vault_root, usage, invocations):
    (vault_root / "n.md").write_text("one\u2028two\u2029three\n", encoding="utf-8")
    text, structured = await _read(vault_root, {"path": "n.md"})
    assert "\\u2028" in text and "\\u2029" in text
    assert "\u2028" not in text and "\u2029" not in text
    assert structured["content"] == json.loads(text)["content"] == "one\u2028two\u2029three\n"
    assert invocations


async def test_logged_size_matches_the_text_the_client_receives(vault_root, usage, invocations):
    (vault_root / "n.md").write_text("a\u2028b\u2028c\n", encoding="utf-8")
    text, _ = await _read(vault_root, {"path": "n.md"})
    rows = [r for r in usage if r["tool"] == "read_note"]
    assert len(rows) == 1
    assert rows[0]["response_size"] == len(text)


async def test_a_not_found_refusal_keeps_its_path_prose_and_code_only_sentinel(
    vault_root, usage, invocations
):
    missing = "missing\u2029x.md"
    text, structured = await _read(vault_root, {"path": missing})
    assert "\\u2029" in text and "\u2029" not in text
    decoded = json.loads(text)
    assert decoded == structured
    assert decoded["path"] == missing
    assert "\u2029" in decoded["error"]
    assert decoded["error"].split("\n")[-1] == 'MCP-REFUSAL {"code":"not_found"}'
    # Classification: the same usage row an ordinary missing path produces.
    control_text, _ = await _read(vault_root, {"path": "missing-x.md"})
    rows = [r for r in usage if r["tool"] == "read_note"]
    assert len(rows) == 2
    strip = lambda p: {k: v for k, v in p.items() if k != "path"}  # noqa: E731
    assert strip(rows[0]["params"]) == strip(rows[1]["params"])
    assert rows[0]["params"].get("error") is not None


async def test_an_ordinary_read_is_byte_identical(vault_root, usage, invocations):
    (vault_root / "Ünï 中.md").write_text(
        "---\ntitle: Plan é 😀\ntags: [a]\n---\nbody é 中 😀\r\nline two\n", encoding="utf-8"
    )
    text, structured = await _read(vault_root, {"path": "Ünï 中.md"})
    (returned,) = invocations.returned  # the object the tool returned, at the seam
    assert isinstance(returned, ReadNoteResult)
    assert text == pydantic_core.to_json(returned, fallback=str, indent=2).decode()
    assert invocations == ["ReadNoteResult"]


async def test_a_string_tool_is_untouched(vault_root, usage, invocations):
    folder = vault_root / "a\u2028b"
    folder.mkdir()
    (folder / "f.txt").write_text("x", encoding="utf-8")
    async with h.running_client(mcp, vault_root) as client:
        message = await _call(client, "list_files", {})
    result = message["result"]
    text = result["content"][0]["text"]
    assert "a\u2028b" in text and "\\u2028" not in text
    assert result["structuredContent"]["result"] == text
    assert invocations == []


async def test_a_direct_call_tool_still_returns_the_pair(vault_root, usage, invocations):
    (vault_root / "n.md").write_text("x\u2028y\n", encoding="utf-8")
    token = current_permission.set("read")
    try:
        blocks, structured = await mcp.call_tool("read_note", {"path": "n.md"})
    finally:
        current_permission.reset(token)
    assert len(blocks) == 1 and "\\u2028" in blocks[0].text
    assert json.loads(blocks[0].text) == structured
    ReadNoteResult.model_validate(structured)
    assert invocations == ["ReadNoteResult"]


def test_the_installed_set_is_every_model_valued_json_text_tool():
    model_valued = {
        t.name for t in mcp._tool_manager.list_tools()
        if t.fn_metadata.output_model is not None and not t.fn_metadata.wrap_output
    }
    assert LINE_SAFE_JSON_TEXT_TOOLS == model_valued == {"read_note"}
    for tool in mcp._tool_manager.list_tools():
        is_hooked = isinstance(tool.fn_metadata, LineSafeJsonTextMetadata)
        assert is_hooked == (tool.name in LINE_SAFE_JSON_TEXT_TOOLS), tool.name


def test_installation_keeps_every_metadata_field():
    tool = mcp._tool_manager.get_tool("read_note")
    meta = tool.fn_metadata
    assert meta.output_model is ReadNoteResult and meta.wrap_output is False
    oracle = json.loads((ROOT / "tests/fixtures/tools_list_full_v3.json").read_text("utf-8"))
    entry = next(t for t in oracle["tools"] if t["name"] == "read_note")
    assert meta.output_schema == entry["outputSchema"]
    # Idempotent: a second pass replaces nothing.
    server._install_line_safe_json_text(mcp)
    assert mcp._tool_manager.get_tool("read_note").fn_metadata is meta


_ROLLBACK_SCRIPT = r"""
import asyncio, json, os, sys
from pathlib import Path
import pydantic_core
import _scoped_tools_harness as h
from src.mcp_server import server, tools
from src.mcp_server.read_result import ReadNoteResult
from src.services import vault as vault_service
from src.services import vault_overlap

vault_overlap.publish_synthetic_snapshot()  # as conftest does for every test
assert not tools.settings.mcp_reject_unknown_arguments
tool = server.mcp._tool_manager.get_tool("read_note")
assert isinstance(tool.fn_metadata, server.LineSafeJsonTextMetadata), type(tool.fn_metadata)
assert tool.fn_metadata.arg_model.model_config.get("extra") != "forbid"

calls = []
returned = []
real = server.LineSafeJsonTextMetadata.convert_result
def counted(self, result):
    calls.append(type(result).__name__)
    returned.append(result)
    return real(self, result)
server.LineSafeJsonTextMetadata.convert_result = counted

async def no_usage(*a, **k):
    return True
tools._log_usage = no_usage

vault = Path(os.environ["VAULT_PATH"])
vault_service.clear_user_vault_cache()
name = "a\u0085- forged\u0085b.md"
(vault / name).write_text("body\n", encoding="utf-8")
(vault / "plain é.md").write_text("plain body é\n", encoding="utf-8")

async def call(client, path):
    response = await h.post(client, h.READ_KEY, h.rpc(
        "tools/call", {"name": "read_note", "arguments": {"path": path}}))
    assert response.status_code == 200, response.text[:300]
    if response.headers.get("content-type", "").startswith("application/json"):
        msg = response.json()
    else:
        msg = next(json.loads(l[6:]) for l in response.text.split("\n") if l.startswith("data: "))
    return msg["result"]["content"][0]["text"], msg["result"]["structuredContent"]

async def main():
    async with h.running_client(server.mcp, vault) as client:
        text, structured = await call(client, name)
        assert calls == ["ReadNoteResult"], calls
        assert "\x85" not in text and "\\u0085" in text, text
        assert "- forged" not in [l.strip() for l in text.splitlines()]
        decoded = json.loads(text)
        assert decoded == structured and decoded["path"] == name
        assert decoded["title"] == "a\u0085- forged\u0085b"
        text2, structured2 = await call(client, "plain é.md")
        assert len(calls) == 2
        assert isinstance(returned[1], ReadNoteResult)
        assert text2 == pydantic_core.to_json(returned[1], fallback=str, indent=2).decode()

asyncio.run(main())
print("LINE-SAFE-OK")
"""


def test_the_hook_runs_through_mcp_dispatch_with_unknown_argument_rejection_off(tmp_path):
    """The rollback setting, through the real transport and low-level server in
    a fresh process: the installed hook is invoked, escapes NEL, decodes to the
    original, and leaves an ordinary read byte-identical."""
    vault = tmp_path / "vault"
    vault.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "PYTHONPATH": f"{ROOT}:{ROOT / 'tests'}",
        "DATABASE_URL": "postgresql+asyncpg://test:test@localhost/test",
        "SECRET_KEY": "test",
        "VAULT_PATH": str(vault),
        "EMBEDDING_ALLOW_PLAINTEXT": "true",
        "MCP_REJECT_UNKNOWN_ARGUMENTS": "false",
    }
    result = subprocess.run(
        [sys.executable, "-c", _ROLLBACK_SCRIPT], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "LINE-SAFE-OK" in result.stdout


def test_the_hook_is_installed_with_unknown_argument_rejection_on():
    tool = mcp._tool_manager.get_tool("read_note")
    assert isinstance(tool.fn_metadata, LineSafeJsonTextMetadata)
    if tools.settings.mcp_reject_unknown_arguments:
        assert tool.fn_metadata.arg_model.model_config.get("extra") == "forbid"


# ══════════════════════════════════════════════════════════════════════════
# 4. A task refusal through a symlinked folder, end to end
# ══════════════════════════════════════════════════════════════════════════


def test_a_task_refusal_through_a_symlinked_folder_ends_in_its_sentinel(vault_root):
    """The canonical path is real: `open_mutable` resolves the alias to the
    target folder's name, which the caller never typed, and the task refusal
    built from it ends in a sentinel that decodes to it. (The full tool needs
    the index; the path it would carry is exactly `target.rel`.)"""
    folder = vault_root / "dir\u2028- forged\u2028end"
    folder.mkdir()
    (folder / "A.md").write_text("- [ ] one\n", encoding="utf-8")
    os.symlink(folder.name, vault_root / "alias")
    target = vault_service.open_mutable("alias/A.md")
    try:
        assert target.rel == CANONICAL
    finally:
        target.close()
    text = str(tools._task_refusal("complete_task: no such task.", "task_not_found", target.rel))
    lines = text.splitlines()
    assert lines[-1].startswith("MCP-REFUSAL ") and "\u2028" not in lines[-1]
    assert "- forged" not in lines
    assert _sentinel_json(lines[-1])["path"] == CANONICAL
