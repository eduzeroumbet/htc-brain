"""WhatsApp da Huda no telefone (Evolution API): normalização do messages.upsert, token do webhook, despachante
cloud/phone, trava do Brasil só na Cloud API, falhas de envio (4xx permanente, 5xx transitório), tela do dashboard
protegida e configuração idempotente da instância. Evolution, Redis e banco são dublês: nada sai para a rede.
"""
from __future__ import annotations

import base64
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from brain import channels, main
from brain.channels import delivery_failures as df
from brain.channels import whatsapp, whatsapp_phone
from brain.core import retry
from brain.integrations import htc_os
from brain.settings import Settings

BR = "5511900000001"      # números fictícios
AE = "971500000001"


class FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.ttl: dict[str, int] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.kv[key] = value
        if ex is not None:
            self.ttl[key] = ex

    async def delete(self, key: str) -> int:
        self.ttl.pop(key, None)
        return 1 if self.kv.pop(key, None) is not None else 0


class BrokenRedis:
    """Redis fora do ar: toda operação levanta."""

    async def get(self, key: str) -> str | None:
        raise ConnectionError("redis fora")

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        raise ConnectionError("redis fora")

    async def delete(self, key: str) -> int:
        raise ConnectionError("redis fora")


class FakeBus:
    INBOUND, OUTBOUND, TASKS, ALERTS = "inbound", "outbound", "tasks", "alerts"

    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.redis = FakeRedis()

    async def publish(self, stream: str, event: dict[str, Any]) -> str:
        self.published.append((stream, event))
        return f"{len(self.published)}-0"

    def client(self) -> FakeRedis:
        return self.redis

    def on(self, stream: str) -> list[dict[str, Any]]:
        return [e for s, e in self.published if s == stream]


