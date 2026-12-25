"""Huda responde em nota de voz no WhatsApp (brain/core/voice.py + channels._whatsapp_voz): áudio do cliente → resposta em
áudio; pedido de áudio por texto liga a preferência e pedido de texto desliga; resposta com link/preço vai em áudio + texto;
falha do TTS ou do envio do áudio vai em texto; texto_falado limpa URL, emoji, markdown e código interno.
OpenAI, Graph API, Evolution, Redis e banco são dublês (httpx.MockTransport e funções falsas): nada sai para a rede.
"""
from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest

from brain import channels
from brain.agents import consultant as mod
from brain.agents.consultant import ConsultantAgent
from brain.channels import whatsapp, whatsapp_phone
from brain.core import bus, db, voice
from brain.core.agent_base import AgentResult
from brain.settings import Settings

BR = "5511900000001"   # número fictício


class FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.kv[key] = value


class FakeBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.redis = FakeRedis()

    async def publish(self, stream: str, event: dict[str, Any]) -> str:
        self.published.append((stream, event))
        return "1-0"

    def client(self) -> FakeRedis:
        return self.redis


class FakeHTTP:
    """OpenAI TTS, Graph API (Cloud) e Evolution simulados; guarda cada chamada."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.tts_status = 200
        self.audio_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        host, path = request.url.host, request.url.path
        if host == "api.openai.com":
            if self.tts_status >= 400:
                return httpx.Response(self.tts_status, text="erro do provedor")
            return httpx.Response(200, content=b"OggS-voz-da-huda", headers={"content-type": "audio/ogg"})
        if host == "graph.facebook.com" and path.endswith("/media"):
            if self.audio_status >= 400:
                return httpx.Response(self.audio_status, json={"error": {"code": 1}})
            return httpx.Response(200, json={"id": "media-1"})
        if host == "graph.facebook.com" and path.endswith("/messages"):
            body = json.loads(request.content)
            return httpx.Response(200, json={"messages": [{"id": f"wamid.{body['type']}"}]})
        if "sendWhatsAppAudio" in path and self.audio_status >= 400:
            return httpx.Response(self.audio_status, json={})
        return httpx.Response(201, json={"key": {"id": "3EB0" + path.rsplit("/", 2)[-2]}})

    def tts(self) -> list[dict[str, Any]]:
        return [json.loads(c.content) for c in self.calls if c.url.host == "api.openai.com"]

    def graph_messages(self) -> list[dict[str, Any]]:
        return [json.loads(c.content) for c in self.calls if c.url.host == "graph.facebook.com" and c.url.path.endswith("/messages")]

    def paths(self) -> list[str]:
        return [c.url.path for c in self.calls]


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    env = {"HUDA_VOICE_REPLIES": "true", "HUDA_TTS_VOICE": "coral", "HUDA_TTS_MODEL": "gpt-4o-mini-tts", "WA_TRANSPORT": "cloud",
           "WA_ACCESS_TOKEN": "tok-wa", "WA_PHONE_NUMBER_ID": "123456", "EVOLUTION_URL": "http://evolution:8080",
           "EVOLUTION_API_KEY": "chave-evo", "EVOLUTION_INSTANCE": "huda", "OPENAI_API_KEY": "chave-openai-teste"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    for m in (voice, whatsapp, whatsapp_phone):
        monkeypatch.setattr(m, "get_settings", lambda: s)
    return s


@pytest.fixture
def fake_bus(monkeypatch: pytest.MonkeyPatch) -> FakeBus:
    fb = FakeBus()
    monkeypatch.setattr(whatsapp, "bus", fb)
    monkeypatch.setattr(whatsapp_phone, "bus", fb)
    monkeypatch.setattr(whatsapp_phone, "_transporte", {})
    return fb


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> FakeHTTP:
    f = FakeHTTP()
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(f.handler), **kw))
    return f


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    async def log_agent_run(**fields: Any) -> None:
        out.append(fields)

    monkeypatch.setattr(db, "log_agent_run", log_agent_run)
    return out


# ───────────────────────── texto_falado ─────────────────────────

def test_texto_falado_tira_url_emoji_markdown_e_codigo_interno() -> None:
    texto = ("**Oi, Maria!** 😊 Veja [o roteiro](https://highclass.llc/r/abc) e https://exemplo.com/x?y=1.\n"
             "## Dia 1\n- Deserto ao pôr do sol 🌅 [[item:EXP-DSRT1]]\n- Reserva HCTE-2026-0042, `ok`.\n"
             "Fica em US$ 1.200 por pessoa.")
    falado = voice.texto_falado(texto, "pt")
    for proibido in ("http", "highclass", "exemplo.com", "HCTE", "EXP-DSRT1", "[[", "**", "##", "`", "😊", "🌅", "US$"):
        assert proibido not in falado, proibido
    assert "o roteiro" in falado and "Deserto ao pôr do sol" in falado
    assert "1200 dólares" in falado


def test_texto_falado_longo_resume_e_convida_a_ler() -> None:
    texto = " ".join(["O deserto ao entardecer é um dos passeios mais bonitos de Dubai."] * 30)
    falado = voice.texto_falado(texto, "pt")
    assert len(falado) <= voice.SPEECH_MAX_CHARS
    assert falado.endswith(voice.INVITES["pt"])


def test_precisa_texto() -> None:
    assert voice.precisa_texto("Te mandei o link: https://highclass.llc/p/1")
    assert voice.precisa_texto("O jantar fica em USD 300 por pessoa.")
    assert voice.precisa_texto("Dia 1: deserto\nDia 2: Abu Dhabi\nDia 3: Marina\nDia 4: compras")
    assert not voice.precisa_texto("Março é ótimo para o deserto, as noites ficam fresquinhas.")


# ───────────────────────── decidir_voz ─────────────────────────

def _ev(text: str, **extra: Any) -> dict[str, Any]:
    return {"channel": "whatsapp", "channel_user_id": BR, "text": text, **extra}


async def test_audio_do_cliente_decide_voz_e_grava_idioma(settings: Settings, voz_sem_redis: dict[str, str]) -> None:
    ev = _ev("[áudio do cliente, transcrito] quero ir em março", audio=True)
    assert await voice.decidir_voz(ev, {"language": "pt-BR"}) is True
    assert voz_sem_redis.get(voice.pref_key(BR)) is None       # áudio não liga a preferência; só o pedido explícito
    assert voz_sem_redis[f"huda:lang:{BR}"] == "pt"


async def test_pedido_de_audio_liga_e_pedido_de_texto_desliga(settings: Settings, voz_sem_redis: dict[str, str]) -> None:
    assert await voice.decidir_voz(_ev("Pode me mandar um áudio explicando?")) is True
    assert voz_sem_redis[voice.pref_key(BR)] == "on"
    assert await voice.decidir_voz(_ev("E o hotel na Marina?")) is True          # preferência vale para a conversa
    assert await voice.decidir_voz(_ev("prefiro por escrito, estou no trabalho")) is False
    assert voice.pref_key(BR) not in voz_sem_redis
    assert await voice.decidir_voz(_ev("E o hotel na Marina?")) is False
    assert await voice.decidir_voz(_ev("send me a voice note")) is True
    assert await voice.decidir_voz(_ev("text please")) is False
    # pedido de texto vence, mesmo vindo num áudio
    assert await voice.decidir_voz(_ev("[áudio do cliente, transcrito] pode escrever por texto", audio=True)) is False


async def test_voz_so_no_whatsapp_e_com_a_chave_ligada(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await voice.decidir_voz({"channel": "webchat", "channel_user_id": "s1", "text": "manda um áudio", "audio": True}) is False
    monkeypatch.setenv("HUDA_VOICE_REPLIES", "false")
    desligado = Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setattr(voice, "get_settings", lambda: desligado)
    assert await voice.decidir_voz(_ev("oi", audio=True)) is False


def test_audioguia_nao_e_pedido_de_audio() -> None:
    assert voice.pedido_de_formato("tem passeio com audioguia no Louvre?") is None
    assert voice.pedido_de_formato("does the tour have an audio guide?") is None


# ───────────────────────── consultor → nota de voz (fluxo completo) ─────────────────────────

@pytest.fixture
def consultor(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    estado: dict[str, Any] = {"prompts": [], "outbound": [], "reply": "Março é ótimo para o deserto, as noites ficam fresquinhas."}
    lead = {"id": "11111111-2222-3333-4444-555555555555", "channel": "whatsapp", "channel_user_id": BR, "market_code": "BR"}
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


async def test_audio_entra_resposta_sai_em_audio(settings: Settings, fake_bus: FakeBus, http: FakeHTTP, runs: list[dict[str, Any]],
                                                 consultor: dict[str, Any]) -> None:
    ev = _ev("[áudio do cliente, transcrito] quero ir em março com minha esposa", audio=True, message_id="wamid.in")
    await ConsultantAgent().handle_inbound(ev, {"market_code": "BR", "language": "pt", "intent": "inquiry"})
    assert voice.NOTA_AUDIO in consultor["prompts"][0]
    (out,) = consultor["outbound"]
    assert out["voice"] is True and out["language"] == "pt" and out["text"] == consultor["reply"]

    assert await channels.SENDERS["whatsapp"](dict(out)) == "wamid.audio"
    (tts,) = http.tts()
    assert tts["model"] == "gpt-4o-mini-tts" and tts["voice"] == "coral" and tts["response_format"] == "opus"
    assert "Brazilian Portuguese" in tts["instructions"] and tts["input"].startswith("Março é ótimo")
    upload = next(c for c in http.calls if c.url.path == "/v21.0/123456/media")
    assert b"audio/ogg" in upload.content and b"OggS-voz-da-huda" in upload.content
    msgs = http.graph_messages()
    assert [m["type"] for m in msgs] == ["audio"]                       # sem link/preço: só o áudio
    assert msgs[0]["audio"]["id"] == "media-1" and msgs[0]["to"] == BR
    (run,) = runs
    assert run["agent"] == "consultant" and run["trigger"] == "tts" and run["status"] == "ok" and run["cost_usd"] > 0


async def test_mensagem_de_texto_sem_pedido_continua_texto(settings: Settings, consultor: dict[str, Any]) -> None:
    await ConsultantAgent().handle_inbound(_ev("Quero ir em março"), {"market_code": "BR", "language": "pt", "intent": "inquiry"})
    assert voice.NOTA_AUDIO not in consultor["prompts"][0]
    (out,) = consultor["outbound"]
    assert "voice" not in out


async def test_resposta_com_link_e_preco_vai_em_audio_e_texto(settings: Settings, fake_bus: FakeBus, http: FakeHTTP,
                                                              runs: list[dict[str, Any]]) -> None:
    texto = "O passeio de dhow fica em USD 300 por casal. Detalhes aqui: https://highclass.llc/p/dhow"
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": texto, "voice": True, "language": "pt"}
    await channels.SENDERS["whatsapp"](ev)
    msgs = http.graph_messages()
    assert [m["type"] for m in msgs] == ["audio", "text"]               # áudio primeiro, depois o texto escrito
    assert msgs[1]["text"]["body"] == texto
    assert "http" not in http.tts()[0]["input"] and "300 dólares" in http.tts()[0]["input"]
    assert ev["voice"] is False   # retentativa do mesmo evento (texto falhou) não repete o áudio


async def test_falha_do_tts_manda_texto(settings: Settings, fake_bus: FakeBus, http: FakeHTTP, runs: list[dict[str, Any]]) -> None:
    http.tts_status = 500
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": "Março é ótimo para o deserto.", "voice": True, "language": "pt"}
    assert await channels.SENDERS["whatsapp"](ev) == "wamid.text"
    assert len(http.tts()) == voice.TTS_ATTEMPTS                         # 1 tentativa + 1 nova
    assert [m["type"] for m in http.graph_messages()] == ["text"]
    assert not any(p.endswith("/media") for p in http.paths())
    (run,) = runs
    assert run["status"] == "error" and run["trigger"] == "tts" and not run.get("cost_usd")


async def test_falha_do_envio_do_audio_manda_texto(settings: Settings, fake_bus: FakeBus, http: FakeHTTP,
                                                   runs: list[dict[str, Any]]) -> None:
    http.audio_status = 500
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": "Março é ótimo para o deserto.", "voice": True, "language": "pt"}
    assert await channels.SENDERS["whatsapp"](ev) == "wamid.text"
    assert [m["type"] for m in http.graph_messages()] == ["text"]


async def test_sem_chave_openai_manda_texto(settings: Settings, fake_bus: FakeBus, http: FakeHTTP, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": "Oi!", "voice": True, "language": "pt"}
    assert await channels.SENDERS["whatsapp"](ev) == "wamid.text"
    assert http.tts() == []


async def test_cliente_do_telefone_recebe_audio_pela_evolution(settings: Settings, fake_bus: FakeBus, http: FakeHTTP,
                                                               runs: list[dict[str, Any]]) -> None:
    fake_bus.redis.kv[whatsapp_phone.via_key(BR)] = "phone"                # marca wa_phone:via:<número>
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": "Março é ótimo para o deserto.", "voice": True, "language": "pt"}
    await channels.SENDERS["whatsapp"](ev)
    audio = [c for c in http.calls if c.url.path == "/message/sendWhatsAppAudio/huda"]
    assert len(audio) == 1 and audio[0].headers["apikey"] == "chave-evo"
    body = json.loads(audio[0].content)
    assert body["number"] == BR and base64.b64decode(body["audio"]) == b"OggS-voz-da-huda"
    assert not any(c.url.host == "graph.facebook.com" for c in http.calls)
    assert not any("sendText" in p for p in http.paths())               # sem link/preço: só o áudio


async def test_sem_voice_o_despachante_manda_texto_como_antes(settings: Settings, fake_bus: FakeBus, http: FakeHTTP) -> None:
    assert await channels.SENDERS["whatsapp"]({"channel_user_id": BR, "text": "oi"}) == "wamid.text"
    assert http.tts() == []
