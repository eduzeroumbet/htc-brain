"""Correções da conversa de teste real da consultora Larissa (27/12/2026): rajada de mensagens = uma resposta só; nome que o
cliente não disse ("Rayan") sai; prazo concreto da equipe ("em 30 minutos", "in 2 hours") vira a frase padrão; totais em
dinheiro contraditórios; idioma da primeira resposta igual ao da mensagem ("Oi" não sai em árabe); idade de cada criança
guardada na ficha e não perguntada de novo; foto do catálogo no WhatsApp (Cloud API e telefone/Evolution); mensagens do
número da Larissa (config/consultoras.yaml) gravadas como referência.
Banco, bus, Redis (tests/conftest.py), HTTP e modelo são dublês: nada sai para a rede.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta
from typing import Any

import httpx
import pytest

from brain import channels
from brain.agents import consultant as mod
from brain.agents import escalation_router
from brain.agents.consultant import ConsultantAgent
from brain.agents.escalation_router import EscalationRouterAgent
from brain.channels import whatsapp, whatsapp_phone
from brain.core import bus, db, ficha, guardrails, rajada
from brain.core.agent_base import AgentResult
from brain.settings import Settings, consultora_por_numero

BR = "5511900000001"            # número fictício
EMIRADOS = "971500000001"       # número fictício (+971)
LARISSA = "971561355998"        # config/consultoras.yaml
LEAD_ID = "11111111-2222-3333-4444-555555555555"
CONV = {"id": "99999999-8888-7777-6666-555555555555", "status": "ai", "agent_session_id": None, "first_response_ms": 1}
TRIAGE = {"market_code": "BR", "language": "pt", "intent": "inquiry"}
HOJE = date(2026, 12, 27)


# ───────────────────────── dublês ─────────────────────────

class FakeDB:
    """Mensagens e lead em memória; responde às consultas que o consultor faz (rajada, anti-spam, histórico, ficha)."""

    def __init__(self, lead: dict[str, Any]) -> None:
        self.lead = lead
        self.msgs: list[dict[str, Any]] = []
        self.execs: list[tuple[str, tuple[Any, ...]]] = []
        self.t0 = datetime(2026, 12, 27, 10, 0)

    def add(self, direction: str, author: str, body: str, **extra: Any) -> None:
        self.msgs.append({"direction": direction, "author": author, "body": body,
                          "created_at": self.t0 + timedelta(seconds=len(self.msgs) + 1), **extra})

    def entradas(self) -> list[dict[str, Any]]:
        return [m for m in self.msgs if m["direction"] == "in"]

    async def upsert_lead(self, *a: Any, **k: Any) -> dict[str, Any]:
        return dict(self.lead)

    async def open_conversation(self, *a: Any, **k: Any) -> dict[str, Any]:
        return dict(CONV)

    async def log_message(self, conv_id: str, direction: str, author: str, body: str, **k: Any) -> None:
        self.add(direction, author, body, **k)

    async def fetchrow(self, q: str, *a: Any) -> dict[str, Any] | None:
        if q == mod.MAIS_NOVA_SQL:
            ref = max((m["created_at"] for m in self.entradas() if m["body"] == a[1]), default=None)
            return {"n": 0 if ref is None else sum(1 for m in self.entradas() if m["created_at"] > ref)}
        if "m.direction = 'out'" in q:
            return {"n": sum(1 for m in self.msgs if m["direction"] == "out")}
        return {"n": 0}

    async def fetch(self, q: str, *a: Any) -> list[dict[str, Any]]:
        if q.startswith("SELECT body FROM messages"):
            return [{"body": m["body"]} for m in reversed(self.entradas())][:3]
        if q.startswith("SELECT direction, author, body, created_at"):
            return list(reversed(self.msgs))[:14]
        return []

    async def execute(self, q: str, *a: Any) -> str:
        self.execs.append((q, a))
        if "trip_sheet" in q:   # ficha.salvar
            self.lead["trip_sheet"] = a[1]
            if a[4] and not self.lead.get("pax_children"):
                self.lead["pax_children"] = a[4]
        return "UPDATE 1"


@pytest.fixture
def consultor(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """ConsultantAgent com banco/bus/modelo falsos. estado["replies"]: respostas do modelo em ordem (a última se repete)."""
    fdb = FakeDB({"id": LEAD_ID, "channel": "whatsapp", "channel_user_id": BR, "market_code": "BR"})
    estado: dict[str, Any] = {"db": fdb, "prompts": [], "outbound": [], "sleeps": [], "replies": ["Março é ótimo para o deserto."],
                              "on_run": None}
    for name in ("upsert_lead", "open_conversation", "log_message", "fetchrow", "fetch", "execute"):
        monkeypatch.setattr(db, name, getattr(fdb, name))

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
    estado["real_sleep"] = real_sleep

    async def sleep(delay: float, *a: Any, **k: Any) -> None:
        estado["sleeps"].append(delay)
        await real_sleep(0)

    monkeypatch.setattr(mod.asyncio, "sleep", sleep)

    async def run(self: Any, prompt: str, *a: Any, **k: Any) -> AgentResult:
        estado["prompts"].append(prompt)
        if estado["on_run"]:
            await estado["on_run"](len(estado["prompts"]))
        replies = estado["replies"]
        return AgentResult(text=replies[min(len(estado["prompts"]), len(replies)) - 1])

    async def nada(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(ConsultantAgent, "run", run)
    monkeypatch.setattr(ConsultantAgent, "_score_lead", nada)
    return estado


def _ev(text: str, user: str = BR, **extra: Any) -> dict[str, Any]:
    return {"channel": "whatsapp", "channel_user_id": user, "text": text, **extra}


# ───────────────────────── 1) rajada: várias mensagens, uma resposta ─────────────────────────

async def test_rajada_duas_mensagens_seguidas_geram_uma_resposta_so(consultor: dict[str, Any]) -> None:
    agent = ConsultantAgent()
    await asyncio.gather(agent.handle_inbound(_ev("Oi", message_id="w1"), dict(TRIAGE)),
                         agent.handle_inbound(_ev("quero ir a Dubai em março com a família", message_id="w2"), dict(TRIAGE)))
    assert len(consultor["outbound"]) == 1                     # uma resposta só
    (prompt,) = consultor["prompts"]                           # o modelo rodou uma vez, para a última mensagem
    assert "quero ir a Dubai em março" in prompt.split("[mensagem do cliente agora]")[1]
    assert "Oi" in prompt.split("[histórico da conversa")[1]   # a primeira entra no histórico de quem responde
    assert rajada.janela_s() in consultor["sleeps"]            # janela INBOUND_DEBOUNCE_SECONDS
    assert len(consultor["db"].entradas()) == 2                # as duas ficam registradas


async def test_rajada_mensagem_durante_a_geracao_descarta_a_resposta_velha(consultor: dict[str, Any]) -> None:
    agent = ConsultantAgent()
    tarefas: list[asyncio.Task[None]] = []

    async def chega_outra(n: int) -> None:
        if n == 1:   # o cliente escreve de novo enquanto a primeira resposta está sendo gerada
            tarefas.append(asyncio.create_task(agent.handle_inbound(_ev("e para 4 pessoas?", message_id="w2"), dict(TRIAGE))))
            for _ in range(5):
                await consultor["real_sleep"](0)

    consultor["on_run"] = chega_outra
    consultor["replies"] = ["Resposta velha sem a segunda mensagem.", "Para 4 pessoas, março continua ótimo."]
    await agent.handle_inbound(_ev("quero ir em março", message_id="w1"), dict(TRIAGE))
    await asyncio.gather(*tarefas)
    assert [o["text"] for o in consultor["outbound"]] == ["Para 4 pessoas, março continua ótimo."]
    assert len(consultor["prompts"]) == 2
    assert "e para 4 pessoas?" in consultor["prompts"][1]


async def test_lock_da_conversa_uma_resposta_por_vez(monkeypatch: pytest.MonkeyPatch) -> None:
    async def sem_espera(s: float) -> None:
        return None

    monkeypatch.setattr(rajada, "_sleep", sem_espera)
    token = await rajada.adquirir("conv-1")
    assert token
    assert await rajada.adquirir("conv-1", espera_max_s=1) is None   # outra resposta em preparo: não pega o lock
    await rajada.liberar("conv-1", "token-de-outro")                   # só o dono libera
    assert await rajada.adquirir("conv-1", espera_max_s=1) is None
    await rajada.liberar("conv-1", token)
    assert await rajada.adquirir("conv-1")


async def test_audio_em_transcricao_segura_e_notas_passam_para_quem_responde() -> None:
    async with rajada.audio_em_transcricao("whatsapp", BR):
        assert await rajada.audio_pendente("whatsapp", BR)
    assert not await rajada.audio_pendente("whatsapp", BR)
    await rajada.guardar_notas("conv-2", ["gatilho: proposta"])
    assert await rajada.tomar_notas("conv-2") == ["gatilho: proposta"]
    assert await rajada.tomar_notas("conv-2") == []


# ───────────────────────── 2) guardrails ─────────────────────────

def test_nome_que_o_cliente_nao_disse_sai() -> None:
    permitidos = guardrails.nomes_permitidos("Oi, tudo bem? Sou a Larissa")
    assert "Rayan" not in guardrails.sem_nome_inventado("Oi Rayan, tudo bem?", permitidos)
    assert guardrails.sem_nome_inventado("Oi Rayan, tudo bem?", permitidos) == "Oi, tudo bem?"
    assert guardrails.sem_nome_inventado("Que bom te ver por aqui, Rayan!", permitidos) == "Que bom te ver por aqui!"
    assert guardrails.sem_nome_inventado("Oi Larissa, tudo bem?", permitidos) == "Oi Larissa, tudo bem?"
    # sem nome nenhum dito: o vocativo sai; texto sem vocativo fica igual (re.I não transforma "tudo bem" em nome)
    assert "Rayan" not in guardrails.sem_nome_inventado("Obrigada, Rayan! Te mando o roteiro.", guardrails.nomes_permitidos("Oi"))
    for txt in ("Oi, tudo bem?", "Olá, tudo bem? Sou a Huda.", "Que bom saber!", "Hi there!", "Dubai, por exemplo, é ótima."):
        assert guardrails.sem_nome_inventado(txt, guardrails.nomes_permitidos("Oi")) == txt


@pytest.mark.parametrize("texto, lang, proibido", [
    ("Já registrei. A equipe te envia a proposta em 30 minutos.", "pt", "30 minutos"),
    ("Te mando os valores em 2 horas. Enquanto isso, veja o deserto.", "pt", "2 horas"),
    ("Done. The team will send you the proposal in 2 hours. Meanwhile, think about the desert.", "en", "2 hours"),
    ("Listo. El equipo te envía la propuesta en 30 minutos.", "es", "30 minutos"),
])
def test_prazo_da_equipe_vira_frase_padrao(texto: str, lang: str, proibido: str) -> None:
    out = guardrails.sem_prazo_equipe(texto, lang)
    assert proibido not in out
    assert guardrails.AVISO_PRAZO[lang] in out
    assert guardrails.sem_prazo_equipe(texto, lang, autorizado="A proposta chega em até 30 minutos.") == texto


def test_prazo_que_nao_e_da_equipe_fica() -> None:
    for txt in ("O safári dura 6 horas.", "Em 2 horas você chega em Abu Dhabi."):
        assert guardrails.sem_prazo_equipe(txt, "pt") == txt


def test_totais_contraditorios_sao_detectados() -> None:
    dois = "O pacote fica em US$ 12.252 no total. Revendo, o total fica em US$ 9.920."
    assert "dois_totais" in guardrails.checar_valores(dois)
    assert "mudou_sem_motivo" in guardrails.checar_valores("O total fica em US$ 14.346.", ultimo_total=12252)
    assert guardrails.checar_valores("Com os passeios novos incluídos, o total fica em US$ 14.346.", ultimo_total=12252) == []
    assert "base" in guardrails.checar_valores("Para 2 adultos e 2 crianças, o total fica em US$ 12.252.", adultos=2, criancas=3)
    assert guardrails.total_enviado("O pacote para 2 adultos fica em US$ 9.920 no total.") == 9920


async def test_consultor_corrige_total_contraditorio_e_guarda_o_total(consultor: dict[str, Any]) -> None:
    contraditoria = "O pacote fica em US$ 12.252 no total. Revendo, o total fica em US$ 9.920."
    consultor["replies"] = ["O pacote para 2 adultos fica em US$ 9.920 no total."]   # a nova tentativa, já corrigida
    lead = {"id": LEAD_ID, "pax_adults": 2}
    out = await ConsultantAgent()._valores_coerentes(contraditoria, "[prompt]", "BR", dict(CONV), lead, {}, [], dict(TRIAGE))
    assert out == "O pacote para 2 adultos fica em US$ 9.920 no total."
    (prompt,) = consultor["prompts"]
    assert prompt.startswith("[prompt]") and "um só total por mensagem" in prompt   # a nova tentativa leva a correção
    (q, args), = [e for e in consultor["db"].execs if "trip_sheet" in e[0]]
    assert args[1]["last_total_usd"] == 9920.0                              # o total enviado fica na ficha


async def test_consultor_tira_valor_se_a_contradicao_persiste(consultor: dict[str, Any]) -> None:
    consultor["replies"] = ["O pacote fica em US$ 12.252 no total. Revendo, o total fica em US$ 9.920."]
    out = await ConsultantAgent()._valores_coerentes(consultor["replies"][0], "[prompt]", "BR", dict(CONV), {"id": LEAD_ID}, {}, [],
                                                     dict(TRIAGE))
    assert "US$" not in out and "12.252" not in out and "9.920" not in out
    assert not [e for e in consultor["db"].execs if "trip_sheet" in e[0]]


async def test_resposta_ao_cliente_sem_nome_inventado_e_sem_prazo(consultor: dict[str, Any]) -> None:
    consultor["replies"] = ["Oi Rayan! A equipe te envia a proposta em 30 minutos."]
    await ConsultantAgent().handle_inbound(_ev("Oi, quero um roteiro para março"), dict(TRIAGE))
    (out,) = consultor["outbound"]
    assert "Rayan" not in out["text"] and "30 minutos" not in out["text"]
    assert guardrails.AVISO_PRAZO["pt"] in out["text"]


async def test_nome_dito_pelo_cliente_continua(consultor: dict[str, Any]) -> None:
    consultor["replies"] = ["Oi Larissa! Março é ótimo para o deserto."]
    await ConsultantAgent().handle_inbound(_ev("Oi, sou a Larissa"), dict(TRIAGE))
    assert consultor["outbound"][0]["text"] == "Oi Larissa! Março é ótimo para o deserto."


# ───────────────────────── 3) idioma da primeira resposta ─────────────────────────

def _router(monkeypatch: pytest.MonkeyPatch, idioma_modelo: str | None) -> EscalationRouterAgent:
    async def jev_off(*a: Any, **k: Any) -> None:
        return None

    async def haiku(self: Any, text: str, channel: str, known_market: str | None) -> dict[str, Any]:
        return {"market_code": None, "intent": "greeting", "confidence": 0.9, "urgency": 0.3, "sentiment": 0.0, "p_emergency": 0.0,
                "p_human": 0.0, "p_severe": 0.0, "p_compliance": 0.0, "p_injection": 0.0, "p_vip": 0.0, "p_dsar": 0.0,
                "language": idioma_modelo, "engine": "haiku"}

    async def execute(q: str, *args: Any) -> str:
        return "UPDATE 1"

    monkeypatch.setattr(escalation_router.jev, "triage", jev_off)
    monkeypatch.setattr(EscalationRouterAgent, "_haiku", haiku)
    monkeypatch.setattr(db, "execute", execute)
    return EscalationRouterAgent.__new__(EscalationRouterAgent)


@pytest.mark.parametrize("texto, idioma_modelo, esperado", [
    ("Oi", "ar", "pt"),            # teste real: "Oi" de um +971 respondido em árabe
    ("Oi", None, "pt"),
    ("Bom dia!", "en", "pt"),
    ("Hola", None, "es"),
    ("Hi", None, "en"),
    ("مرحبا", None, "ar"),
    ("ok", None, "en"),            # sem idioma no texto: o DDI +971 desempata em inglês, não em árabe
])
async def test_idioma_da_primeira_resposta_e_o_da_mensagem(monkeypatch: pytest.MonkeyPatch, texto: str, idioma_modelo: str | None,
                                                           esperado: str) -> None:
    out = await _router(monkeypatch, idioma_modelo).triage(_ev(texto, EMIRADOS), None)
    assert out["language"] == esperado


async def test_oi_chega_ao_consultor_em_portugues(monkeypatch: pytest.MonkeyPatch, consultor: dict[str, Any]) -> None:
    triage = await _router(monkeypatch, "ar").triage(_ev("Oi", EMIRADOS), None)
    monkeypatch.setattr(db, "execute", consultor["db"].execute)
    await ConsultantAgent().handle_inbound(_ev("Oi", EMIRADOS), triage)
    assert "idioma_detectado=pt" in consultor["prompts"][0]


# ───────────────────────── 4) ficha: idade de cada criança ─────────────────────────

def test_ficha_guarda_a_idade_de_cada_crianca() -> None:
    sheet, mudou = ficha.mesclar_mensagem({}, "Vamos com 2 crianças, de 8 e 12 anos", HOJE, 2)
    assert mudou and [c["age"] for c in sheet["children"]] == [8, 12]
    _, mudou = ficha.mesclar_mensagem(sheet, "As crianças têm 8 e 12 anos", HOJE, 2)
    assert not mudou                                            # a mesma idade repetida não vira outra criança
    _, mudou = ficha.mesclar_mensagem({}, "Eu tenho 40 anos", HOJE)
    assert not mudou                                            # idade de adulto não é criança


def test_resposta_so_com_numeros_depois_da_pergunta_conta_como_idade() -> None:
    sheet, mudou = ficha.mesclar_mensagem({}, "8 e 12", HOJE, 2, perguntou_idade=True)
    assert mudou and [c["age"] for c in sheet["children"]] == [8, 12]
    assert ficha.mesclar_mensagem({}, "8 e 12", HOJE, 2, perguntou_idade=False) == ({}, False)


def test_ficha_da_viagem_nao_pede_idade_ja_informada() -> None:
    sheet, _ = ficha.mesclar_mensagem({}, "as crianças têm 8 e 12 anos", HOJE, 2)
    bloco = mod.ficha_viagem({"pax_adults": 2, "pax_children": 2, "trip_sheet": sheet}, [])
    assert "idades das crianças: já informadas" in bloco and "8 anos" in bloco and "12 anos" in bloco
    assert "idades das crianças: FALTA" not in bloco
    bloco = mod.ficha_viagem({"pax_adults": 2, "pax_children": 3, "trip_sheet": sheet}, [])
    assert "FALTA (3ª criança)" in bloco and "não pergunte de novo: 8 anos, 12 anos" in bloco


async def test_consultor_grava_idades_e_nao_pede_de_novo(consultor: dict[str, Any]) -> None:
    fdb = consultor["db"]
    fdb.lead["pax_children"] = 2
    fdb.add("out", "ai:consultant", "Que delícia viajar em família! Quantos anos têm as crianças?")
    agent = ConsultantAgent()
    await agent.handle_inbound(_ev("8 e 12", message_id="w1"), dict(TRIAGE))
    assert [c["age"] for c in fdb.lead["trip_sheet"]["children"]] == [8, 12]      # gravado em leads.trip_sheet
    await agent.handle_inbound(_ev("E qual hotel vocês indicam?", message_id="w2"), dict(TRIAGE))
    for prompt in consultor["prompts"]:
        assert "idades das crianças: já informadas" in prompt and "idades das crianças: FALTA" not in prompt


# ───────────────────────── 5) foto do catálogo no WhatsApp ─────────────────────────

FOTO = "https://cdn.exemplo.com/fotos/safari.jpg"


class FakeBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, stream: str, event: dict[str, Any]) -> str:
        self.published.append((stream, event))
        return "1-0"


@pytest.fixture
def wa(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    env = {"WA_TRANSPORT": "cloud", "WA_ACCESS_TOKEN": "tok-wa", "WA_PHONE_NUMBER_ID": "123456", "EVOLUTION_URL": "http://evolution:8080",
           "EVOLUTION_API_KEY": "chave-evo", "EVOLUTION_INSTANCE": "huda"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    for m in (whatsapp, whatsapp_phone):
        monkeypatch.setattr(m, "get_settings", lambda: s)
        monkeypatch.setattr(m, "bus", FakeBus())
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.host == "graph.facebook.com":
            body = json.loads(request.content)
            return httpx.Response(200, json={"messages": [{"id": f"wamid.{body['type']}"}]})
        return httpx.Response(201, json={"key": {"id": "3EB0" + request.url.path.rsplit("/", 2)[-2]}})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(handler), **kw))
    return calls


async def test_foto_pela_cloud_api_monta_payload_de_imagem(wa: list[httpx.Request]) -> None:
    msg_id = await whatsapp.send({"channel": "whatsapp", "channel_user_id": BR, "image_url": FOTO, "text": "Safari no deserto"})
    assert msg_id == "wamid.image"
    (req,) = wa
    assert req.url.path == "/v21.0/123456/messages" and req.headers["authorization"] == "Bearer tok-wa"
    assert json.loads(req.content) == {"messaging_product": "whatsapp", "to": BR, "type": "image",
                                       "image": {"link": FOTO, "caption": "Safari no deserto"}}


async def test_foto_pela_cloud_api_corta_legenda_longa(wa: list[httpx.Request]) -> None:
    await whatsapp.send({"channel": "whatsapp", "channel_user_id": BR, "image_url": FOTO, "text": "x" * 1500})
    assert len(json.loads(wa[0].content)["image"]["caption"]) == 1000


async def test_foto_pelo_telefone_evolution_monta_payload_de_imagem(wa: list[httpx.Request]) -> None:
    msg_id = await whatsapp_phone.send({"channel": "whatsapp", "channel_user_id": f"+{BR}", "image_url": FOTO,
                                        "text": "Safari no deserto"})
    assert msg_id == "3EB0sendMedia"
    media = [r for r in wa if "/message/sendMedia/" in r.url.path]
    assert len(media) == 1 and media[0].url.path == "/message/sendMedia/huda"
    assert media[0].headers["apikey"] == "chave-evo"
    assert json.loads(media[0].content) == {"number": BR, "mediatype": "image", "media": FOTO, "caption": "Safari no deserto"}
    assert not [r for r in wa if "/message/sendText/" in r.url.path]      # a legenda não sai de novo como texto


def test_foto_em_canal_sem_midia_vira_legenda_e_link() -> None:
    ev = channels.foto_como_link({"channel": "webchat", "channel_user_id": "s1", "image_url": FOTO, "text": "Safari"})
    assert ev["text"] == f"Safari\n{FOTO}" and "image_url" not in ev
    wa_ev = {"channel": "whatsapp", "channel_user_id": BR, "image_url": FOTO, "text": "Safari"}
    assert channels.foto_como_link(wa_ev) is wa_ev


# ───────────────────────── 6) mensagens da consultora Larissa ─────────────────────────

def test_numero_da_larissa_reconhecido_pela_config() -> None:
    for numero in ("+971 56 135 5998", LARISSA, "+971561355998"):
        c = consultora_por_numero(numero)
        assert c and c["id"] == "larissa" and c.get("reference") is True
    assert consultora_por_numero(BR) is None and consultora_por_numero("5998") is None and consultora_por_numero(None) is None


async def test_mensagem_da_larissa_gravada_como_referencia(consultor: dict[str, Any]) -> None:
    consultor["db"].lead["channel_user_id"] = LARISSA
    await ConsultantAgent().handle_inbound(_ev("Oi, quero um roteiro para março", LARISSA, message_id="w1"), dict(TRIAGE))
    (entrada,) = consultor["db"].entradas()
    assert entrada["jev"]["origem"] == "consultora" and entrada["jev"]["consultora"] == "larissa"
    assert entrada["jev"]["referencia"] is True
    assert len(consultor["outbound"]) == 1                     # a Huda atende normalmente


async def test_mensagem_de_cliente_comum_nao_e_referencia(consultor: dict[str, Any]) -> None:
    await ConsultantAgent().handle_inbound(_ev("Oi, quero um roteiro para março", message_id="w1"), dict(TRIAGE))
    (entrada,) = consultor["db"].entradas()
    assert "origem" not in entrada["jev"] and "referencia" not in entrada["jev"]


def test_prazo_combinado_inventado_sai():
    from brain.core import guardrails
    t = ("O Ferrari World entra no dia de Abu Dhabi. Estou fechando tudo junto com o hotel para os cinco e a proposta "
         "completa chega ainda dentro do prazo combinado.")
    r = guardrails.sem_prazo_equipe(t, "pt")
    assert "prazo combinado" not in r and "Ferrari World" in r
    assert guardrails.AVISO_PRAZO["pt"] in r