class FakeEvolution:
    """Evolution API simulada: guarda cada chamada; `routes` escolhe a resposta por trecho do caminho."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.routes: dict[str, Callable[[httpx.Request], httpx.Response]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        for part, fn in self.routes.items():
            if part in request.url.path:
                return fn(request)
        return httpx.Response(201, json={"key": {"id": "3EB0OK"}})

    def paths(self) -> list[str]:
        return [c.url.path for c in self.calls]

    def bodies(self, part: str) -> list[dict[str, Any]]:
        return [json.loads(c.content) for c in self.calls if part in c.url.path and c.content]


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    async def blocked(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("rede real bloqueada no teste")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)


@pytest.fixture
def configure(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Settings]:
    """Settings só do ambiente do teste (sem .env), aplicadas em todos os módulos que leem a configuração."""

    def make(**env: str) -> Settings:
        base = {"WA_TRANSPORT": "phone", "EVOLUTION_URL": "http://evolution:8080", "EVOLUTION_API_KEY": "chave-evo",
                "EVOLUTION_INSTANCE": "huda", "EVOLUTION_WEBHOOK_TOKEN": "tok-evo", "DASHBOARD_PASSWORD": "Senha-Forte-Teste-123!",
                "PANEL_AUTH_MODE": "basic", "PANEL_REQUIRE_STRONG_AUTH": "false"}
        for k in ("WA_BR_DELIVERY_ENABLED", "WA_BR_BLOCK_SCOPE"):
            monkeypatch.delenv(k, raising=False)
        for k, v in {**base, **env}.items():
            monkeypatch.setenv(k, v)
        s = Settings(_env_file=None)  # type: ignore[call-arg]
        for mod in (whatsapp_phone, df, main, whatsapp, htc_os):
            monkeypatch.setattr(mod, "get_settings", lambda: s)
        return s

    return make


@pytest.fixture
def settings(configure: Callable[..., Settings]) -> Settings:
    return configure()


@pytest.fixture
def fake_bus(monkeypatch: pytest.MonkeyPatch) -> FakeBus:
    fb = FakeBus()
    monkeypatch.setattr(whatsapp_phone, "bus", fb)
    monkeypatch.setattr(whatsapp_phone, "_estado", {})
    monkeypatch.setattr(whatsapp_phone, "_transporte", {})
    return fb


@pytest.fixture
def evo(monkeypatch: pytest.MonkeyPatch) -> FakeEvolution:
    e = FakeEvolution()
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(e.handler), **kw))
    return e


def upsert(message: dict[str, Any], *, jid: str = f"{BR}@s.whatsapp.net", from_me: bool = False,
           message_type: str | None = None, event: str = "messages.upsert", **data: Any) -> dict[str, Any]:
    return {"event": event, "instance": "huda", "data": {
        "key": {"remoteJid": jid, "fromMe": from_me, "id": "3EB0ABC"}, "pushName": "Maria",
        "message": message, "messageType": message_type or next(iter(message)), **data}}


# ───────────────────────── normalização do messages.upsert ─────────────────────────

async def test_texto_simples_no_mesmo_formato_da_cloud_api(settings: Settings, fake_bus: FakeBus) -> None:
    assert await whatsapp_phone.handle_webhook(upsert({"conversation": "Oi, quero ir a Dubai"})) == 1
    [ev] = fake_bus.on("inbound")
    assert ev == {"channel": "whatsapp", "channel_user_id": BR, "display_name": "Maria", "phone": f"+{BR}",
                  "text": "Oi, quero ir a Dubai", "media_url": None, "message_id": "3EB0ABC", "transport": "phone"}


async def test_extended_text_e_evento_em_maiusculas(settings: Settings, fake_bus: FakeBus) -> None:
    await whatsapp_phone.handle_webhook(upsert({"extendedTextMessage": {"text": "Tem hotel no Marina?"}}, event="MESSAGES_UPSERT"))
    [ev] = fake_bus.on("inbound")
    assert ev["text"] == "Tem hotel no Marina?" and ev["channel_user_id"] == BR


async def test_imagem_com_legenda(settings: Settings, fake_bus: FakeBus) -> None:
    msg = {"imageMessage": {"caption": "Esse passeio", "url": "https://mmg.whatsapp.net/x", "mimetype": "image/jpeg"}}
    await whatsapp_phone.handle_webhook(upsert(msg))
    [ev] = fake_bus.on("inbound")
    assert ev["text"] == "Esse passeio" and ev["media_url"] == "https://mmg.whatsapp.net/x"
    fake_bus.published.clear()
    await whatsapp_phone.handle_webhook(upsert({"imageMessage": {"url": "u"}}))
    assert fake_bus.on("inbound")[0]["text"] == "[image recebido]"


async def test_audio_com_base64_e_transcrito(settings: Settings, fake_bus: FakeBus, monkeypatch: pytest.MonkeyPatch) -> None:
    from brain.core import transcribe
    recebido: list[tuple[bytes, str]] = []

    async def fake_transcribe(audio: bytes, mime: str = "audio/ogg", language_hint: str | None = None) -> str:
        recebido.append((audio, mime))
        return "quero um safari"

    monkeypatch.setattr(transcribe, "audio_bytes_to_text", fake_transcribe)
    b64 = base64.b64encode(b"OggS-audio").decode()
    await whatsapp_phone.handle_webhook(upsert({"audioMessage": {"mimetype": "audio/ogg; codecs=opus", "ptt": True},
                                                "base64": b64}))
    [ev] = fake_bus.on("inbound")
    assert ev["text"] == "[áudio do cliente, transcrito] quero um safari"
    assert recebido == [(b"OggS-audio", "audio/ogg; codecs=opus")]


async def test_audio_sem_base64_baixa_pela_evolution_ou_usa_o_texto_de_fallback(
        settings: Settings, fake_bus: FakeBus, evo: FakeEvolution, monkeypatch: pytest.MonkeyPatch) -> None:
    from brain.core import transcribe

    async def fake_transcribe(audio: bytes, mime: str = "audio/ogg", language_hint: str | None = None) -> str | None:
        return "baixado" if audio == b"abc" else None

    monkeypatch.setattr(transcribe, "audio_bytes_to_text", fake_transcribe)
    evo.routes["getBase64FromMediaMessage"] = lambda r: httpx.Response(
        201, json={"base64": base64.b64encode(b"abc").decode(), "mimetype": "audio/ogg"})
    await whatsapp_phone.handle_webhook(upsert({"audioMessage": {"mimetype": "audio/ogg"}}))
    assert fake_bus.on("inbound")[0]["text"] == "[áudio do cliente, transcrito] baixado"
    assert evo.bodies("getBase64FromMediaMessage") == [{"message": {"key": {"id": "3EB0ABC"}}, "convertToMp4": False}]
    assert evo.calls[0].headers["apikey"] == "chave-evo"

    fake_bus.published.clear()
    evo.routes["getBase64FromMediaMessage"] = lambda r: httpx.Response(400, json={"error": "x"})
    await whatsapp_phone.handle_webhook(upsert({"audioMessage": {"mimetype": "audio/ogg"}}))
    assert fake_bus.on("inbound")[0]["text"] == whatsapp.AUDIO_FALLBACK


@pytest.mark.parametrize("jid,from_me", [
    (f"{BR}@s.whatsapp.net", True),            # enviada pelo próprio telefone
    ("120363000000000000@g.us", False),        # grupo
    ("status@broadcast", False),               # status
    ("120363000000000001@newsletter", False),  # canal
])
async def test_ignorados(settings: Settings, fake_bus: FakeBus, jid: str, from_me: bool) -> None:
    assert await whatsapp_phone.handle_webhook(upsert({"conversation": "oi"}, jid=jid, from_me=from_me)) == 0
    assert fake_bus.published == []


async def test_localizacao_documento_e_lid_com_numero(settings: Settings, fake_bus: FakeBus) -> None:
    await whatsapp_phone.handle_webhook(upsert({"locationMessage": {"degreesLatitude": 25.2, "degreesLongitude": 55.3}}))
    await whatsapp_phone.handle_webhook(upsert({"documentMessage": {"fileName": "passaporte.pdf", "url": "u"}}))
    p = upsert({"conversation": "oi"}, jid="123456789@lid")
    p["data"]["key"]["remoteJidAlt"] = f"{AE}@s.whatsapp.net"
    await whatsapp_phone.handle_webhook(p)
    assert await whatsapp_phone.handle_webhook(upsert({"conversation": "oi"}, jid="99999@lid")) == 0   # LID sem número
    loc, doc, lid = fake_bus.on("inbound")
    assert loc["text"] == "[location] 25.2,55.3" and doc["text"] == "[document recebido]"
    assert lid["channel_user_id"] == AE and lid["phone"] == f"+{AE}"


async def test_referral_de_anuncio(settings: Settings, fake_bus: FakeBus) -> None:
    ctx = {"externalAdReply": {"sourceType": "ad", "sourceId": "120210000000", "sourceUrl": "https://fb.me/ad",
                               "title": "Dubai em família", "ctwaClid": "clid-1"}, "conversionSource": "FB_Ads"}
    await whatsapp_phone.handle_webhook(upsert({"extendedTextMessage": {"text": "Vi o anúncio", "contextInfo": ctx}}))
    [ev] = fake_bus.on("inbound")
    esperado = whatsapp.referral_de_anuncio({"referral": {"source_type": "ad", "source_id": "120210000000",
                                                          "source_url": "https://fb.me/ad", "headline": "Dubai em família",
                                                          "ctwa_clid": "clid-1"}})
    assert ev["referral"] == esperado and ev["referral"]["ad_id"] == "120210000000"
    fake_bus.published.clear()
    await whatsapp_phone.handle_webhook(upsert({"conversation": "oi"}))
    assert "referral" not in fake_bus.on("inbound")[0]


async def test_conexao_caiu_alerta_uma_vez_e_qr_fica_salvo(settings: Settings, fake_bus: FakeBus) -> None:
    await whatsapp_phone.handle_webhook({"event": "qrcode.updated", "data": {"qrcode": {"base64": "data:image/png;base64,AAA"}}})
    assert (await whatsapp_phone.get_state())["qr"] == "data:image/png;base64,AAA"
    await whatsapp_phone.handle_webhook({"event": "connection.update", "data": {"state": "open", "wuid": f"{AE}@s.whatsapp.net"}})
    st = await whatsapp_phone.get_state()
    assert st["state"] == "open" and st["number"] == AE and st["qr"] is None
    for _ in range(2):
        await whatsapp_phone.handle_webhook({"event": "CONNECTION_UPDATE", "data": {"state": "close", "statusReason": 428}})
    [alerta] = fake_bus.on("alerts")
    assert alerta["severity"] == "high" and "desconectou" in alerta["text"]
    assert json.loads(fake_bus.redis.kv[whatsapp_phone.STATE_KEY])["state"] == "close"


# ───────────────────────── webhook /webhooks/evolution ─────────────────────────

@pytest.fixture
def client() -> TestClient:
    return TestClient(main.app)   # sem `with`: não sobe banco, workers nem scheduler


@pytest.fixture
def processed(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    got: list[dict[str, Any]] = []

    async def handle(payload: dict[str, Any]) -> int:
        got.append(payload)
        return 1

    monkeypatch.setattr(whatsapp_phone, "handle_webhook", handle)
    return got


def test_webhook_sem_token_configurado_401(configure: Callable[..., Settings], client: TestClient,
                                          processed: list[dict[str, Any]]) -> None:
    configure(EVOLUTION_WEBHOOK_TOKEN="")
    assert client.post("/webhooks/evolution", json=upsert({"conversation": "oi"})).status_code == 401
    assert client.post("/webhooks/evolution?token=", json={}, headers={"X-Evolution-Token": ""}).status_code == 401
    assert processed == []


def test_webhook_token_errado_401(settings: Settings, client: TestClient, processed: list[dict[str, Any]]) -> None:
    assert client.post("/webhooks/evolution", json={}).status_code == 401
    assert client.post("/webhooks/evolution?token=errado", json={}).status_code == 401
    assert client.post("/webhooks/evolution", json={}, headers={"X-Evolution-Token": "tok-evo2"}).status_code == 401
    assert processed == []


def test_webhook_token_certo_200(settings: Settings, client: TestClient, processed: list[dict[str, Any]]) -> None:
    p = upsert({"conversation": "oi"})
    assert client.post("/webhooks/evolution?token=tok-evo", json=p).status_code == 200
    assert client.post("/webhooks/evolution", json=p, headers={"X-Evolution-Token": "tok-evo"}).status_code == 200
    assert processed == [p, p]


# ───────────────────────── despachante e trava do Brasil ─────────────────────────

@pytest.fixture
def senders(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    calls: dict[str, list[dict[str, Any]]] = {"cloud": [], "phone": []}

    def rec(name: str) -> Callable[[dict[str, Any]], Any]:
        async def send(event: dict[str, Any]) -> str:
            calls[name].append(event)
            return f"id-{name}"
        return send

    monkeypatch.setattr(whatsapp, "send", rec("cloud"))
    monkeypatch.setattr(whatsapp_phone, "send", rec("phone"))
    return calls


async def test_despachante_cloud_usa_whatsapp_send(configure: Callable[..., Settings], senders: dict[str, list],
                                                   fake_bus: FakeBus) -> None:
    configure(WA_TRANSPORT="cloud")
    assert await channels.SENDERS["whatsapp"]({"channel_user_id": AE, "text": "oi"}) == "id-cloud"
    assert len(senders["cloud"]) == 1 and senders["phone"] == []


async def test_despachante_phone_usa_whatsapp_phone_send(settings: Settings, senders: dict[str, list],
                                                         fake_bus: FakeBus) -> None:
    assert await channels.whatsapp_send({"channel_user_id": AE, "text": "oi"}) == "id-phone"
    assert len(senders["phone"]) == 1 and senders["cloud"] == []


async def test_br_com_phone_nao_e_bloqueado(configure: Callable[..., Settings], senders: dict[str, list],
                                            fake_bus: FakeBus) -> None:
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": "Sua cotação", "purpose": "transactional"}
    s = configure()
    # br_paused não olha mais o transporte (quem decide é o dispatch, pelo transporte efetivo): pelo telefone o envio sai
    assert s.wa_br_delivery_enabled is False and df.br_paused(ev) is True
    await channels.dispatch(ev)
    assert senders["phone"] == [ev]
    configure(WA_TRANSPORT="cloud")              # na Cloud API a trava continua valendo
    assert df.br_paused(ev) is True


async def test_alerta_do_ceo_passa_pelo_despachante(configure: Callable[..., Settings], senders: dict[str, list],
                                                    monkeypatch: pytest.MonkeyPatch, fake_bus: FakeBus) -> None:
    from brain.core import orchestrator
    s = configure(CEO_WHATSAPP=f"+{AE}")
    monkeypatch.setattr(orchestrator, "get_settings", lambda: s)
    await orchestrator.handle_alert({"text": "teste", "severity": "high"})
    assert senders["phone"][0]["channel_user_id"] == AE and senders["cloud"] == []


# ───────────────────────── envio pela Evolution ─────────────────────────

async def test_send_texto_com_digitando_e_partes_de_4096(settings: Settings, fake_bus: FakeBus, evo: FakeEvolution) -> None:
    longo = ("palavra " * 1100).strip()             # ~8800 caracteres → 3 partes
    assert await whatsapp_phone.send({"channel_user_id": f"+{BR}", "text": longo}) == "3EB0OK"
    assert evo.paths()[0] == "/chat/sendPresence/huda"
    partes = evo.bodies("/message/sendText/huda")
    assert len(partes) == 3 and all(len(p["text"]) <= 4096 and p["number"] == BR for p in partes)
    assert " ".join(p["text"] for p in partes) == longo
    assert all(c.headers["apikey"] == "chave-evo" for c in evo.calls)
    assert fake_bus.on("delivery") == [{"channel": "whatsapp", "to": BR, "id": "3EB0OK"}]


async def test_send_documento(settings: Settings, fake_bus: FakeBus, evo: FakeEvolution) -> None:
    await whatsapp_phone.send({"channel_user_id": BR, "text": "Sua cotação", "document_url": "https://x/c.pdf",
                               "filename": "cotacao.pdf"})
    [body] = evo.bodies("/message/sendMedia/huda")
    assert body == {"number": BR, "mediatype": "document", "media": "https://x/c.pdf", "fileName": "cotacao.pdf",
                    "caption": "Sua cotação", "mimetype": "application/pdf"}


async def test_template_vira_texto_ou_nao_envia(settings: Settings, fake_bus: FakeBus, evo: FakeEvolution) -> None:
    assert await whatsapp_phone.send({"channel_user_id": BR, "template": {"name": "follow_up"}}) is None
    assert evo.calls == []
    await whatsapp_phone.send({"channel_user_id": BR, "template": {"name": "follow_up"}, "text": "Olá de novo"})
    assert [b["text"] for b in evo.bodies("sendText")] == ["Olá de novo"]


async def test_presenca_falhando_nao_impede_o_envio(settings: Settings, fake_bus: FakeBus, evo: FakeEvolution) -> None:
    evo.routes["sendPresence"] = lambda r: httpx.Response(500, json={})
    assert await whatsapp_phone.send({"channel_user_id": BR, "text": "oi"}) == "3EB0OK"


async def test_send_4xx_permanente_sem_numero_nem_corpo(settings: Settings, fake_bus: FakeBus, evo: FakeEvolution,
                                                        capsys: pytest.CaptureFixture[str]) -> None:
    evo.routes["sendText"] = lambda r: httpx.Response(400, json={"response": {"message": [{"number": BR, "exists": False}]}})
    with pytest.raises(retry.PermanentError) as info:
        await whatsapp_phone.send({"channel_user_id": BR, "text": "segredo do cliente"})
    assert retry.is_permanent(info.value)
    assert retry.decide({}, info.value, retry.RetryPolicy()).action == "dlq"
    assert BR not in str(info.value) and "segredo" not in str(info.value)
    out = capsys.readouterr()
    assert BR not in out.out + out.err and "segredo do cliente" not in out.out + out.err
    assert fake_bus.on("delivery") == []


async def test_send_5xx_e_timeout_transitorios(settings: Settings, fake_bus: FakeBus, evo: FakeEvolution) -> None:
    evo.routes["sendText"] = lambda r: httpx.Response(503, json={})
    with pytest.raises(retry.TransientError) as info:
        await whatsapp_phone.send({"channel_user_id": BR, "text": "oi"})
    assert retry.decide({}, info.value, retry.RetryPolicy()).action == "retry"

    def timeout(r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("lento", request=r)

    evo.routes["sendText"] = timeout
    with pytest.raises(retry.TransientError) as info:
        await whatsapp_phone.send({"channel_user_id": BR, "text": "oi"})
    assert not retry.is_permanent(info.value)


# ───────────────────────── tela do dashboard ─────────────────────────

def test_tela_do_dashboard_exige_autenticacao(settings: Settings, client: TestClient) -> None:
    for path in ("/dashboard/whatsapp-telefone", "/api/whatsapp-telefone/status"):
        assert client.get(path).status_code == 401
        assert client.get(path, auth=("ceo", "errada")).status_code == 401
    assert client.post("/api/whatsapp-telefone/restart").status_code == 401
    assert client.post("/api/whatsapp-telefone/pairing-code", json={"number": BR}).status_code == 401
    r = client.get("/dashboard/whatsapp-telefone", auth=("ceo", settings.dashboard_password))
    assert r.status_code == 200 and "Conectar com número de telefone" in r.text and "logout" not in r.text.lower()


def test_tela_status_qr_e_codigo(settings: Settings, client: TestClient, fake_bus: FakeBus, evo: FakeEvolution) -> None:
    evo.routes["connectionState"] = lambda r: httpx.Response(200, json={"instance": {"instanceName": "huda", "state": "connecting"}})
    evo.routes["fetchInstances"] = lambda r: httpx.Response(200, json=[{"name": "huda", "ownerJid": None}])
    evo.routes["/instance/connect/"] = lambda r: httpx.Response(200, json=(
        {"pairingCode": "WZYEH1YY", "code": "2@x"} if r.url.params.get("number") else
        {"base64": "data:image/png;base64,QR", "code": "2@x"}))
    auth = ("ceo", settings.dashboard_password)
    st = client.get("/api/whatsapp-telefone/status", auth=auth).json()
    assert st["state"] == "connecting" and st["qr"] == "data:image/png;base64,QR" and st["error"] is None
    r = client.post("/api/whatsapp-telefone/pairing-code", json={"number": "+55 11 90000-0001"}, auth=auth)
    assert r.json() == {"pairing_code": "WZYEH1YY"}
    assert [c.url.params.get("number") for c in evo.calls if "/instance/connect/" in c.url.path] == [None, BR]
    assert client.post("/api/whatsapp-telefone/pairing-code", json={"number": "123"}, auth=auth).status_code == 400
    assert client.post("/api/whatsapp-telefone/restart", auth=auth).status_code == 200
    assert evo.calls[-1].method == "POST" and evo.calls[-1].url.path == "/instance/restart/huda"
    assert not any("delete" in c.url.path or "logout" in c.url.path for c in evo.calls)


# ───────────────────────── partida: instância e webhook ─────────────────────────

async def test_partida_cria_instancia_e_webhook_idempotente(settings: Settings, evo: FakeEvolution,
                                                            fake_bus: FakeBus) -> None:
    existentes: list[dict[str, Any]] = []
    evo.routes["fetchInstances"] = lambda r: httpx.Response(200, json=existentes)
    assert await whatsapp_phone.ensure_instance(attempts=1) is True
    [create] = evo.bodies("/instance/create")
    assert create == {"instanceName": "huda", "integration": "WHATSAPP-BAILEYS", "qrcode": True, "rejectCall": False,
                      "groupsIgnore": True, "alwaysOnline": False, "readMessages": False}
    [hook] = evo.bodies("/webhook/set/huda")
    assert hook["webhook"]["url"] == "http://brain:8000/webhooks/evolution?token=tok-evo"
    assert hook["webhook"]["base64"] is True and hook["webhook"]["enabled"] is True
    assert hook["webhook"]["events"] == ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"]

    existentes.append({"name": "huda"})
    evo.calls.clear()
    assert await whatsapp_phone.ensure_instance(attempts=1) is True
    assert evo.bodies("/instance/create") == [] and len(evo.bodies("/webhook/set/huda")) == 1


async def test_partida_nao_faz_nada_na_cloud_e_falha_so_loga(configure: Callable[..., Settings], evo: FakeEvolution,
                                                             fake_bus: FakeBus) -> None:
    configure(WA_TRANSPORT="cloud")
    assert await whatsapp_phone.ensure_instance(attempts=1) is False and evo.calls == []
    configure(EVOLUTION_API_KEY="")
    assert await whatsapp_phone.ensure_instance(attempts=1) is False and evo.calls == []
    configure()
    evo.routes["fetchInstances"] = lambda r: httpx.Response(500, json={})
    evo.routes["/instance/create"] = lambda r: httpx.Response(500, json={})
    assert await whatsapp_phone.ensure_instance(attempts=2, wait_s=0) is False   # não levanta


# ───────────────────────── HTC OS: Bearer nas rotas de máquina e escolha do transporte ─────────────────────────

HUB = "hub-token-de-teste"
MAQUINA = [("get", "/api/whatsapp-telefone/status", None), ("post", "/api/whatsapp-telefone/restart", None),
           ("post", "/api/whatsapp-telefone/pairing-code", {"number": BR}),
           ("post", "/api/whatsapp-telefone/transport", {"transport": "cloud"})]


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def evo_open(evo: FakeEvolution, state: str = "open", instancias: list[dict[str, Any]] | None = None) -> None:
    evo.routes["connectionState"] = lambda r: httpx.Response(200, json={"instance": {"instanceName": "huda", "state": state}})
    evo.routes["fetchInstances"] = lambda r: httpx.Response(200, json=[{"name": "huda"}] if instancias is None else instancias)


@pytest.mark.parametrize(("method", "path", "body"), MAQUINA)
def test_rotas_de_maquina_aceitam_bearer_certo(configure: Callable[..., Settings], client: TestClient, fake_bus: FakeBus,
                                               evo: FakeEvolution, method: str, path: str, body: Any) -> None:
    configure(HTC_OS_HUB_TOKEN=HUB)
    evo_open(evo)
    r = getattr(client, method)(path, headers=bearer(HUB), **({"json": body} if body else {}))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(("method", "path", "body"), MAQUINA)
def test_rotas_de_maquina_recusam_bearer_errado_ou_sem_token(configure: Callable[..., Settings], client: TestClient,
                                                             fake_bus: FakeBus, evo: FakeEvolution,
                                                             method: str, path: str, body: Any) -> None:
    kw = {"json": body} if body else {}
    s = configure(HTC_OS_HUB_TOKEN=HUB)
    assert getattr(client, method)(path, headers=bearer("errado"), **kw).status_code == 401
    assert getattr(client, method)(path, headers={"Authorization": HUB}, **kw).status_code == 401   # sem "Bearer"
    configure(HTC_OS_HUB_TOKEN="")                      # sem token configurado o Bearer não vale
    assert getattr(client, method)(path, headers=bearer(""), **kw).status_code == 401
    assert getattr(client, method)(path, headers=bearer(HUB), **kw).status_code == 401
    assert evo.calls == [] and fake_bus.redis.kv == {}
    evo_open(evo)                                       # o login do dashboard continua valendo igual
    assert getattr(client, method)(path, auth=("ceo", s.dashboard_password), **kw).status_code == 200


def test_outras_rotas_do_dashboard_recusam_bearer(configure: Callable[..., Settings], client: TestClient) -> None:
    configure(HTC_OS_HUB_TOKEN=HUB)
    for path in ("/", "/dashboard/whatsapp-telefone", "/api/kpis", "/api/decisions", "/api/escalations",
                 "/api/delivery_failures", "/api/debug/tasks", "/api/ceo/chat", "/api/finance"):
        assert client.get(path, headers=bearer(HUB)).status_code == 401, path
    for path in ("/api/tasks/ceo/briefing", "/api/ceo/chat", "/api/escalations/x/resolve"):
        assert client.post(path, headers=bearer(HUB), json={"message": "oi"}).status_code == 401, path


def test_transporte_phone_recusado_com_telefone_desconectado(configure: Callable[..., Settings], client: TestClient,
                                                             fake_bus: FakeBus, evo: FakeEvolution) -> None:
    configure(HTC_OS_HUB_TOKEN=HUB, WA_TRANSPORT="cloud")
    evo_open(evo, state="close")
    r = client.post("/api/whatsapp-telefone/transport", json={"transport": "phone"}, headers=bearer(HUB))
    assert r.status_code == 409 and r.json() == {"error": "telefone_desconectado"}
    assert whatsapp_phone.TRANSPORT_KEY not in fake_bus.redis.kv
    evo.routes["connectionState"] = lambda r: httpx.Response(500, json={})   # Evolution fora: também recusa
    assert client.post("/api/whatsapp-telefone/transport", json={"transport": "phone"}, headers=bearer(HUB)).status_code == 409
    assert client.post("/api/whatsapp-telefone/transport", json={"transport": "fax"}, headers=bearer(HUB)).status_code == 422
    assert whatsapp_phone.TRANSPORT_KEY not in fake_bus.redis.kv
    evo_open(evo, state="close")
    st = client.get("/api/whatsapp-telefone/status", headers=bearer(HUB)).json()
    assert st["transport"] == "cloud" and st["transport_source"] == "ambiente"


def test_transporte_phone_aceito_com_open_grava_e_configura(configure: Callable[..., Settings], client: TestClient,
                                                            fake_bus: FakeBus, evo: FakeEvolution) -> None:
    configure(HTC_OS_HUB_TOKEN=HUB, WA_TRANSPORT="cloud")
    evo_open(evo, state="open")
    r = client.post("/api/whatsapp-telefone/transport", json={"transport": "phone"}, headers=bearer(HUB))
    assert r.status_code == 200 and r.json() == {"transport": "phone", "transport_source": "painel", "setup_ok": True}
    assert fake_bus.redis.kv[whatsapp_phone.TRANSPORT_KEY] == "phone"
    assert len(evo.bodies("/webhook/set/huda")) == 1 and evo.bodies("/instance/create") == []
    st = client.get("/api/whatsapp-telefone/status", headers=bearer(HUB)).json()
    assert st["transport"] == "phone" and st["transport_source"] == "painel"
    r = client.post("/api/whatsapp-telefone/transport", json={"transport": "cloud"}, headers=bearer(HUB))
    assert r.json() == {"transport": "cloud", "transport_source": "painel"}
    assert fake_bus.redis.kv[whatsapp_phone.TRANSPORT_KEY] == "cloud"


def test_status_com_phone_cria_instancia_ausente_idempotente(settings: Settings, client: TestClient, fake_bus: FakeBus,
                                                             evo: FakeEvolution) -> None:
    existentes: list[dict[str, Any]] = []
    evo_open(evo, state="connecting", instancias=existentes)
    auth = ("ceo", settings.dashboard_password)
    st = client.get("/api/whatsapp-telefone/status", auth=auth).json()
    assert st["setup_ok"] is True and len(evo.bodies("/instance/create")) == 1
    assert len(evo.bodies("/webhook/set/huda")) == 1
    existentes.append({"name": "huda"})
    evo.calls.clear()
    st = client.get("/api/whatsapp-telefone/status", auth=auth).json()
    assert "setup_ok" not in st and evo.bodies("/instance/create") == [] and evo.bodies("/webhook/set/huda") == []


def test_status_na_cloud_nao_configura_instancia(configure: Callable[..., Settings], client: TestClient,
                                                 fake_bus: FakeBus, evo: FakeEvolution) -> None:
    s = configure(WA_TRANSPORT="cloud")
    evo_open(evo, state="close", instancias=[])
    client.get("/api/whatsapp-telefone/status", auth=("ceo", s.dashboard_password))
    assert evo.bodies("/instance/create") == [] and evo.bodies("/webhook/set/huda") == []


async def test_despachante_obedece_o_redis(configure: Callable[..., Settings], senders: dict[str, list],
                                           fake_bus: FakeBus) -> None:
    configure(WA_TRANSPORT="cloud")
    fake_bus.redis.kv[whatsapp_phone.TRANSPORT_KEY] = "phone"
    assert await channels.whatsapp_send({"channel_user_id": AE, "text": "oi"}) == "id-phone"
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": "Sua cotação", "purpose": "transactional"}
    await channels.dispatch(ev)                         # Brasil: a trava da Cloud API não vale com phone do painel
    assert senders["phone"][-1] == ev and senders["cloud"] == []

    configure(WA_TRANSPORT="phone")
    fake_bus.redis.kv[whatsapp_phone.TRANSPORT_KEY] = "cloud"
    assert await channels.whatsapp_send({"channel_user_id": AE, "text": "oi"}) == "id-cloud"
    assert await whatsapp_phone.effective_transport() == ("cloud", "painel")

    del fake_bus.redis.kv[whatsapp_phone.TRANSPORT_KEY]  # sem escolha no painel: volta ao ambiente
    assert await whatsapp_phone.effective_transport() == ("phone", "ambiente")


async def test_queda_com_phone_do_painel_mantem_phone_e_alerta(configure: Callable[..., Settings],
                                                               fake_bus: FakeBus) -> None:
    configure(WA_TRANSPORT="cloud")
    fake_bus.redis.kv[whatsapp_phone.TRANSPORT_KEY] = "phone"
    await whatsapp_phone.handle_webhook({"event": "connection.update", "data": {"state": "open"}})
    await whatsapp_phone.handle_webhook({"event": "connection.update", "data": {"state": "close", "statusReason": 401}})
    [alerta] = fake_bus.on("alerts")
    assert alerta["severity"] == "high" and "desconectou" in alerta["text"]
    assert fake_bus.redis.kv[whatsapp_phone.TRANSPORT_KEY] == "phone"
    assert await whatsapp_phone.effective_transport() == ("phone", "painel")


# ───────────────────────── responde pelo canal de origem (marca wa_phone:via:<número>) ─────────────────────────

def cloud_payload(number: str = BR) -> dict[str, Any]:
    return {"entry": [{"changes": [{"value": {
        "contacts": [{"wa_id": number, "profile": {"name": "Maria"}}],
        "messages": [{"from": number, "id": "wamid.ABC", "type": "text", "text": {"body": "Oi pelo oficial"}}]}}]}]}


@pytest.fixture
def br_guard(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Registra a trava do Brasil (sem banco)."""
    calls: list[dict[str, Any]] = []

    async def handle(**kw: Any) -> None:
        calls.append(kw)

    monkeypatch.setattr(df, "handle_permanent_failure", handle)
    return calls


