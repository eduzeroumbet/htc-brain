"""Mercado reserva INTL (config/markets/INTL.yaml + migração 019): idioma/país fora da lista é atendido em USD, nunca em GBP.
Roteador real com Jev desligado e Haiku dublê; consultor com banco e agente dublês. Sem rede nem banco."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from brain.agents import consultant as consultant_mod
from brain.agents import escalation_router
from brain.agents.consultant import ConsultantAgent
from brain.agents.escalation_router import EscalationRouterAgent
from brain.core import db
from brain.core.agent_base import AgentResult
from brain.core.prompts import render
from brain.settings import active_markets, budgets_config, market, markets_config
from brain.tools import quotes

ROOT = Path(__file__).resolve().parents[1]

FRASES = [
    ("Hola, viajamos a Dubái en mayo y queremos un chófer privado para dos días", "es"),
    ("Bonjour, je cherche une visite guidée privée à Dubaï pour deux personnes", "fr"),
    ("你好，我们两个人想在迪拜包车一天", "zh"),
]


# ───────────────────────── configuração ─────────────────────────

def test_config_intl_existe_em_usd_e_fora_do_marketing() -> None:
    mk = market("INTL")
    assert mk["name"] == "Internacional (fora dos mercados-alvo)"
    assert mk["currency"] == "USD" and mk["display_currency"] == ["USD"] and mk["language"] == "en"
    assert "GBP" not in mk["display_currency"]
    # fora do fan-out de conteúdo/prospecção/SEO (scheduler) e sem verba de mídia paga
    assert "INTL" not in active_markets()
    assert float(budgets_config()["media"]["split_pct"].get("INTL", 0)) == 0
    assert mk["channels"]["ads"] == []


def test_migracao_019_idempotente_com_colunas_reais() -> None:
    sql = (ROOT / "db" / "migrations" / "019_mercado_intl.sql").read_text(encoding="utf-8")
    corpo = "\n".join(linha for linha in sql.splitlines() if not linha.lstrip().startswith("--"))
    # mesmas colunas do INSERT de markets em 001_init.sql
    init = (ROOT / "db" / "migrations" / "001_init.sql").read_text(encoding="utf-8")
    colunas_init = re.search(r"INSERT INTO markets \(([^)]*)\)", init).group(1)  # type: ignore[union-attr]
    assert f"INSERT INTO markets ({colunas_init})" in corpo
    assert "'INTL'" in corpo and "'USD'" in corpo and "ON CONFLICT (code) DO NOTHING" in corpo
    assert re.search(r"'Asia/Dubai',\s*false", corpo)   # active = false, igual ao YAML
    assert (ROOT / "db" / "migrations_down" / "019_mercado_intl.sql").exists()


# ───────────────────────── triagem ─────────────────────────

def _router(monkeypatch: pytest.MonkeyPatch, palpite_mercado: str | None = None) -> EscalationRouterAgent:
    async def jev_off(*a: Any, **k: Any) -> None:
        return None

    async def haiku(self: Any, text: str, channel: str, known_market: str | None) -> dict[str, Any]:
        return {"market_code": palpite_mercado, "intent": "inquiry", "confidence": 0.9, "urgency": 0.3, "sentiment": 0.0,
                "p_emergency": 0.0, "p_human": 0.0, "p_severe": 0.0, "p_compliance": 0.0, "p_injection": 0.0, "p_vip": 0.0,
                "p_dsar": 0.0, "language": None, "engine": "haiku"}

    monkeypatch.setattr(escalation_router.jev, "triage", jev_off)
    monkeypatch.setattr(EscalationRouterAgent, "_haiku", haiku)
    return EscalationRouterAgent.__new__(EscalationRouterAgent)


@pytest.mark.parametrize("texto, idioma", FRASES)
@pytest.mark.parametrize("palpite", [None, "GB", "ES"])   # modelo sem palpite, chutando GB ou um país fora da lista
async def test_triagem_fora_da_lista_vira_intl(monkeypatch: pytest.MonkeyPatch, texto: str, idioma: str, palpite: str | None) -> None:
    router = _router(monkeypatch, palpite)
    out = await router.triage({"channel": "webchat", "channel_user_id": "web-1", "text": texto}, None)
    assert out["language"] == idioma and out["market_code"] == "INTL"
    assert "explicit_request" not in out["triggers"]


async def test_lead_ja_em_intl_continua_intl(monkeypatch: pytest.MonkeyPatch) -> None:
    router = _router(monkeypatch)
    lead = {"id": "11111111-2222-3333-4444-555555555555", "market_code": "INTL", "language": "fr"}
    out = await router.triage({"channel": "webchat", "channel_user_id": "web-1", "text": "Merci, et pour le désert ?"}, lead)
    assert out["market_code"] == "INTL"


# ───────────────────────── consultor ─────────────────────────

@pytest.fixture
def consultor(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    visto: dict[str, Any] = {}

    async def upsert_lead(channel: str, channel_user_id: str, **k: Any) -> dict[str, Any]:
        visto["lead_market"] = k.get("market_code")
        return {"id": "11111111-2222-3333-4444-555555555555", "channel": channel, "channel_user_id": channel_user_id,
                "market_code": k.get("market_code")}

    async def open_conversation(*a: Any, **k: Any) -> dict[str, Any]:
        return {"id": "99999999-8888-7777-6666-555555555555", "status": "ai", "agent_session_id": None}

    async def nada(*a: Any, **k: Any) -> None:
        return None

    async def fetchrow(q: str, *a: Any) -> dict[str, Any]:
        return {"n": 0}

    async def fetch(q: str, *a: Any) -> list[dict[str, Any]]:
        return []

    async def sem_memoria(lead: dict[str, Any]) -> str:
        return ""

    async def sleep(*a: Any, **k: Any) -> None:
        return None

    async def run(self: Any, prompt: str, *, market_code: str | None = None, **k: Any) -> AgentResult:
        # o mesmo caminho do BaseAgent.run: o prompt de sistema é renderizado com a config do mercado
        visto.update(prompt=prompt, market_code=market_code, system=self.system_prompt(market_code))
        return AgentResult(text="(sem resposta)", status="ok")

    for nome, fn in (("upsert_lead", upsert_lead), ("open_conversation", open_conversation), ("log_message", nada),
                     ("fetchrow", fetchrow), ("fetch", fetch), ("execute", nada)):
        monkeypatch.setattr(db, nome, fn)
    monkeypatch.setattr(consultant_mod, "memoria_htc_os", sem_memoria)
    monkeypatch.setattr(consultant_mod.asyncio, "sleep", sleep)
    monkeypatch.setattr(ConsultantAgent, "run", run)
    return visto


@pytest.mark.parametrize("texto, idioma", FRASES)
async def test_consultor_monta_contexto_intl_em_usd(monkeypatch: pytest.MonkeyPatch, consultor: dict[str, Any],
                                                    texto: str, idioma: str) -> None:
    router = _router(monkeypatch)
    event = {"channel": "webchat", "channel_user_id": "web-1", "text": texto, "message_id": "m1"}
    triage = await router.triage(event, None)
    await ConsultantAgent().handle_inbound(event, triage)
    assert consultor["lead_market"] == "INTL" and consultor["market_code"] == "INTL"
    assert "mercado=INTL" in consultor["prompt"] and f"idioma_detectado={idioma}" in consultor["prompt"]
    system = consultor["system"]
    assert "**Moeda:** mostre valores em USD;" in system
    assert "Internacional (fora dos mercados-alvo)" in system


async def test_cotacao_e_pagamento_intl_em_usd() -> None:
    mk = market("INTL")
    assert await quotes.fx(mk["currency"]) == 1.0           # build_quote: total_local = total_usd, moeda USD
    assert (mk.get("payments") or {}).get("gateway") == "stripe"   # create_payment_link: Stripe em USD


@pytest.mark.parametrize("prompt", ["consultant", "content_studio", "social_manager", "market_analyst", "compliance", "seo_site"])
def test_prompts_que_usam_mercado_renderizam_intl(prompt: str) -> None:
    if not (ROOT / "prompts" / f"{prompt}.md").exists():
        pytest.skip(f"sem prompts/{prompt}.md")
    out = render(prompt, market_code="INTL")
    assert "{{" not in out and "{%" not in out


def test_dashboard_nome_do_mercado_intl() -> None:
    names = {c: m["name"] for c, m in markets_config().items()}   # brain/dashboard/api.py
    assert names["INTL"] == "Internacional (fora dos mercados-alvo)"


# ───────────────────────── prompt do consultor ─────────────────────────

def test_prompt_do_consultor_regras_de_preco_e_cambio() -> None:
    texto = (ROOT / "prompts" / "consultant.md").read_text(encoding="utf-8")
    secao = texto.split("## Preço e câmbio (regras fixas)", 1)[1]
    assert "vem de um item devolvido por `search_catalog` ou `get_item` nesta conversa" in secao
    assert "descreva sem preço e ofereça a cotação pela equipe" in secao
    assert "Platinum Heritage a partir de US$ 509 por pessoa" in secao
    assert "uma moeda por vez, com a taxa devolvida pela ferramenta" in secao
    assert "Nunca escreva SAR e AED como o mesmo valor (1 USD = 3,6725 AED e 3,75 SAR)" in secao
    assert "Mercado INTL: cote em USD, nunca em libra (GBP)" in secao
    # as taxas citadas batem com o fallback do câmbio
    assert quotes.FX_FALLBACK["AED"] == 3.6725 and quotes.FX_FALLBACK["SAR"] == 3.75
