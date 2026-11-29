"""brain.tools.call_tool: chama ferramenta @tool fora do SDK, seja função (SDK antigo/stub) ou SdkMcpTool (função em .handler)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from brain.tools import call_tool, ok


async def eco(args: dict[str, Any]) -> dict[str, Any]:
    return ok({"recebi": args})


@dataclass
class SdkMcpToolLike:
    """Como o SdkMcpTool do claude_agent_sdk novo: não é chamável; a função fica em .handler."""
    name: str
    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


async def test_call_tool_com_funcao_comum() -> None:
    out = await call_tool(eco, {"a": 1})
    assert out["content"][0]["text"] == '{"recebi": {"a": 1}}'


async def test_call_tool_com_objeto_handler() -> None:
    ferramenta = SdkMcpToolLike("eco", eco)
    assert not callable(ferramenta)
    out = await call_tool(ferramenta, {"b": 2})
    assert out["content"][0]["text"] == '{"recebi": {"b": 2}}'
