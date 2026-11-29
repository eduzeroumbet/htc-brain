"""Mercado pelo DDI do WhatsApp e palpite de idioma do roteador (brain/agents/escalation_router.py), sem rede nem banco."""
from __future__ import annotations

from typing import Any

import pytest

from brain.agents import escalation_router
from brain.agents.escalation_router import EscalationRouterAgent, market_from_phone
from brain.core import db


@pytest.mark.parametrize("numero, mercado", [
    ("5521999990000", "BR"),
    ("971501234567", "SA"),
    ("966501234567", "SA"),
    ("447700900000", "GB"),
    ("12025550100", "US"),
    ("79161234567", "RU"),
    ("4915112345678", "DE"),
    ("919812345678", "IN"),
    ("+5511955026224", "BR"),
    ("8613800138000", None),     # China: fora dos mercados
    ("", None),
    (None, None),
])
def test_market_from_phone(numero: str | None, mercado: str | None) -> None:
    assert market_from_phone(numero) == mercado


@pytest.mark.parametrize("texto, idioma", [
    ("Olá, quero um roteiro de viagem para Dubai", "pt"),
    ("bom dia, voce tem pacote para dezembro?", "pt"),
    ("Hallo, ich möchte eine Reise nach Dubai", "de"),
    ("Hi, I'd like a quote for Dubai", "en"),
])
def test_guess_language(texto: str, idioma: str) -> None:
    assert EscalationRouterAgent._guess_language(texto) == idioma


# ───────────────────────── triagem ─────────────────────────

def _router(monkeypatch: pytest.MonkeyPatch, sql: list[tuple[str, tuple[Any, ...]]]) -> EscalationRouterAgent:
    async def jev_off(*a: Any, **k: Any) -> None:
        return None

    async def haiku(self: Any, text: str, channel: str, known_market: str | None) -> dict[str, Any]:
        return {"market_code": "GB", "intent": "inquiry", "confidence": 0.9, "urgency": 0.3, "sentiment": 0.0, "p_emergency": 0.0,
                "p_human": 0.0, "p_severe": 0.0, "p_compliance": 0.0, "p_injection": 0.0, "p_vip": 0.0, "p_dsar": 0.0,
                "language": "en", "engine": "haiku"}

    async def execute(q: str, *args: Any) -> str:
        sql.append((q, args))
        return "UPDATE 1"

    monkeypatch.setattr(escalation_router.jev, "triage", jev_off)
    monkeypatch.setattr(EscalationRouterAgent, "_haiku", haiku)
    monkeypatch.setattr(db, "execute", execute)
    return EscalationRouterAgent.__new__(EscalationRouterAgent)


async def test_triagem_usa_ddi_antes_do_idioma(monkeypatch: pytest.MonkeyPatch) -> None:
    sql: list[tuple[str, tuple[Any, ...]]] = []
    router = _router(monkeypatch, sql)
    out = await router.triage({"channel": "whatsapp", "channel_user_id": "5521999990000", "text": "Hi, prices for Dubai?"}, None)
    assert out["market_code"] == "BR" and sql == []


async def test_triagem_corrige_mercado_do_lead_pelo_ddi(monkeypatch: pytest.MonkeyPatch) -> None:
    sql: list[tuple[str, tuple[Any, ...]]] = []
    router = _router(monkeypatch, sql)
    lead = {"id": "11111111-2222-3333-4444-555555555555", "market_code": "GB", "language": "en"}
    out = await router.triage({"channel": "whatsapp", "channel_user_id": "5521999990000", "text": "Hi"}, lead)
    assert out["market_code"] == "BR"
    ((q, args),) = sql
    assert "UPDATE leads SET market_code" in q and args == (lead["id"], "BR")


async def test_triagem_nao_mexe_no_lead_com_ddi_desconhecido_ou_fora_do_whatsapp(monkeypatch: pytest.MonkeyPatch) -> None:
    sql: list[tuple[str, tuple[Any, ...]]] = []
    router = _router(monkeypatch, sql)
    lead = {"id": "11111111-2222-3333-4444-555555555555", "market_code": "GB", "language": "en"}
    out = await router.triage({"channel": "whatsapp", "channel_user_id": "8613800138000", "text": "Hi"}, lead)
    assert out["market_code"] == "GB"
    out = await router.triage({"channel": "telegram", "channel_user_id": "5521999990000", "text": "Hi"}, lead)
    assert out["market_code"] == "GB" and sql == []
