"""BaseAgent._run_sdk: a narração que o modelo escreve antes de chamar ferramenta ("I'll skip the travel_dates
field...") é interna e não pode ir ao cliente; res.text fica só com o texto depois da última chamada de ferramenta.
Mensagens do SDK, `query` e opções são dublês."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from brain.core import agent_base as mod
from brain.core.agent_base import BaseAgent


@dataclass
class FakeTextBlock:
    text: str


@dataclass
class FakeToolUseBlock:
    name: str
    id: str = "tu_1"
    input: dict[str, Any] = field(default_factory=dict)


@dataclass
class FakeAssistantMessage:
    content: list[Any]


@dataclass
class FakeResultMessage:
    total_cost_usd: float = 0.02
    session_id: str = "sess-1"
    usage: dict[str, Any] = field(default_factory=lambda: {"input_tokens": 10, "output_tokens": 5})
    is_error: bool = False
    result: str = ""


class FakeOptions:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


class NoToolsAgent(BaseAgent):
    name = "echo"


NARRACAO = "I'll skip the travel_dates field for now (format issue) and save the rest."
FINAL = "تم حفظ بياناتك، شكراً لك!"


def _patch_sdk(monkeypatch: pytest.MonkeyPatch, msgs: list[Any]) -> None:
    async def fake_query(prompt: str, options: Any):
        for m in msgs:
            yield m

    monkeypatch.setattr(mod, "AssistantMessage", FakeAssistantMessage, raising=False)
    monkeypatch.setattr(mod, "ResultMessage", FakeResultMessage, raising=False)
    monkeypatch.setattr(mod, "TextBlock", FakeTextBlock, raising=False)
    monkeypatch.setattr(mod, "ToolUseBlock", FakeToolUseBlock, raising=False)
    monkeypatch.setattr(mod, "ClaudeAgentOptions", FakeOptions, raising=False)
    monkeypatch.setattr(mod, "HookMatcher", None)
    monkeypatch.setattr(mod, "query", fake_query, raising=False)


def test_narracao_antes_da_ferramenta_nao_vai_ao_cliente(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch, [
        FakeAssistantMessage([FakeTextBlock(NARRACAO), FakeToolUseBlock("mcp__crm__save_lead")]),
        FakeAssistantMessage([FakeTextBlock(FINAL)]),
        FakeResultMessage(),
    ])
    res = asyncio.run(NoToolsAgent()._run_sdk("oi", "sys", "modelo-teste", None))
    assert res.text == FINAL
    assert res.tool_calls == ["mcp__crm__save_lead"]
    assert res.session_id == "sess-1"


def test_sem_texto_depois_da_ultima_ferramenta_fica_vazio(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch, [
        FakeAssistantMessage([FakeTextBlock(NARRACAO), FakeToolUseBlock("mcp__crm__save_lead")]),
        FakeResultMessage(),
    ])
    res = asyncio.run(NoToolsAgent()._run_sdk("oi", "sys", "modelo-teste", None))
    assert res.text == ""


def test_sem_ferramenta_mantem_todo_o_texto(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_sdk(monkeypatch, [
        FakeAssistantMessage([FakeTextBlock("Olá!")]),
        FakeAssistantMessage([FakeTextBlock("Como posso ajudar?")]),
        FakeResultMessage(),
    ])
    res = asyncio.run(NoToolsAgent()._run_sdk("oi", "sys", "modelo-teste", None))
    assert res.text == "Olá!\nComo posso ajudar?"
