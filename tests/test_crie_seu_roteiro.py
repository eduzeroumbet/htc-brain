"""Modo "Crie seu roteiro" (página do HTC OS → POST /internal/webchat, brain/integrations/roteiro_api.py): auth da rota
(401/503/202), validação do session_id, publicação no bus com mode/builder, fila do SSE para quem conecta depois, bloco do
modo no contexto do consultor com a regra de preço, filtro final de valores e de marcadores, sem transbordo por preço.
Banco, bus e agente são dublês: nada sai para a rede.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from brain.agents import consultant as mod
from brain.agents.consultant import ConsultantAgent
from brain.channels import webchat
from brain.core import bus, db, guardrails, orchestrator
from brain.core.agent_base import AgentResult
from brain.core.prompts import render
from brain.integrations import htc_os, roteiro_api
from brain.settings import Settings

SID = "roteiro-3f9a2c1e-77aa"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def token(monkeypatch: pytest.MonkeyPatch) -> str:
    tk = secrets.token_hex(16)
    monkeypatch.setenv("HTC_OS_HUB_TOKEN", tk)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    for m in (htc_os, roteiro_api, webchat):
        monkeypatch.setattr(m, "get_settings", lambda: s)
    return tk


@pytest.fixture
def publicado(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    estado: dict[str, Any] = {"eventos": [], "espera": 0, "chaves": []}

    async def publish(stream: str, event: dict[str, Any]) -> str:
        estado["eventos"].append((stream, event))
        return "1-0"

    async def retry_after(key: str, limit: int, window_s: int) -> int:
        estado["chaves"].append(key)
        return estado["espera"]

    monkeypatch.setattr(bus, "publish", publish)
    monkeypatch.setattr(bus, "rate_limit_retry_after", retry_after)
    return estado


@pytest.fixture
def client() -> TestClient:
    from brain import main
    return TestClient(main.app)   # sem `with`: não sobe banco, workers nem scheduler


def corpo(**extra: Any) -> dict[str, Any]:
    return {"session_id": SID, "text": "Quero um dia de deserto", "lang": "pt", "mode": "builder",
            "builder": {"arrival": "2027-03-10", "departure": "2027-03-15", "adults": 2,
                        "days": [{"day": 1, "items": [{"code": "EXP-DSRT1", "title": "Safari"}]}]},
            "page": "crie-seu-roteiro", **extra}


def auth(tk: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tk}"}


# ───────────────────────── rota ─────────────────────────

@pytest.mark.parametrize("header", [None, "Bearer errado", "Basic xyz", "Bearer "])
def test_recusa_sem_bearer_valido(token: str, publicado: dict[str, Any], client: TestClient, header: str | None) -> None:
    headers = {} if header is None else {"Authorization": header}
    assert client.post("/internal/webchat", json=corpo(), headers=headers).status_code == 401
    assert publicado["eventos"] == []


def test_sem_token_configurado_503(monkeypatch: pytest.MonkeyPatch, publicado: dict[str, Any], client: TestClient) -> None:
    monkeypatch.setenv("HTC_OS_HUB_TOKEN", "")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    for m in (htc_os, roteiro_api, webchat):
        monkeypatch.setattr(m, "get_settings", lambda: s)
    assert client.post("/internal/webchat", json=corpo(), headers={"Authorization": "Bearer qualquer"}).status_code == 503
    assert publicado["eventos"] == []


def test_aceita_e_publica_no_bus_com_mode_e_builder(token: str, publicado: dict[str, Any], client: TestClient) -> None:
    r = client.post("/internal/webchat", json=corpo(), headers=auth(token))
    assert r.status_code == 202 and r.json() == {"ok": True}
    ((stream, ev),) = publicado["eventos"]
    assert stream == bus.INBOUND
    assert ev["channel"] == "webchat" and ev["channel_user_id"] == SID and ev["text"] == "Quero um dia de deserto"
    assert ev["mode"] == "builder" and ev["builder"] == corpo()["builder"]
    assert ev["market_code"] == "BR" and ev["language"] == "pt" and ev["page"] == "crie-seu-roteiro"
    assert publicado["chaves"] == [f"rl:webchat:sess:{SID}"]        # o mesmo limite por sessão do widget


@pytest.mark.parametrize("lang,market", [("en", "INTL"), ("es", "INTL"), ("ar", "SA"), ("pt", "BR"), (None, "BR"), ("xx", "BR")])
def test_mercado_pelo_idioma(token: str, publicado: dict[str, Any], client: TestClient, lang: str | None, market: str) -> None:
    assert client.post("/internal/webchat", json=corpo(lang=lang), headers=auth(token)).status_code == 202
    assert publicado["eventos"][0][1]["market_code"] == market


@pytest.mark.parametrize("sid", ["abc", "roteiro-1234567", "roteiro-" + "a" * 65, "roteiro-abcd_1234", "roteiro-abcd1234\n",
                                 "ROTEIRO-abcd1234", "roteiro-abcd 1234", 12345678, None])
def test_session_id_invalido_400(token: str, publicado: dict[str, Any], client: TestClient, sid: Any) -> None:
    assert client.post("/internal/webchat", json=corpo(session_id=sid), headers=auth(token)).status_code == 400
    assert publicado["eventos"] == []


@pytest.mark.parametrize("sid", ["roteiro-abcd1234", "roteiro-" + "A1-b" * 16])
def test_session_id_valido(token: str, publicado: dict[str, Any], client: TestClient, sid: str) -> None:
    assert client.post("/internal/webchat", json=corpo(session_id=sid), headers=auth(token)).status_code == 202


def test_texto_vazio_ou_corpo_invalido_400(token: str, publicado: dict[str, Any], client: TestClient) -> None:
    assert client.post("/internal/webchat", json=corpo(text="  "), headers=auth(token)).status_code == 400
    assert client.post("/internal/webchat", json=[1, 2], headers=auth(token)).status_code == 400
    assert client.post("/internal/webchat", content=b"nao-json", headers={**auth(token), "content-type": "application/json"}).status_code == 400
    assert publicado["eventos"] == []


def test_builder_maior_que_6kb_e_cortado(token: str, publicado: dict[str, Any], client: TestClient) -> None:
    dias = [{"day": d, "items": [{"code": f"EXP-{d}-{i}", "title": "x" * 200, "notes": "y" * 200} for i in range(6)]}
            for d in range(1, 8)]
    grande = {"arrival": "2027-03-10", "departure": "2027-03-17", "adults": 2, "days": dias}
    assert len(json.dumps(grande)) > roteiro_api.BUILDER_MAX_BYTES
    assert client.post("/internal/webchat", json=corpo(builder=grande), headers=auth(token)).status_code == 202
    b = publicado["eventos"][0][1]["builder"]
    assert len(json.dumps(b, ensure_ascii=False, separators=(",", ":")).encode()) <= roteiro_api.BUILDER_MAX_BYTES
    assert b["truncated"] is True and b["arrival"] == "2027-03-10"


def test_limite_por_sessao_429(token: str, publicado: dict[str, Any], client: TestClient) -> None:
    publicado["espera"] = 30
    r = client.post("/internal/webchat", json=corpo(), headers=auth(token))
    assert r.status_code == 429 and r.headers["Retry-After"] == "30"
    assert publicado["eventos"] == []


# ───────────────────────── resposta pelo SSE do webchat ─────────────────────────

async def test_resposta_fica_na_fila_para_quem_conecta_depois() -> None:
    await webchat.send({"channel": "webchat", "channel_user_id": SID, "text": "Para o pôr do sol, o deserto [[item:EXP-DSRT1]]."})
    gen = webchat.stream(SID)
    try:
        primeiro = await asyncio.wait_for(gen.__anext__(), timeout=2)
    finally:
        await gen.aclose()
    assert primeiro.startswith("data: ")
    assert json.loads(primeiro[6:])["text"] == "Para o pôr do sol, o deserto [[item:EXP-DSRT1]]."


def test_stream_nao_exige_assinatura() -> None:
    from brain import main
    (rota,) = [r for r in main.app.routes if getattr(r, "path", "") == "/webchat/stream/{session_id}"]
    assert rota.dependant.dependencies == []                           # sem login, sem HMAC: só o session_id


# ───────────────────────── consultor no modo builder ─────────────────────────

def test_texto_do_modo_renderiza_com_a_regra_de_preco() -> None:
    texto = render("consultant_builder", idioma="es")
    assert "{{" not in texto and "{#" not in texto
    assert "NUNCA fale valor" in texto and "[[item:CODE]]" in texto and "No máximo 4" in texto
    assert "(es)" in texto


def test_bloco_builder_traz_regras_e_resumo_delimitado() -> None:
    ev = {"channel": "webchat", "mode": "builder", "builder": {"adults": 2, "days": [{"day": 1, "items": ["EXP-DSRT1"]}]}}
    bloco = mod.bloco_builder(ev, "pt")
    assert bloco.startswith("[modo crie seu roteiro]")
    assert "NUNCA fale valor" in bloco and "equipe envia a proposta com os valores" in bloco
    assert re.search(r"<pedido_cliente>\n.*EXP-DSRT1.*\n</pedido_cliente>", bloco, re.S)
    assert "(o cliente ainda não montou nada)" in mod.bloco_builder({"channel": "webchat", "mode": "builder"}, "pt")
    assert mod.modo_builder(ev) and not mod.modo_builder({**ev, "channel": "whatsapp"}) and not mod.modo_builder({"channel": "webchat"})


@pytest.fixture
def consultor(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    estado: dict[str, Any] = {"prompts": [], "outbound": [], "reply": ""}
    lead = {"id": "11111111-2222-3333-4444-555555555555", "channel": "webchat", "channel_user_id": SID, "market_code": "BR"}
    conv = {"id": "99999999-8888-7777-6666-555555555555", "status": "ai", "agent_session_id": None, "first_response_ms": 1}

    async def upsert_lead(*a: Any, **k: Any) -> dict[str, Any]:
        return dict(lead)

    async def open_conversation(*a: Any, **k: Any) -> dict[str, Any]:
        return dict(conv)

    async def nada(*a: Any, **k: Any) -> None:
        return None

    async def fetchrow(q: str, *a: Any) -> dict[str, Any]:
        return {"n": 0}

    async def fetch(q: str, *a: Any) -> list[dict[str, Any]]:
        return []

    for name, fn in (("upsert_lead", upsert_lead), ("open_conversation", open_conversation), ("log_message", nada),
                     ("fetchrow", fetchrow), ("fetch", fetch), ("execute", nada)):
        monkeypatch.setattr(db, name, fn)

    async def publish(stream: str, event: dict[str, Any]) -> str:
        if stream == bus.OUTBOUND:
            estado["outbound"].append(event)
        return "1-0"

    monkeypatch.setattr(bus, "publish", publish)
    monkeypatch.setattr(mod.htc_os, "ao_trocar", lambda *a, **k: None)

    async def sem_memoria(lead: dict[str, Any]) -> str:
        return ""

    monkeypatch.setattr(mod, "memoria_htc_os", sem_memoria)
    real_sleep = asyncio.sleep

    async def sleep(delay: float, *a: Any, **k: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(mod.asyncio, "sleep", sleep)

    async def run(self: Any, prompt: str, *a: Any, **k: Any) -> AgentResult:
        estado["prompts"].append(prompt)
        return AgentResult(text=estado["reply"])

    monkeypatch.setattr(ConsultantAgent, "run", run)
    monkeypatch.setattr(ConsultantAgent, "_score_lead", nada)
    return estado


BUILDER_EVENT = {"channel": "webchat", "channel_user_id": SID, "text": "Quanto custa o deserto? E o que faço em Abu Dhabi?",
                 "language": "pt", "mode": "builder", "builder": {"adults": 2, "days": [{"day": 1, "items": ["EXP-DSRT1"]}]},
                 "message_id": None, "market_code": "BR"}


async def test_consultor_no_modo_builder_injeta_o_bloco_e_filtra_a_resposta(consultor: dict[str, Any]) -> None:
    consultor["reply"] = ("Para o fim da tarde, o safari no deserto [[item:EXP-1]] e o dhow na Marina [[item:EXP-2]]. "
                          "Os dois saem por US$ 1.200 por pessoa.\n"
                          "Para Abu Dhabi, num dia só: mesquita [[item:EXP-3]], Louvre [[item:EXP-4]] e Qasr Al Watan [[item:EXP-5]].")
    await ConsultantAgent().handle_inbound(dict(BUILDER_EVENT), {"market_code": "BR", "language": "pt", "intent": "price"})
    (prompt,) = consultor["prompts"]
    assert "[modo crie seu roteiro]" in prompt and "NUNCA fale valor" in prompt
    assert "[ficha da viagem" not in prompt                            # sem qualificação do WhatsApp nem prazo
    (out,) = consultor["outbound"]
    texto = out["text"]
    assert "US$" not in texto and "1.200" not in texto
    assert guardrails.AVISO_VALORES["pt"] in texto
    assert re.findall(r"\[\[item:([^\]]+)\]\]", texto) == ["EXP-3", "EXP-4"] or \
        len(re.findall(r"\[\[item:", texto)) <= guardrails.MAX_ITEM_MARKERS
    assert "EXP-5" not in texto or len(re.findall(r"\[\[item:", texto)) <= guardrails.MAX_ITEM_MARKERS
    assert "voice" not in out                                          # webchat continua texto


async def test_webchat_comum_continua_com_a_ficha(consultor: dict[str, Any]) -> None:
    consultor["reply"] = "O deserto no fim da tarde é o passeio mais pedido em março."
    ev = {k: v for k, v in BUILDER_EVENT.items() if k not in ("mode", "builder")}
    await ConsultantAgent().handle_inbound(ev, {"market_code": "BR", "language": "pt", "intent": "inquiry"})
    (prompt,) = consultor["prompts"]
    assert "[modo crie seu roteiro]" not in prompt and "[ficha da viagem" in prompt


async def test_builder_sem_transbordo_por_preco(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orchestrator.handoff, "detectar", lambda texto, triagem=None: [{"trigger": "proposal"}, {"trigger": "payment"}])

    async def nao_chama(*a: Any, **k: Any) -> Any:
        raise AssertionError("não devia abrir transbordo")

    monkeypatch.setattr(db, "upsert_lead", nao_chama)
    monkeypatch.setattr(db, "open_conversation", nao_chama)
    assert await orchestrator._transbordo(dict(BUILDER_EVENT), None, {}) == []


# ───────────────────────── filtro de valores ─────────────────────────

@pytest.mark.parametrize("frase", ["O safari sai por US$ 1.200 por pessoa.", "O jantar fica em USD 300.", "A entrada é AED 500.",
                                   "Tudo por R$ 3 mil.", "O dhow custa €200 o casal.", "Uns 1,200 dirhams no total.",
                                   "São 500 AED por pessoa.", "Tem 10% de desconto."])
def test_filtro_tira_frase_com_valor(frase: str) -> None:
    out = guardrails.sem_valores(f"O deserto é lindo no fim da tarde. {frase} Vale reservar cedo.", "pt")
    assert frase not in out
    assert "O deserto é lindo no fim da tarde." in out and "Vale reservar cedo." in out
    assert out.endswith(guardrails.AVISO_VALORES["pt"])


@pytest.mark.parametrize("frase", ["Chegada dia 12/03/2027 às 18:00.", "Dia 2: Abu Dhabi, saída 08:30, volta 19h.",
                                   "2 adultos e 1 criança, 5 noites em 2027.", "Voo EK 262 chega 10:30.",
                                   "A mesquita abre às 9h; sexta só depois das 14h30."])
def test_filtro_nao_estraga_datas_e_horarios(frase: str) -> None:
    assert guardrails.sem_valores(frase, "pt") == frase


def test_filtro_limita_marcadores() -> None:
    out = guardrails.limitar_itens("a [[item:A1]] b [[item:B2]] c [[item:C3]] d [[item:D4]] e [[item:E5]] f [[item:A1]]")
    assert re.findall(r"\[\[item:(\w+)\]\]", out) == ["A1", "B2", "C3", "D4", "A1"] and "E5" not in out


# ───────────────────────── WhatsApp oferece a página ─────────────────────────

def test_prompt_do_consultor_oferece_a_pagina_no_whatsapp() -> None:
    texto = (ROOT / "prompts" / "consultant.md").read_text(encoding="utf-8")
    linha = next(li for li in texto.splitlines() if "crie-seu-roteiro" in li)
    assert "WhatsApp" in linha and "sem forçar" in linha
    assert "https://highclass.llc/crie-seu-roteiro" in linha and "/build-your-trip" in linha and "/arma-tu-viaje" in linha
