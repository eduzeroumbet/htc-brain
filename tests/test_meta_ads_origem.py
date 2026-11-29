"""Origem de anúncio (Meta) dos leads no HTC OS: Click to WhatsApp, referral do Instagram/Messenger e Lead Ads (leadgen).

Mesmos dublês de tests/test_htc_os.py (banco, relógio, painel); a Graph API é um httpx.MockTransport: nada sai daqui.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from brain.channels import meta_dm, whatsapp
from brain.core import bus, orchestrator
from brain.integrations import htc_os
from brain.settings import Settings
from tests.test_htc_os import CHAVES, WA, ctx, drenar, novo_lead, token  # noqa: F401 — fixtures

PAGINA = "1253783911161807"
LEADGEN = "1234567890123"
PSID = "7001"
REFERRAL = {"source_id", "ad_id", "headline", "ctwa_clid", "source_type", "source_url"}


class Graph:
    """Graph API falsa: guarda cada GET; `status`/`corpo` = resposta."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.corpo: dict[str, Any] = {
            "id": LEADGEN, "created_time": "2026-11-29T08:59:00+0000", "ad_id": "238000111", "adgroup_id": "238000222",
            "campaign_id": "238000333", "form_id": "555",
            "field_data": [{"name": "full_name", "values": ["Maria Souza"]}, {"name": "phone_number", "values": ["+55 11 99999-8888"]},
                           {"name": "email", "values": ["maria@example.com"]}, {"name": "country", "values": ["br"]},
                           {"name": "quando_pretende_viajar", "values": ["dezembro"]}]}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.corpo)


