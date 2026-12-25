"""Nota de voz da Huda como fala de consultora (brain/core/voice.py): roteiro de fala escrito por LLM a partir da resposta
final (prompts/huda_voz.md) → ElevenLabs com as vozes da Huda → reserva OpenAI TTS → texto. Limpeza do roteiro, formato da
mensagem ao modelo, temperature, queda para o texto_falado, escolha de voz e de modelo, reservas e o repasse do contexto do
cliente pelo consultor e pelo canal. Anthropic, ElevenLabs, OpenAI e banco são dublês: nada sai para a rede.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from brain import channels
from brain.agents import consultant as mod
from brain.agents.consultant import ConsultantAgent
from brain.core import bus, db, voice
from brain.core.agent_base import AgentResult
from brain.settings import Settings

ROTEIRO_REAL = voice.roteiro_de_fala   # o conftest desliga o roteiro em todos os testes; aqui ele é religado
OGG = b"OggS\x00\x02voz-eleven"


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    for k in ("HUDA_TTS_ENGINE", "HUDA_ELEVEN_MODEL", "HUDA_ELEVEN_MODEL_RESERVES", "HUDA_ELEVEN_VOICES",
              "HUDA_VOICE_SCRIPT_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "chave-openai-teste")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setattr(voice, "get_settings", lambda: s)
    return s


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    async def log_agent_run(**fields: Any) -> None:
        out.append(fields)

    monkeypatch.setattr(db, "log_agent_run", log_agent_run)
    return out


class FakeLLM:
    """Cliente Anthropic falso: guarda os kwargs de messages.create; devolve thinking + texto, ou levanta."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.texto = "[warmly] Que bom que você vai em março, as noites no deserto ficam uma delícia. Quer que eu veja o jantar?"
        self.erro: Exception | None = None
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.erro:
            raise self.erro
        return SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking="pensando no tom"),
                                        SimpleNamespace(type="text", text=self.texto)],
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=100))


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    f = FakeLLM()
    monkeypatch.setattr(voice, "roteiro_de_fala", ROTEIRO_REAL)
    monkeypatch.setattr(voice, "_anthropic", lambda: f)
    return f