async def test_inbound_do_telefone_grava_a_marca_de_origem(settings: Settings, fake_bus: FakeBus) -> None:
    await whatsapp_phone.handle_webhook(upsert({"conversation": "Oi"}))
    key = f"wa_phone:via:{BR}"
    assert whatsapp_phone.via_key(f"+{BR}") == key
    assert fake_bus.redis.kv[key] == "phone" and fake_bus.redis.ttl[key] == 30 * 24 * 3600
    [ev] = fake_bus.on("inbound")
    assert ev["transport"] == "phone"


async def test_numero_marcado_responde_pelo_telefone_sem_trava_br(configure: Callable[..., Settings],
                                                                  senders: dict[str, list], fake_bus: FakeBus,
                                                                  br_guard: list[dict[str, Any]]) -> None:
    s = configure(WA_TRANSPORT="cloud")         # transporte global continua cloud
    await whatsapp_phone.handle_webhook(upsert({"conversation": "Oi"}))
    assert await whatsapp_phone.is_phone() is False and await whatsapp_phone.route_phone(BR) is True
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": "Sua cotação", "purpose": "transactional"}
    assert s.wa_br_delivery_enabled is False and df.br_paused(ev) is True
    await channels.dispatch(ev)
    assert senders["phone"] == [ev] and senders["cloud"] == [] and br_guard == []
    assert await channels.whatsapp_send({"to": BR, "text": "oi"}) == "id-phone"   # sem channel_user_id: usa "to"


