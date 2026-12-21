"""Falha do agente consultor: aviso de espera uma vez por conversa, nova tentativa agendada (2 min, 10 min) e, se a
terceira também falhar, transbordo humano 'agent_failure' com mensagem-ponte. Banco, bus, HTC OS e agente são dublês."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from brain.agents import consultant as mod
from brain.agents.consultant import ConsultantAgent
from brain.core import bus, db
from brain.core.agent_base import AgentResult
from brain.core.prompts import fill_agency_placeholders
from brain.settings import escalation_config

LEAD = {"id": "11111111-2222-3333-4444-555555555555", "channel": "whatsapp", "channel_user_id": "5521999990000", "market_code": "BR"}
CONV = {"id": "99999999-8888-7777-6666-555555555555", "status": "ai", "agent_session_id": None, "first_response_ms": 1}
EVENT = {"channel": "whatsapp", "channel_user_id": "5521999990000", "text": "Quero um roteiro para dezembro", "message_id": "wamid.1"}
TRIAGE = {"market_code": "BR", "language": "pt", "intent": "inquiry"}


class Ctx:
    def __init__(self) -> None:
        self.logged: list[tuple[Any, ...]] = []
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.sleeps: list[float] = []
        self.tools: list[tuple[Any, dict[str, Any]]] = []
        self.last_out: str | None = None

    def enviados(self) -> list[str]:
        return [e["text"] for s, e in self.published if s == bus.OUTBOUND]

    def republicados(self) -> list[dict[str, Any]]:
        return [e for s, e in self.published if s == bus.INBOUND]


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch) -> Ctx:
    c = Ctx()

    async def upsert_lead(*a: Any, **k: Any) -> dict[str, Any]:
        return dict(LEAD)

    async def open_conversation(*a: Any, **k: Any) -> dict[str, Any]:
        return dict(CONV)

    async def log_message(conv_id: str, direction: str, author: str, body: str, **k: Any) -> None:
        c.logged.append((direction, author, body))
        if direction == "out":
            c.last_out = body

    async def fetchrow(q: str, *a: Any) -> dict[str, Any] | None:
        if "direction = 'out' ORDER BY created_at DESC LIMIT 1" in q:
            return {"body": c.last_out} if c.last_out else None
        return {"n": 0}

    async def fetch(q: str, *a: Any) -> list[dict[str, Any]]:
        return []

    async def execute(q: str, *a: Any) -> str:
        return "UPDATE 1"

    for name, fn in (("upsert_lead", upsert_lead), ("open_conversation", open_conversation), ("log_message", log_message),
                     ("fetchrow", fetchrow), ("fetch", fetch), ("execute", execute)):
        monkeypatch.setattr(db, name, fn)

    async def publish(stream: str, event: dict[str, Any]) -> str:
        c.published.append((stream, event))
        return "1-0"

    async def schedule_retry(stream: str, event: dict[str, Any], delay_s: float) -> None:
        # a nova tentativa é agendada no bus (durável), não mais numa tarefa em memória com asyncio.sleep
        c.sleeps.append(delay_s)
        c.published.append((stream, event))

    monkeypatch.setattr(bus, "publish", publish)
    monkeypatch.setattr(bus, "schedule_retry", schedule_retry)
    monkeypatch.setattr(mod.htc_os, "ao_trocar", lambda *a, **k: None)

    async def sem_memoria(lead: dict[str, Any]) -> str:   # sem rede mesmo com HTC_OS_URL no .env
        return ""

    monkeypatch.setattr(mod, "memoria_htc_os", sem_memoria)

    real_sleep = asyncio.sleep

    async def sleep(delay: float, *a: Any, **k: Any) -> None:
        c.sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(mod.asyncio, "sleep", sleep)

    async def run(self: Any, *a: Any, **k: Any) -> AgentResult:
        return AgentResult(text="", status="error", error="boom")

    monkeypatch.setattr(ConsultantAgent, "run", run)

    async def call_tool(ferramenta: Any, args: dict[str, Any]) -> dict[str, Any]:
        c.tools.append((ferramenta, args))
        return {"content": [{"type": "text", "text": "{}"}]}

    monkeypatch.setattr(mod, "call_tool", call_tool)
    return c


async def drenar() -> None:
    await asyncio.sleep(0)   # o retry já foi agendado no bus dentro do handle_inbound; nada fica em segundo plano


async def test_primeira_falha_envia_aviso_uma_vez_e_agenda_retry(ctx: Ctx) -> None:
    agent = ConsultantAgent()
    await agent.handle_inbound(dict(EVENT), dict(TRIAGE))
    await drenar()
    aviso = fill_agency_placeholders(mod.WAIT_NOTICE)
    assert ctx.enviados() == [aviso]
    (again,) = ctx.republicados()
    assert again["retry"] == 1 and again["text"] == EVENT["text"] and again["message_id"] == "wamid.1"
    assert 120 in ctx.sleeps

    # cliente manda de novo e o agente falha de novo: o aviso não se repete (já é a última 'out' da conversa)
    await agent.handle_inbound({**EVENT, "message_id": "wamid.2"}, dict(TRIAGE))
    await drenar()
    assert ctx.enviados() == [aviso]
    assert [e["retry"] for e in ctx.republicados()] == [1, 1]


async def test_retry_1_falhando_agenda_retry_2_sem_novo_aviso(ctx: Ctx) -> None:
    agent = ConsultantAgent()
    await agent.handle_inbound({**EVENT, "retry": 1, "system_notes": ["nota"]}, dict(TRIAGE))
    await drenar()
    assert ctx.enviados() == []
    assert not [x for x in ctx.logged if x[0] == "in"]          # retry não registra a mensagem de novo
    (again,) = ctx.republicados()
    assert again["retry"] == 2 and "system_notes" not in again
    assert 600 in ctx.sleeps and 6 not in ctx.sleeps           # sem o debounce de 6 s no retry


async def test_retry_2_falhando_abre_transbordo_agent_failure(ctx: Ctx) -> None:
    agent = ConsultantAgent()
    await agent.handle_inbound({**EVENT, "retry": 2}, dict(TRIAGE))
    await drenar()
    ((ferramenta, args),) = ctx.tools
    assert ferramenta is mod.handoff.escalate_to_human
    assert args["trigger_id"] == "agent_failure" and args["lead_id"] == LEAD["id"] and args["conversation_id"] == CONV["id"]
    assert ctx.republicados() == []
    ponte = next(t for t in escalation_config()["triggers"] if t["id"] == "agent_failure")["ai_reply_before_handoff"].strip()
    assert ctx.enviados() == [ponte]
    assert "—" not in ponte and "–" not in ponte


def test_gatilho_agent_failure_configurado() -> None:
    trig = next(t for t in escalation_config()["triggers"] if t["id"] == "agent_failure")
    assert trig["severity"] == "high" and trig["ai_reply_before_handoff"].strip()


async def test_resposta_meta_nao_vai_ao_cliente_e_travessao_e_polido(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    respostas = iter(["*(sem necessidade de nova resposta — conversa encerrada)*", "Dezembro é ótimo — clima de 25 graus"])

    async def run(self: Any, *a: Any, **k: Any) -> AgentResult:
        return AgentResult(text=next(respostas))

    async def score(self: Any, *a: Any) -> None:
        return None

    monkeypatch.setattr(ConsultantAgent, "run", run)
    monkeypatch.setattr(ConsultantAgent, "_score_lead", score)
    agent = ConsultantAgent()
    await agent.handle_inbound(dict(EVENT), dict(TRIAGE))
    assert ctx.enviados() == []
    await agent.handle_inbound(dict(EVENT), dict(TRIAGE))
    assert ctx.enviados() == ["Dezembro é ótimo, clima de 25 graus"]