class FakeHTTP:
    """ElevenLabs e OpenAI TTS simulados. eleven = status por modelo (lista consumida a cada chamada; vazio = 200 OggS)."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.eleven: dict[str, list[int]] = {}
        self.openai_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.host == "api.elevenlabs.io":
            model = json.loads(request.content)["model_id"]
            fila = self.eleven.get(model) or []
            status = fila.pop(0) if fila else 200
            if status == 200:
                return httpx.Response(200, content=OGG, headers={"content-type": "audio/ogg"})
            return httpx.Response(status, json={"detail": {"status": "erro"}})
        if request.url.host == "api.openai.com":
            if self.openai_status >= 400:
                return httpx.Response(self.openai_status, text="erro")
            return httpx.Response(200, content=b"OggS-openai")
        return httpx.Response(404)

    def eleven_calls(self) -> list[httpx.Request]:
        return [c for c in self.calls if c.url.host == "api.elevenlabs.io"]

    def openai(self) -> list[dict[str, Any]]:
        return [json.loads(c.content) for c in self.calls if c.url.host == "api.openai.com"]


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> FakeHTTP:
    f = FakeHTTP()
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(f.handler), **kw))
    return f


@pytest.fixture
def eleven_key(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("ELEVENLABS_API_KEY", "chave-eleven-teste")
    return "chave-eleven-teste"


# ───────────────────────── prompt ─────────────────────────

def test_prompt_huda_voz_passa_intacto_pelo_render() -> None:
    from brain.core.prompts import render
    arquivo = (Path(__file__).resolve().parents[1] / "prompts" / "huda_voz.md").read_text(encoding="utf-8")
    assert render("huda_voz") == arquivo.rstrip("\n")
    assert "[texto_vai_junto]" in render("huda_voz")


# ───────────────────────── texto vai junto: telefone ─────────────────────────

def test_precisa_texto_com_telefone() -> None:
    assert voice.precisa_texto("Se for mais rápido, pode ligar direto para +971 4 226 3224.")
    assert voice.precisa_texto("+55 51 92010-9223")
    assert voice.precisa_texto("Me chama no wa.me/5551920109223")


def test_precisa_texto_sem_telefone_datas_horarios_e_numeros_pequenos() -> None:
    assert not voice.precisa_texto("Chegamos 26/12/2026 às 04:00 com 4 pessoas")
    assert not voice.precisa_texto("O jantar é às 15h e o show às 21h30, em 2026.")
    assert not voice.precisa_texto("Chegamos 26.12.2026 e saímos 2026-12-30.")


# ───────────────────────── limpeza do roteiro ─────────────────────────

def test_limpar_roteiro_marcacoes_travessao_url_emoji() -> None:
    bruto = ("\"[Warmly] Oi, Maria! [sighs] Olha [laughs] o deserto — em março é lindo [softly] **demais** 😊\n"
             "veja https://highclass.llc/p/1 ou escreva pra ana@highclass.llc [curious] tá?\"")
    limpo = voice.limpar_roteiro(bruto)
    assert limpo is not None
    assert limpo.startswith("[warmly] Oi, Maria!")
    assert "[laughs]" in limpo
    assert "[sighs]" not in limpo and "[softly]" not in limpo and "[curious]" not in limpo   # fora da lista / acima de 2
    assert limpo.count("[") == 2
    assert "—" not in limpo and "o deserto, em março é lindo" in limpo
    for proibido in ("http", "highclass", "@", "😊", "**", "\"", "\n"):
        assert proibido not in limpo, proibido


def test_limpar_roteiro_meia_risca_vazio_e_longo() -> None:
    assert voice.limpar_roteiro("Março – a melhor época.") == "Março, a melhor época."
    assert voice.limpar_roteiro("") is None
    assert voice.limpar_roteiro("[warmly] 😊") is None
    assert voice.limpar_roteiro("palavra " * 200) is None                       # > 1.200 caracteres


# ───────────────────────── roteiro de fala (LLM) ─────────────────────────

async def test_mensagem_ao_modelo_formato_exato_e_sem_temperature(settings: Settings, llm: FakeLLM,
                                                                  runs: list[dict[str, Any]]) -> None:
    texto = "O passeio de dhow fica em USD 300 por casal. Detalhes: https://highclass.llc/p/dhow"
    assert voice.precisa_texto(texto)
    roteiro = await voice.roteiro_de_fala(texto, "pt-BR", "[áudio do cliente, transcrito] quanto é o dhow?", "Maria",
                                          texto_vai_junto=voice.precisa_texto(texto))
    assert roteiro == llm.texto                                   # só o bloco de texto (thinking fica de fora)
    (call,) = llm.calls
    assert call["messages"][0]["content"] == (
        "[idioma] português do Brasil\n[nome do cliente] Maria\n[texto_vai_junto] sim\n[última mensagem do cliente]\n"
        f"[áudio do cliente, transcrito] quanto é o dhow?\n[sua mensagem escrita]\n{texto}")
    assert call["model"] == "claude-sonnet-5" and call["max_tokens"] == 600
    assert "temperature" not in call                              # claude-sonnet-5 recusa temperature
    assert call["thinking"] == {"type": "disabled"}               # senão o pensamento come os tokens e o roteiro sai vazio
    assert "Huda" in call["system"] and "[texto_vai_junto]" in call["system"]
    (run,) = runs
    assert run["agent"] == "consultant" and run["trigger"] == "voice_script" and run["status"] == "ok"
    assert run["cost_usd"] > 0 and run["model"] == "claude-sonnet-5"


async def test_sem_nome_nem_mensagem_e_temperature_em_outro_modelo(settings: Settings, llm: FakeLLM,
                                                                   runs: list[dict[str, Any]],
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "huda_voice_script_model", "claude-haiku-4-5-20251001")
    await voice.roteiro_de_fala("Março é ótimo.", "es", texto_vai_junto=False)
    (call,) = llm.calls
    assert call["temperature"] == 0.5
    assert "thinking" not in call
    assert call["messages"][0]["content"].startswith(
        "[idioma] espanhol\n[nome do cliente] não sei\n[texto_vai_junto] não\n[última mensagem do cliente]\n(não disponível)\n")


async def test_falha_do_llm_cai_no_texto_falado(settings: Settings, llm: FakeLLM, runs: list[dict[str, Any]],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    llm.erro = RuntimeError("overloaded")
    falas: list[str] = []

    async def sintetizar(speech: str, language: str | None = None) -> bytes:
        falas.append(speech)
        return b"OggS"

    monkeypatch.setattr(voice, "sintetizar", sintetizar)
    texto = "**Março** é ótimo para o deserto 😊"
    assert await voice.audio_da_resposta(texto, "pt", "quero ir em março", "Maria") == b"OggS"
    assert falas == [voice.texto_falado(texto, "pt")]
    assert runs[0]["trigger"] == "voice_script" and runs[0]["status"] == "error"


async def test_timeout_do_llm_cai_no_texto_falado(settings: Settings, llm: FakeLLM, runs: list[dict[str, Any]],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    async def lento(**kwargs: Any) -> Any:
        await asyncio.sleep(5)

    llm.create = lento  # type: ignore[method-assign]
    monkeypatch.setattr(voice, "SCRIPT_TIMEOUT_S", 0.01)
    assert await voice.roteiro_de_fala("Março é ótimo.", "pt", texto_vai_junto=False) is None


async def test_roteiro_longo_demais_cai_no_texto_falado(settings: Settings, llm: FakeLLM, runs: list[dict[str, Any]]) -> None:
    llm.texto = "palavra " * 200
    assert await voice.roteiro_de_fala("Março é ótimo.", "pt", texto_vai_junto=False) is None


# ───────────────────────── ElevenLabs ─────────────────────────

@pytest.mark.parametrize("lang, voz", [("pt", "QDLlvMCaKBggjjEgVcBl"), ("es", "4UTEoXRrUN9duJLPcF2U"),
                                       ("ar", "kZB4mRjxSUWvGuVR8QD6")])
async def test_eleven_ok_devolve_oggs_com_a_voz_do_idioma(settings: Settings, http: FakeHTTP, eleven_key: str,
                                                          runs: list[dict[str, Any]], lang: str, voz: str) -> None:
    fala = "[warmly] Março é ótimo pro deserto."
    assert await voice.sintetizar(fala, lang) == OGG
    (call,) = http.eleven_calls()
    assert call.method == "POST" and call.url.path == f"/v1/text-to-speech/{voz}"
    assert call.url.params["output_format"] == "opus_48000_64"
    assert call.headers["xi-api-key"] == eleven_key
    assert json.loads(call.content) == {"text": fala, "model_id": "eleven_v4_turbo", "voice_settings": {"stability": 0.5}}
    assert http.openai() == []
    (run,) = runs
    assert run["trigger"] == "tts" and run["model"] == "eleven_v4_turbo" and run["status"] == "ok"
    assert run["cost_usd"] == round(len(fala) * voice.ELEVEN_USD_PER_CHAR, 5)


async def test_eleven_422_no_primeiro_modelo_passa_ao_reserva(settings: Settings, http: FakeHTTP, eleven_key: str,
                                                              runs: list[dict[str, Any]]) -> None:
    http.eleven = {"eleven_v4_turbo": [422]}
    assert await voice.sintetizar("Março é ótimo.", "pt") == OGG
    modelos = [json.loads(c.content)["model_id"] for c in http.eleven_calls()]
    assert modelos == ["eleven_v4_turbo", "eleven_v4"]                  # 422 não repete o mesmo modelo
    assert runs[-1]["model"] == "eleven_v4"


async def test_eleven_429_repete_uma_vez_no_mesmo_modelo(settings: Settings, http: FakeHTTP, eleven_key: str,
                                                         runs: list[dict[str, Any]]) -> None:
    http.eleven = {"eleven_v4_turbo": [429, 503]}
    assert await voice.sintetizar("Março é ótimo.", "pt") == OGG
    modelos = [json.loads(c.content)["model_id"] for c in http.eleven_calls()]
    assert modelos == ["eleven_v4_turbo", "eleven_v4_turbo", "eleven_v4"]


async def test_eleven_200_sem_oggs_nao_vale(settings: Settings, http: FakeHTTP, eleven_key: str,
                                            runs: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "huda_eleven_model_reserves", "")
    real = http.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.elevenlabs.io":
            http.calls.append(request)
            return httpx.Response(200, content=b"ID3mp3")
        return real(request)

    monkeypatch.setattr(http, "handler", handler)
    assert await voice.sintetizar("Março é ótimo.", "pt") == b"OggS-openai"


async def test_eleven_todas_falham_openai_recebe_fala_sem_colchetes(settings: Settings, http: FakeHTTP, eleven_key: str,
                                                                    runs: list[dict[str, Any]]) -> None:
    http.eleven = {"eleven_v4_turbo": [500, 500], "eleven_v4": [401], "eleven_v3": [403]}
    audio = await voice.sintetizar("[warmly] Olha, março é ótimo. [short pause] Quer que eu veja o jantar?", "pt")
    assert audio == b"OggS-openai"
    assert len(http.eleven_calls()) == 4
    (tts,) = http.openai()
    assert tts["input"] == "Olha, março é ótimo. Quer que eu veja o jantar?"
    assert [r["status"] for r in runs] == ["error", "ok"]
    assert runs[0]["model"] == "eleven_v3" and runs[1]["model"] == "gpt-4o-mini-tts"


async def test_sem_chave_eleven_vai_direto_a_openai(settings: Settings, http: FakeHTTP, runs: list[dict[str, Any]]) -> None:
    assert await voice.sintetizar("[warmly] Março é ótimo.", "pt") == b"OggS-openai"
    assert http.eleven_calls() == []
    assert http.openai()[0]["input"] == "Março é ótimo."


async def test_motor_openai_ignora_eleven(settings: Settings, http: FakeHTTP, eleven_key: str, runs: list[dict[str, Any]],
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "huda_tts_engine", "openai")
    assert await voice.sintetizar("Março é ótimo.", "pt") == b"OggS-openai"
    assert http.eleven_calls() == []


async def test_vozes_json_invalido_usa_padrao(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "huda_eleven_voices", "{nao é json")
    assert voice.voz_eleven("pt-BR") == "QDLlvMCaKBggjjEgVcBl"
    assert voice.voz_eleven("ru") == "4UTEoXRrUN9duJLPcF2U"


async def test_fluxo_completo_roteiro_e_eleven(settings: Settings, http: FakeHTTP, eleven_key: str, llm: FakeLLM,
                                              runs: list[dict[str, Any]]) -> None:
    assert await voice.audio_da_resposta("Março é ótimo para o deserto.", "pt", "quero ir em março", "Maria") == OGG
    (call,) = http.eleven_calls()
    assert json.loads(call.content)["text"] == llm.texto
    assert [r["trigger"] for r in runs] == ["voice_script", "tts"]


# ───────────────────────── canal e consultor repassam o contexto do cliente ─────────────────────────

async def test_whatsapp_voz_repassa_mensagem_e_nome_do_cliente(monkeypatch: pytest.MonkeyPatch) -> None:
    chamadas: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def audio_da_resposta(*a: Any, **k: Any) -> None:
        chamadas.append((a, k))
        return None   # sem áudio: segue em texto

    async def whatsapp_send(event: dict[str, Any]) -> str:
        return "wamid.text"

    monkeypatch.setattr(voice, "audio_da_resposta", audio_da_resposta)
    monkeypatch.setattr(channels, "whatsapp_send", whatsapp_send)
    ev = {"channel_user_id": "5511900000001", "text": "Março é ótimo.", "voice": True, "language": "pt",
          "voice_client_msg": "[áudio do cliente, transcrito] quero ir em março", "voice_client_name": "Maria"}
    assert await channels.SENDERS["whatsapp"](ev) == "wamid.text"
    (a, k), = chamadas
    assert a == ("Março é ótimo.", "pt")
    assert k == {"cliente_msg": "[áudio do cliente, transcrito] quero ir em março", "nome": "Maria"}


async def test_consultor_poe_mensagem_e_primeiro_nome_no_evento_de_voz(monkeypatch: pytest.MonkeyPatch) -> None:
    publicados: list[dict[str, Any]] = []

    async def nada(*a: Any, **k: Any) -> None:
        return None

    async def publish(stream: str, event: dict[str, Any]) -> str:
        publicados.append(event)
        return "1-0"

    monkeypatch.setattr(db, "log_message", nada)
    monkeypatch.setattr(bus, "publish", publish)
    monkeypatch.setattr(mod.htc_os, "ao_trocar", lambda *a, **k: None)
    lead = {"id": "11111111-2222-3333-4444-555555555555", "display_name": "Maria Clara Souza"}
    conv = {"id": "99999999-8888-7777-6666-555555555555"}
    longa = "[áudio do cliente, transcrito] " + "quero ir em março " * 200
    ev = {"channel": "whatsapp", "channel_user_id": "5511900000001", "text": longa, "message_id": "wamid.in"}
    agente = ConsultantAgent()
    await agente._send(ev, lead, conv, "Março é ótimo.", AgentResult(text="Março é ótimo."), voice_lang="pt")
    await agente._send(ev, {**lead, "display_name": None}, conv, "Março é ótimo.", AgentResult(text="x"))
    com_voz, sem_voz = publicados
    assert com_voz["voice"] is True and com_voz["voice_client_name"] == "Maria"
    assert com_voz["voice_client_msg"] == longa[:1500] and com_voz["voice_client_msg"].startswith("[áudio do cliente")
    assert "voice" not in sem_voz and "voice_client_msg" not in sem_voz and "voice_client_name" not in sem_voz