async def test_numero_sem_marca_com_cloud_segue_na_cloud_e_trava_br_vale(configure: Callable[..., Settings],
                                                                         senders: dict[str, list], fake_bus: FakeBus,
                                                                         br_guard: list[dict[str, Any]]) -> None:
    configure(WA_TRANSPORT="cloud")
    await whatsapp_phone.handle_webhook(upsert({"conversation": "Oi"}))          # só o BR está marcado
    assert await channels.whatsapp_send({"channel_user_id": AE, "text": "oi"}) == "id-cloud"
    outro_br = "5511900000002"
    ev = {"channel": "whatsapp", "channel_user_id": outro_br, "text": "Sua cotação", "purpose": "transactional"}
    await channels.dispatch(ev)
    assert senders["phone"] == [] and len(senders["cloud"]) == 1
    [trava] = br_guard
    assert trava["category"] == df.CAT_BR_PAUSED and trava["to"] == outro_br


async def test_inbound_pela_cloud_apaga_a_marca(configure: Callable[..., Settings], senders: dict[str, list],
                                                fake_bus: FakeBus, monkeypatch: pytest.MonkeyPatch,
                                                br_guard: list[dict[str, Any]]) -> None:
    configure(WA_TRANSPORT="cloud")
    monkeypatch.setattr(whatsapp, "bus", fake_bus)
    await whatsapp_phone.handle_webhook(upsert({"conversation": "Oi"}))
    assert f"wa_phone:via:{BR}" in fake_bus.redis.kv
    assert await whatsapp.handle_webhook(cloud_payload()) == 1
    assert f"wa_phone:via:{BR}" not in fake_bus.redis.kv
    assert "transport" not in fake_bus.on("inbound")[-1]
    ev = {"channel": "whatsapp", "channel_user_id": BR, "text": "Sua cotação", "purpose": "transactional"}
    await channels.dispatch(ev)                                                   # volta à Cloud API: trava BR vale
    assert senders["phone"] == [] and len(br_guard) == 1


async def test_redis_fora_nao_quebra_inbound_nem_envio(configure: Callable[..., Settings], senders: dict[str, list],
                                                       fake_bus: FakeBus, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(WA_TRANSPORT="cloud")
    fake_bus.redis = BrokenRedis()  # type: ignore[assignment]
    monkeypatch.setattr(whatsapp, "bus", fake_bus)
    assert await whatsapp_phone.handle_webhook(upsert({"conversation": "Oi"})) == 1
    assert await whatsapp.handle_webhook(cloud_payload()) == 1
    assert len(fake_bus.on("inbound")) == 2
    assert await whatsapp_phone.route_phone(BR) is False                         # só o global (cloud)
    assert await channels.whatsapp_send({"channel_user_id": AE, "text": "oi"}) == "id-cloud"
    configure(WA_TRANSPORT="phone")
    assert await whatsapp_phone.route_phone(BR) is True                          # global phone continua valendo
