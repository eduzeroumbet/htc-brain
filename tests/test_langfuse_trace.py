"""Rastreio Langfuse no BaseAgent.run: o SDK v3+/v5 não tem mais `trace()`; a execução abre uma observação com
start_observation, atualiza com a saída, encerra e faz flush — sem desligar o rastreio. Cliente Langfuse, banco e
agente são dublês."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from brain.core import agent_base as mod
from brain.core import db
from brain.core.agent_base import AgentResult, BaseAgent


class FakeObservation:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.trace_id = "trace-abc"
        self.updates: list[dict[str, Any]] = []
        self.ended = False

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)

    def end(self) -> None:
        self.ended = True


class FakeLangfuseV5:
    """Só start_observation/flush, como o cliente do langfuse 5.x (sem `trace`)."""

    def __init__(self) -> None:
        self.observations: list[FakeObservation] = []
        self.flushed = 0

    def start_observation(self, **kwargs: Any) -> FakeObservation:
        obs = FakeObservation(**kwargs)
        self.observations.append(obs)
        return obs

    def flush(self) -> None:
        self.flushed += 1


class EchoAgent(BaseAgent):
    name = "echo"

    def system_prompt(self, market_code: str | None, **ctx: Any) -> str:
        return "sys"

    async def _is_paused(self) -> str | None:
        return None

    async def _check_budget(self) -> str:
        return "modelo-teste"

    async def _run_text_only(self, prompt: str, system: str, model: str) -> AgentResult:
        return AgentResult(text="resposta " + "x" * 3000, cost_usd=0.01, tool_calls=["mcp__a__b"])


def test_run_cria_atualiza_e_encerra_observacao(monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[dict[str, Any]] = []

    async def log_agent_run(**kwargs: Any) -> None:
        runs.append(kwargs)

    monkeypatch.setattr(db, "log_agent_run", log_agent_run)
    monkeypatch.setattr(mod, "SDK_AVAILABLE", False)

    agent = EchoAgent()
    lf = FakeLangfuseV5()
    agent._langfuse = lf

    prompt = "Quero um roteiro " + "y" * 3000
    result = asyncio.run(agent.run(prompt, market_code="BR", trigger="whatsapp"))

    assert result.status == "ok"
    assert agent._langfuse is lf, "o rastreio não pode ser desligado"
    assert len(lf.observations) == 1
    obs = lf.observations[0]
    assert obs.kwargs["name"] == "echo"
    assert obs.kwargs["as_type"] == "span"
    assert obs.kwargs["metadata"] == {"market": "BR", "trigger": "whatsapp", "model": "modelo-teste"}
    assert obs.kwargs["input"] == prompt[:2000]
    assert obs.updates == [{"output": result.text[:2000], "metadata": {"cost_usd": 0.01, "tools": ["mcp__a__b"]}}]
    assert obs.ended
    assert lf.flushed == 1
    assert runs[0]["langfuse_trace_id"] == "trace-abc"