@pytest.fixture
def meta(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    base = request.getfixturevalue("ctx")
    segredo = "EAAG" + "z" * 40
    for k, v in {"META_PAGE_ID": PAGINA, "META_IG_ACCOUNT_ID": "", "META_DM_CONTAS_EXTRAS": "", "META_PAGE_ACCESS_TOKEN": segredo}.items():
        monkeypatch.setenv(k, v)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setattr(meta_dm, "get_settings", lambda: s)
    graph = Graph()
    monkeypatch.setattr(meta_dm, "_transport", httpx.MockTransport(graph))
    return {**base, "graph": graph, "segredo": segredo}


def wa_payload(**msg: Any) -> dict[str, Any]:
    return {"object": "whatsapp_business_account", "entry": [{"id": "waba", "changes": [{"field": "messages", "value": {
        "contacts": [{"wa_id": WA, "profile": {"name": "Ana"}}],
        "messages": [{"from": WA, "id": "wamid.1", "type": "text", "text": {"body": "Oi, vi o anúncio"}, **msg}]}}]}]}


def leadgen_payload(leadgen_id: str = LEADGEN) -> dict[str, Any]:
    return {"object": "page", "entry": [{"id": PAGINA, "time": 1, "changes": [{"field": "leadgen", "value": {
        "leadgen_id": leadgen_id, "page_id": PAGINA, "form_id": "555", "ad_id": "238000111", "adgroup_id": "238000222",
        "created_time": 1764406740}}]}]}


def inbound(m: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for s, e in m["publicados"] if s == bus.INBOUND]


# ───────────────────────── Click to WhatsApp ─────────────────────────

async def test_ctwa_vai_no_inbound_e_no_evento_lead(meta: dict[str, Any]) -> None:
    ref = {"source_url": "https://fb.me/abc", "source_id": "120210000000", "source_type": "ad", "headline": "Dubai em dezembro",
           "body": "Pacotes", "media_type": "image", "ctwa_clid": "ARAkLk"}
    assert await whatsapp.handle_webhook(wa_payload(referral=ref)) == 1
    (ev,) = inbound(meta)
    assert ev["referral"] == {"source_type": "ad", "source_id": "120210000000", "ad_id": "120210000000",
                              "source_url": "https://fb.me/abc", "headline": "Dubai em dezembro", "ctwa_clid": "ARAkLk"}

    await orchestrator._gravar_referral(ev)                         # o que handle_inbound faz na primeira mensagem
    (lead,) = meta["db"].leads.values()
    lead.update({k: v for k, v in novo_lead(utm={}).items() if k not in ("id", "ad_referral")})
    htc_os.ao_trocar(lead["id"], None, "Oi, vi o anúncio", "Olá!")
    await drenar()
    lead_ev, msg = meta["painel"].corpos()
    assert lead_ev["source"] == "meta_ads" and lead_ev["channel"] == "whatsapp" and lead_ev["external_id"] == f"whatsapp:{WA}"
    assert msg["source"] == "huda" and msg["channel"] == "whatsapp"
    for e in (lead_ev, msg):
        assert set(e) == CHAVES and set(e["referral"]) == REFERRAL
        assert e["referral"] == {"source_id": "120210000000", "ad_id": "120210000000", "headline": "Dubai em dezembro",
                                 "ctwa_clid": "ARAkLk", "source_type": "ad", "source_url": "https://fb.me/abc"}


async def test_referral_que_nao_e_anuncio_nao_vira_origem(meta: dict[str, Any]) -> None:
    ref = {"source_url": "https://instagram.com/p/x", "source_id": "post1", "source_type": "post", "headline": "Post"}
    await whatsapp.handle_webhook(wa_payload(referral=ref))
    assert "referral" not in inbound(meta)[0]


async def test_referral_nao_sobrescreve_o_primeiro(meta: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    gravados: list[dict[str, Any]] = []

    async def gravar(canal: str, cuid: str, ref: dict[str, Any]) -> None:
        gravados.append(ref)

    async def consentimento(event: dict[str, Any], lead: Any) -> bool:
        return True                                                  # para o fluxo logo depois do referral

    monkeypatch.setattr(orchestrator.db, "gravar_referral_anuncio", gravar)
    monkeypatch.setattr(orchestrator, "_handle_consent", consentimento)
    monkeypatch.setattr(orchestrator.registry, "get", lambda nome: None)
    primeiro = {"source_type": "ad", "source_id": "AD1", "ad_id": "AD1"}
    ev = {"channel": "whatsapp", "channel_user_id": WA, "text": "oi", "referral": primeiro}
    await orchestrator.handle_inbound(ev)
    assert gravados == [primeiro]

    meta["db"].add_lead(novo_lead(ad_referral=primeiro))           # o lead já tem a origem: o segundo anúncio não troca
    await orchestrator.handle_inbound({**ev, "referral": {"source_type": "ad", "source_id": "AD2", "ad_id": "AD2"}})
    await orchestrator.handle_inbound({k: v for k, v in ev.items() if k != "referral"})
    assert gravados == [primeiro]


async def test_gravar_referral_mantem_o_primeiro_no_banco_falso(meta: dict[str, Any]) -> None:
    from brain.core import db
    await db.gravar_referral_anuncio("whatsapp", WA, {"source_type": "ad", "ad_id": "AD1"})
    await db.gravar_referral_anuncio("whatsapp", WA, {"source_type": "ad", "ad_id": "AD2"})
    (lead,) = meta["db"].leads.values()
    assert lead["ad_referral"] == {"source_type": "ad", "ad_id": "AD1"}


# ───────────────────────── Instagram / Messenger ─────────────────────────

IG_REF = {"ref": "dubai_dez", "ad_id": "238111", "source": "ADS", "type": "OPEN_THREAD",
          "ads_context_data": {"ad_title": "Dubai de luxo", "photo_url": "https://x/y.jpg"}}


async def test_instagram_referral_na_mensagem(meta: dict[str, Any]) -> None:
    payload = {"object": "instagram", "entry": [{"id": PAGINA, "time": 1, "messaging": [
        {"sender": {"id": PSID}, "recipient": {"id": PAGINA}, "message": {"mid": "m1", "text": "Quero saber", "referral": IG_REF}}]}]}
    assert await meta_dm.handle_webhook(payload) == 1
    (ev,) = inbound(meta)
    assert ev["channel"] == "instagram"
    assert ev["referral"] == {"source_type": "ad", "source_id": "238111", "ad_id": "238111", "headline": "Dubai de luxo",
                              "ref": "dubai_dez", "type": "OPEN_THREAD", "source": "ADS"}

    lead = novo_lead(channel="instagram", channel_user_id=PSID, utm={}, ad_referral=ev["referral"])
    out = htc_os.montar_evento("lead", lead)
    assert out["source"] == "meta_ads" and out["channel"] == "instagram" and out["external_id"] == f"instagram:{PSID}"
    assert out["referral"] == {"source_id": "238111", "ad_id": "238111", "headline": "Dubai de luxo", "ctwa_clid": None,
                               "source_type": "ad", "source_url": None}
    assert htc_os.montar_evento("message", lead)["source"] == "huda"


async def test_messenger_referral_sem_mensagem_fica_no_lead(meta: dict[str, Any]) -> None:
    payload = {"object": "page", "entry": [{"id": PAGINA, "time": 1, "messaging": [
        {"sender": {"id": PSID}, "recipient": {"id": PAGINA}, "timestamp": 1, "referral": IG_REF}]}]}
    assert await meta_dm.handle_webhook(payload) == 0
    assert inbound(meta) == []
    (lead,) = meta["db"].leads.values()
    assert lead["channel"] == "messenger" and lead["channel_user_id"] == PSID and lead["ad_referral"]["ad_id"] == "238111"


# ───────────────────────── sem referral: nada muda ─────────────────────────

async def test_sem_referral_nada_muda(meta: dict[str, Any]) -> None:
    await whatsapp.handle_webhook(wa_payload())
    await meta_dm.handle_webhook({"object": "instagram", "entry": [{"id": PAGINA, "messaging": [
        {"sender": {"id": PSID}, "message": {"mid": "m1", "text": "oi"}}]}]})
    wa, ig = inbound(meta)
    assert wa == {"channel": "whatsapp", "channel_user_id": WA, "display_name": "Ana", "phone": f"+{WA}", "text": "Oi, vi o anúncio",
                  "media_url": None, "message_id": "wamid.1"}
    assert ig == {"channel": "instagram", "channel_user_id": PSID, "text": "oi", "media_url": None, "message_id": "m1"}
    assert meta["db"].leads == {}                                   # nada gravado

    lead = novo_lead(utm={"utm_source": "google"})
    for tipo in ("lead", "message"):
        ev = htc_os.montar_evento(tipo, lead)
        assert ev["source"] == "huda" and ev["referral"] is None and ev["channel"] == "whatsapp"
    assert htc_os.impressao(lead) == htc_os.impressao({**lead, "ad_referral": None})   # impressão de antes: sem reenvio em massa
    assert meta["graph"].requests == []


# ───────────────────────── Lead Ads (leadgen) ─────────────────────────

async def test_leadgen_vai_ao_hub_como_meta_ads(meta: dict[str, Any]) -> None:
    assert await meta_dm.handle_webhook(leadgen_payload()) == 0       # não é mensagem: nada no inbound
    (req,) = meta["graph"].requests
    assert req.method == "GET" and req.url.path == f"/v21.0/{LEADGEN}"
    assert req.url.params["fields"] == "created_time,ad_id,adgroup_id,campaign_id,form_id,field_data"
    assert req.headers["Authorization"] == f"Bearer {meta['segredo']}" and "access_token" not in str(req.url)

    (ev,) = meta["painel"].corpos()
    assert set(ev) == CHAVES
    assert ev["source"] == "meta_ads" and ev["channel"] == "form" and ev["event"] == "lead"
    assert ev["event_id"] == f"leadgen:{LEADGEN}" and ev["external_id"] == f"form:{LEADGEN}"
    assert ev["name"] == "Maria Souza" and ev["phone"] == "+5511999998888" and ev["email"] == "maria@example.com"
    assert ev["country"] == "BR" and ev["market"] == "BR"
    assert ev["referral"]["ad_id"] == "238000111" and ev["referral"]["source_type"] == "ad"
    assert ev["utm"] == {"form_id": "555", "campaign_id": "238000333", "adgroup_id": "238000222"}
    assert ev["summary"] == "quando_pretende_viajar: dezembro"
    assert ev["at"] == "2026-11-29T08:59:00Z"
    assert meta["publicados"] == [] and meta["enviados"] == []      # nenhuma mensagem ao cliente


async def test_leadgen_idempotente(meta: dict[str, Any]) -> None:
    for _ in range(3):                                               # a Meta reentrega o mesmo leadgen_id
        await meta_dm.handle_webhook(leadgen_payload())
    assert len(meta["graph"].requests) == 1 and len(meta["db"].outbox) == 1 and len(meta["painel"].requests) == 1
    await meta_dm.handle_webhook(leadgen_payload("999"))
    assert [r["event_id"] for r in meta["db"].outbox] == [f"leadgen:{LEADGEN}", "leadgen:999"]


async def test_leadgen_erro_da_graph_registrado_sem_segredo(meta: dict[str, Any]) -> None:
    meta["graph"].status = 400
    meta["graph"].corpo = {"error": {"message": f"Invalid token {meta['segredo']}", "type": "OAuthException", "code": 190,
                                     "fbtrace_id": "Abc123"}}
    with capture_logs() as logs:
        assert await meta_dm.handle_webhook(leadgen_payload()) == 0
    (erro,) = [l for l in logs if l["event"] == "meta_leadgen_fetch_failed"]
    assert erro["status"] == 400 and erro["code"] == 190 and erro["fbtrace_id"] == "Abc123" and erro["leadgen_id"] == LEADGEN
    assert meta["segredo"] not in json.dumps(logs, default=str)
    assert meta["db"].outbox == [] and meta["painel"].requests == []
    assert "meta_webhook_unhandled" not in [l["event"] for l in logs]

    meta["graph"].status = 200                                       # falhou antes: a reentrega da Meta tenta de novo
    meta["graph"].corpo = Graph().corpo
    await meta_dm.handle_webhook(leadgen_payload())
    assert len(meta["db"].outbox) == 1


async def test_leadgen_rede_fora_nao_vaza_token(meta: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def cair(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"recusado {request.headers.get('Authorization')}")

    monkeypatch.setattr(meta_dm, "_transport", httpx.MockTransport(cair))
    with capture_logs() as logs:
        await meta_dm.handle_webhook(leadgen_payload())
    assert meta["segredo"] not in json.dumps(logs, default=str) and meta["db"].outbox == []


async def test_leadgen_com_htc_os_desligado_nao_chama_a_graph(meta: dict[str, Any]) -> None:
    meta["configurar"](HTC_OS_URL="")
    await meta_dm.handle_webhook(leadgen_payload())
    assert meta["graph"].requests == [] and meta["db"].outbox == []


async def test_leadgen_id_invalido_e_ignorado(meta: dict[str, Any]) -> None:
    await meta_dm.handle_webhook(leadgen_payload("../me?x=1"))
    assert meta["graph"].requests == [] and meta["db"].outbox == []
