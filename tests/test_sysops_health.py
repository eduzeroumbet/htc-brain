"""SysOps.health_cycle sem LLM nem banco: as ferramentas são objetos SdkMcpTool-like (função em .handler, não chamáveis)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import pytest

from brain.agents.sysops import SysOpsAgent
from brain.core import bus
from brain.tools import ok
from brain.tools import sysops as sysops_tools


@dataclass
class SdkMcpToolLike:
    name: str
    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


async def test_health_cycle_com_ferramentas_sdk_mcp_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    chamadas: list[tuple[str, dict[str, Any]]] = []

    def ferramenta(nome: str, resposta: Any) -> SdkMcpToolLike:
        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            chamadas.append((nome, args))
            return ok(resposta)
        return SdkMcpToolLike(nome, handler)

    monkeypatch.setattr(sysops_tools, "health_check", ferramenta("health_check", {"problems": [
        {"component": "redis", "status": "down", "value": 0, "detail": "timeout"}]}))
    monkeypatch.setattr(sysops_tools, "open_incident", ferramenta("open_incident", {"id": "i1"}))
    monkeypatch.setattr(sysops_tools, "open_incidents", ferramenta("open_incidents", [
        {"id": "i0", "component": "disk"}, {"id": "i1", "component": "redis"}]))
    monkeypatch.setattr(sysops_tools, "resolve_incident", ferramenta("resolve_incident", {"ok": True}))
    publicados: list[tuple[str, dict[str, Any]]] = []

    async def publish(stream: str, event: dict[str, Any]) -> str:
        publicados.append((stream, event))
        return "1-0"

    monkeypatch.setattr(bus, "publish", publish)

    out = await SysOpsAgent().health_cycle()
    assert out == "problemas=['redis']"
    assert [n for n, _ in chamadas] == ["health_check", "open_incident", "open_incidents", "resolve_incident"]
    assert chamadas[1][1]["severity"] == "sev1" and chamadas[3][1]["incident_id"] == "i0"
    assert publicados == [(bus.TASKS, {"agent": "sysops", "task": "diagnose"})]
