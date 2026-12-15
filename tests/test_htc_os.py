"""Integração com o HTC OS sem rede e sem banco: contrato do JSON, fila com retentativa, integração desligada, ask_team,
resposta da equipe (idempotência, janela de 24 h, descadastro, brief) e a rota com Bearer.

Banco, relógio, Graph API e o próprio HTC OS são dublês (httpx.MockTransport): nada sai daqui.
"""
from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from brain import channels
from brain.core import bus, consent, db
from brain.integrations import htc_os
from brain.settings import Settings

T0 = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
WA = "971500000001"       # número fictício (+971)
CHAVES = {"source", "event", "external_id", "event_id", "channel", "name", "phone", "email", "language", "country", "market",
          "message", "reply", "summary", "stage", "travel", "referral", "utm", "at"}
VIAGEM = {"destination", "start", "end", "dates_text", "adults", "children", "party_description", "purpose", "preferences", "budget"}


@dataclass
class Faixa:   # daterange do asyncpg
    lower: date | None
    upper: date | None
    upper_inc: bool = False
    isempty: bool = False


class Relogio:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t

    def avancar(self, **kw: float) -> None:
        self.t += timedelta(**kw)


def novo_lead(**over: Any) -> dict[str, Any]:
    return {"id": "11111111-1111-1111-1111-111111111111", "channel": "whatsapp", "channel_user_id": WA, "display_name": "Ana",
            "phone": None, "email": "ana@example.com", "language": "pt", "market_code": "BR", "stage": "qualifying",
            "travel_dates": Faixa(date(2026, 12, 20), date(2026, 12, 28)), "pax_adults": 2, "pax_children": 1,
            "occasion": "lua de mel", "segment": "luxury", "budget_usd_min": 5000, "budget_usd_max": 8000, "budget_tier": None,
            "notes": "Resumo interno " * 200,
            "utm": {"ctwa": {"source_id": "s1", "ad_id": "a1", "headline": "Dubai", "ctwa_clid": "c1"}, "attended_by": "huda",
                    "utm_source": "meta"},
            **over}


class FakeDB:
    """Responde só às consultas da integração; SQL inesperado falha o teste."""

    def __init__(self, relogio: Relogio) -> None:
        self.relogio = relogio
        self.outbox: list[dict[str, Any]] = []
        self.replies: dict[str, dict[str, Any]] = {}
        self.leads: dict[str, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.logged: list[tuple[Any, ...]] = []

    def add_lead(self, lead: dict[str, Any]) -> dict[str, Any]:
        self.leads[lead["id"]] = lead
        return lead

    async def fetchrow(self, sql: str, *a: Any) -> dict[str, Any] | None:
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO htc_os_outbox"):
            if any(r["event_id"] == a[0] for r in self.outbox):
                return None
            row = {"id": len(self.outbox) + 1, "event_id": a[0], "event_type": a[1], "external_id": a[2], "fingerprint": a[3],
                   "payload": json.loads(json.dumps(a[4])), "status": "pending", "attempts": 0, "last_error": None,
                   "next_attempt_at": self.relogio(), "locked_until": None, "sent_at": None}
            self.outbox.append(row)
            return {"id": row["id"]}
        if s.startswith("SELECT 1 AS ok FROM htc_os_outbox WHERE event_id = $1"):
            return {"ok": 1} if any(r["event_id"] == a[0] for r in self.outbox) else None
        if s.startswith("SELECT id, fingerprint FROM htc_os_outbox"):
            rows = [r for r in self.outbox if r["external_id"] == a[0] and r["event_type"] == "lead"]
            return {"id": rows[-1]["id"], "fingerprint": rows[-1]["fingerprint"]} if rows else None
        if s.startswith("SELECT * FROM leads WHERE id = $1") or s.startswith("SELECT id FROM leads WHERE id = $1"):
            return self.leads.get(a[0])
        if s.startswith("SELECT * FROM leads WHERE channel = $1 AND channel_user_id = $2"):
            return next((x for x in self.leads.values() if x["channel"] == a[0] and x["channel_user_id"] == a[1]), None)
        if s.startswith("SELECT status, message_id FROM htc_os_replies"):
            r = self.replies.get(a[0])
            return dict(r) if r else None
        if s.startswith("INSERT INTO htc_os_replies"):
            r = self.replies.get(a[0])
            if r and r["status"] != "failed":
                return None
            self.replies[a[0]] = {"request_id": a[0], "lead_id": a[1], "mode": a[2], "author": a[3], "status": "processing",
                                  "message_id": None, "last_error": None}
            return {"request_id": a[0]}
        raise AssertionError(f"SQL inesperado (fetchrow): {s[:100]}")

    async def fetch(self, sql: str, *a: Any) -> list[dict[str, Any]]:
        s = " ".join(sql.split())
        if s.startswith("UPDATE htc_os_outbox SET locked_until = $2 WHERE event_id = $1"):
            event_id, ate, now = a
            rows = [r for r in self.outbox if r["event_id"] == event_id and r["status"] == "pending"
                    and (r["locked_until"] is None or r["locked_until"] < now)]
        elif s.startswith("UPDATE htc_os_outbox SET locked_until = $2 WHERE id IN"):
            now, ate, limite = a
            rows = [r for r in self.outbox if r["status"] == "pending" and r["next_attempt_at"] <= now
                    and (r["locked_until"] is None or r["locked_until"] < now)][:limite]
        elif s.startswith("SELECT DISTINCT ON (direction)"):
            msgs = sorted((m for m in self.messages if m["conversation_id"] == a[0]), key=lambda m: m["created_at"], reverse=True)
            out: dict[str, dict[str, Any]] = {}
            for m in msgs:
                if m["direction"] == "out" or m["author"] == "client":
                    out.setdefault(m["direction"], m)
            return list(out.values())
        else:
            raise AssertionError(f"SQL inesperado (fetch): {s[:100]}")
        for r in rows:
            r["locked_until"] = ate
        return [{k: r[k] for k in ("id", "event_id", "event_type", "payload", "attempts")} for r in rows]

    async def execute(self, sql: str, *a: Any) -> str:
        s = " ".join(sql.split())
        if s.startswith("UPDATE htc_os_outbox SET status = 'sent'"):
            r = self._row(a[0])
            r.update(status="sent", attempts=a[1], sent_at=a[2], last_error=None, locked_until=None)
        elif s.startswith("UPDATE htc_os_outbox SET status = $2"):
            r = self._row(a[0])
            r.update(status=a[1], attempts=a[2], last_error=a[3], next_attempt_at=a[4], locked_until=None)
        elif s.startswith("UPDATE htc_os_replies SET status"):
            self.replies[a[0]].update(status=a[1], message_id=a[2], last_error=a[3])
        elif s.startswith("INSERT INTO leads (channel, channel_user_id, ad_referral)"):   # COALESCE: a primeira fica
            lead = next((x for x in self.leads.values() if x["channel"] == a[0] and x["channel_user_id"] == a[1]), None)
            if lead is None:
                lead = self.add_lead({"id": f"L{len(self.leads) + 1}", "channel": a[0], "channel_user_id": a[1], "ad_referral": None})
            lead["ad_referral"] = lead.get("ad_referral") or json.loads(json.dumps(a[2]))
            return "INSERT 0 1"
        else:
            raise AssertionError(f"SQL inesperado (execute): {s[:100]}")
        return "UPDATE 1"

    def _row(self, id: int) -> dict[str, Any]:
        return next(r for r in self.outbox if r["id"] == id)

    async def open_conversation(self, lead_id: str, channel: str) -> dict[str, Any]:
        return {"id": "c0000000-0000-0000-0000-000000000001", "status": "ai"}

    async def log_message(self, *a: Any, **k: Any) -> None:
        self.logged.append((a, k))

    def eventos(self, tipo: str | None = None) -> list[dict[str, Any]]:
        return [r["payload"] for r in self.outbox if tipo is None or r["event_type"] == tipo]


class Painel:
    """HTC OS falso: guarda cada POST; `falhas` = quantas próximas chamadas respondem 503; `cair` = erro de conexão."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.falhas = 0
        self.cair = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.cair:
            raise httpx.ConnectError(f"recusado (Authorization: {request.headers.get('Authorization')})")
        if self.falhas > 0:
            self.falhas -= 1
            return httpx.Response(503)
        return httpx.Response(202, json={"ok": True})

    def corpos(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def token() -> str:
    return secrets.token_hex(16)


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch, token: str) -> dict[str, Any]:
    relogio = Relogio()
    fdb = FakeDB(relogio)
    painel = Painel()

    def configurar(**env: str) -> Settings:
        values = {"HTC_OS_URL": "https://htc.example.test/", "HTC_OS_HUB_TOKEN": token, **env}
        for k, v in values.items():
            monkeypatch.setenv(k, v)
        s = Settings(_env_file=None)  # type: ignore[call-arg]
        monkeypatch.setattr(htc_os, "get_settings", lambda: s)
        return s

    for name in ("fetch", "fetchrow", "execute", "open_conversation", "log_message"):
        monkeypatch.setattr(db, name, getattr(fdb, name))
    monkeypatch.setattr(htc_os, "agora", relogio)
    monkeypatch.setattr(htc_os, "_transport", httpx.MockTransport(painel))
    sonos: list[float] = []

    async def dormir(s: float) -> None:
        sonos.append(s)

    monkeypatch.setattr(htc_os, "_dormir", dormir)

    estado = {"motivo": None, "janela": True}

    async def motivo(lead_id: Any, canal: str) -> str | None:
        return estado["motivo"]

    async def janela(lead_id: Any, canal: str, horas: int) -> bool:
        assert horas == 24
        return estado["janela"]

    monkeypatch.setattr(consent, "motivo_bloqueio_marketing", motivo)
    monkeypatch.setattr(consent, "dentro_da_janela", janela)

    enviados: list[dict[str, Any]] = []

    async def wa_send(event: dict[str, Any]) -> str:
        enviados.append(event)
        return f"wamid.{len(enviados)}"

    monkeypatch.setitem(channels.SENDERS, "whatsapp", wa_send)
    publicados: list[tuple[str, dict[str, Any]]] = []

    async def publish(stream: str, event: dict[str, Any]) -> str:
        publicados.append((stream, event))
        return f"{len(publicados)}-0"

    monkeypatch.setattr(bus, "publish", publish)
    configurar()
    return {"db": fdb, "painel": painel, "relogio": relogio, "configurar": configurar, "sonos": sonos, "estado": estado,
            "enviados": enviados, "publicados": publicados}


async def drenar() -> None:
    while htc_os._tarefas:
        await asyncio.gather(*list(htc_os._tarefas))


# ───────────────────────── contrato ─────────────────────────

async def test_contrato_do_json_enviado(ctx: dict[str, Any], token: str) -> None:
    lead = ctx["db"].add_lead(novo_lead())
    ctx["db"].messages.append({"conversation_id": "conv1", "direction": "in", "author": "client", "body": "Oi", "created_at": T0})
    htc_os.ao_trocar(lead["id"], "conv1", "Quero ir em dezembro " + "x" * 5000, "Perfeito, " + "y" * 5000)
    await drenar()

    reqs = ctx["painel"].requests
    assert [str(r.url) for r in reqs] == ["https://htc.example.test/api/hub/ingest"] * 2
    for r in reqs:
        assert r.method == "POST"
        assert r.headers["Authorization"] == f"Bearer {token}"
        assert r.headers["X-HTC"] == "1"
        assert r.headers["Content-Type"] == "application/json"
    lead_ev, msg = ctx["painel"].corpos()
    assert lead_ev["event"] == "lead" and msg["event"] == "message"
    assert lead_ev["source"] == "meta_ads" and msg["source"] == "huda"   # ctwa com ad_id: o lead veio de anúncio
    for ev in (lead_ev, msg):
        assert set(ev) == CHAVES                      # sem "handoff" fora de handoff/human_request
        assert set(ev["travel"]) == VIAGEM
        assert ev["channel"] == "whatsapp"
        assert ev["external_id"] == f"whatsapp:{WA}"
        assert ev["phone"] == f"+{WA}" and ev["country"] == "AE" and ev["market"] == "BR"
        assert ev["name"] == "Ana" and ev["email"] == "ana@example.com" and ev["language"] == "pt" and ev["stage"] == "qualifying"
        assert ev["at"] == "2026-11-29T09:00:00Z"
        assert ev["referral"] == {"source_id": "s1", "ad_id": "a1", "headline": "Dubai", "ctwa_clid": "c1", "source_type": None,
                                  "source_url": None}
        assert ev["utm"] == {"utm_source": "meta"}
        assert len(ev["summary"]) == 1500
    assert lead_ev["event_id"] != msg["event_id"]
    assert msg["travel"] == {"destination": None, "start": "2026-12-20", "end": "2026-12-27", "dates_text": "20/12/2026 – 27/12/2026",
                             "adults": 2, "children": 1, "party_description": "2 adulto(s), 1 criança(s)", "purpose": "lua de mel",
                             "preferences": "luxury", "budget": "USD 5,000–8,000"}
    assert len(msg["message"]) == 4000 and msg["message"].startswith("Quero ir")
    assert len(msg["reply"]) == 4000 and msg["reply"].startswith("Perfeito")
    assert all(r["status"] == "sent" and r["attempts"] == 1 for r in ctx["db"].outbox)


async def test_lead_so_vai_quando_o_perfil_muda(ctx: dict[str, Any]) -> None:
    lead = ctx["db"].add_lead(novo_lead())
    for _ in range(3):
        htc_os.ao_trocar(lead["id"], None, "oi", "olá")
        await drenar()
    assert len(ctx["db"].eventos("lead")) == 1 and len(ctx["db"].eventos("message")) == 3
    lead["pax_adults"] = 4                                       # perfil mudou
    htc_os.ao_trocar(lead["id"], None, "seremos 4", "anotado")
    await drenar()
    leads = ctx["db"].eventos("lead")
    assert len(leads) == 2 and leads[-1]["travel"]["adults"] == 4


async def test_handoff_leva_gatilho_e_acao_sugerida(ctx: dict[str, Any]) -> None:
    lead = ctx["db"].add_lead(novo_lead())
    ctx["db"].messages += [
        {"conversation_id": "conv1", "direction": "in", "author": "client", "body": "quero falar com alguém", "created_at": T0},
        {"conversation_id": "conv1", "direction": "out", "author": "ai:consultant", "body": "Claro, já aviso a equipe.",
         "created_at": T0 + timedelta(seconds=5)}]
    htc_os.ao_transbordar(lead["id"], "conv1", ref="handoff_event:e1", trigger="human_request")
    htc_os.ao_transbordar(lead["id"], "conv1", ref="escalation:x9", trigger="payment_threshold", severity="high",
                          suggested_action="Ligar para o cliente", summary="Quer pagar USD 20 mil")
    await drenar()
    a, b = ctx["painel"].corpos()
    assert set(a) == CHAVES | {"handoff"}
    assert a["event"] == "handoff" and a["event_id"] == "handoff:handoff_event:e1"
    assert a["handoff"] == {"trigger": "human_request", "severity": "medium", "suggested_action": htc_os.ACAO_TRANSBORDO["human_request"],
                            "question": None}
    assert a["message"] == "quero falar com alguém" and a["reply"] == "Claro, já aviso a equipe."
    assert b["handoff"] == {"trigger": "payment_threshold", "severity": "high", "suggested_action": "Ligar para o cliente", "question": None}
    assert b["summary"] == "Quer pagar USD 20 mil"


async def test_registrar_transbordo_novo_dispara_evento(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from brain.core import handoff
    chamadas: list[tuple[Any, ...]] = []
    monkeypatch.setattr(htc_os, "ao_transbordar", lambda *a, **k: chamadas.append((a, k)))
    linhas = iter([{"id": "e1", "status": "open", "occurrence_count": 1, "novo": True},
                   {"id": "e1", "status": "open", "occurrence_count": 2, "novo": False}])

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any]:
        assert "INSERT INTO handoff_events" in sql
        return next(linhas)

    monkeypatch.setattr(db, "fetchrow", fetchrow)
    det = {"trigger": "complaint", "detected_by": "keyword", "language": "pt", "details": {}}
    await handoff.registrar("conv1", "L1", det)
    await handoff.registrar("conv1", "L1", det)                  # repetição: só soma ocorrência, sem novo evento
    assert chamadas == [(("L1", "conv1"), {"ref": "handoff_event:e1", "trigger": "complaint"})]


# ───────────────────────── fila ─────────────────────────

async def test_retenta_na_mesma_rodada_com_espera_crescente(ctx: dict[str, Any]) -> None:
    lead = ctx["db"].add_lead(novo_lead())
    ctx["painel"].falhas = 2
    ok = await htc_os.publicar(htc_os.montar_evento("message", lead, message="oi", reply="olá"))
    assert ok and ctx["sonos"] == [1.0, 2.0]
    (row,) = ctx["db"].outbox
    assert row["status"] == "sent" and row["attempts"] == 3 and len(ctx["painel"].requests) == 3


async def test_falha_fica_na_fila_e_o_scheduler_reenvia(ctx: dict[str, Any]) -> None:
    lead = ctx["db"].add_lead(novo_lead())
    ctx["painel"].falhas = 3
    ev = htc_os.montar_evento("message", lead, message="oi", reply="olá")
    assert await htc_os.publicar(ev) is False
    (row,) = ctx["db"].outbox
    assert row["status"] == "pending" and row["attempts"] == 3 and row["last_error"] == "HTTP 503"
    assert row["next_attempt_at"] == T0 + timedelta(seconds=60) and row["locked_until"] is None

    assert await htc_os.reprocessar() == {"sent": 0, "failed": 0}   # ainda não venceu a espera
    ctx["relogio"].avancar(seconds=61)
    assert await htc_os.reprocessar() == {"sent": 1, "failed": 0}
    assert row["status"] == "sent" and row["attempts"] == 4
    assert [c["event_id"] for c in ctx["painel"].corpos()] == [ev["event_id"]] * 4   # mesmo event_id: o painel deduplica
    assert await htc_os.publicar(ev) is False                        # idempotente: event_id repetido não volta para a fila
    assert len(ctx["db"].outbox) == 1 and len(ctx["painel"].requests) == 4


async def test_espera_entre_rodadas_cresce_e_esgota_em_dead(ctx: dict[str, Any]) -> None:
    lead = ctx["db"].add_lead(novo_lead())
    ctx["painel"].falhas = 10_000
    await htc_os.publicar(htc_os.montar_evento("message", lead, message="oi", reply="olá"))
    (row,) = ctx["db"].outbox
    esperas = [row["next_attempt_at"] - ctx["relogio"]()]
    while row["status"] == "pending":
        ctx["relogio"].t = row["next_attempt_at"]
        await htc_os.reprocessar()
        esperas.append(row["next_attempt_at"] - ctx["relogio"]())
    assert row["status"] == "dead" and row["attempts"] == htc_os.MAX_TENTATIVAS
    assert [int(e.total_seconds()) for e in esperas[:5]] == [60, 120, 240, 480, 960]
    assert max(esperas[:-1]) <= timedelta(seconds=htc_os.REPROCESSO_MAX_S)
    assert await htc_os.reprocessar() == {"sent": 0, "failed": 0}     # dead não volta sozinho


async def test_falha_de_envio_nao_vaza_token_nem_levanta(ctx: dict[str, Any], token: str) -> None:
    from structlog.testing import capture_logs
    lead = ctx["db"].add_lead(novo_lead())
    ctx["painel"].cair = True
    with capture_logs() as logs:
        htc_os.ao_trocar(lead["id"], None, "oi", "olá")             # não levanta, não espera
        await drenar()
    assert ctx["db"].outbox and all(r["status"] == "pending" for r in ctx["db"].outbox)
    assert all(token not in (r["last_error"] or "") for r in ctx["db"].outbox)
    assert token not in json.dumps(logs, default=str)


async def test_banco_fora_nao_derruba_o_atendimento(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    async def quebrado(*a: Any, **k: Any) -> Any:
        raise ConnectionError("postgres fora")

    monkeypatch.setattr(db, "fetchrow", quebrado)
    assert await htc_os.publicar(htc_os.montar_evento("message", novo_lead(), message="oi", reply="olá")) is False
    htc_os.ao_trocar("L1", None, "oi", "olá")
    await drenar()


# ───────────────────────── desligado ─────────────────────────

async def test_integracao_desligada_sem_url(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    ctx["configurar"](HTC_OS_URL="")
    criadas: list[Any] = []
    monkeypatch.setattr(htc_os, "_em_segundo_plano", lambda coro, nome: (criadas.append(nome), coro.close()))
    lead = ctx["db"].add_lead(novo_lead())
    assert htc_os.enabled() is False
    htc_os.ao_trocar(lead["id"], None, "oi", "olá")
    htc_os.ao_transbordar(lead["id"], "conv1", ref="handoff_event:e1", trigger="complaint")
    assert htc_os.pedir_equipe(lead["id"], "conv1", "Tem quarto?", "") is None
    assert await htc_os.reprocessar() == {"sent": 0, "failed": 0}
    assert criadas == [] and ctx["db"].outbox == [] and ctx["painel"].requests == []


# ───────────────────────── ask_team ─────────────────────────


async def _chamar(ferramenta: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Com o SDK real, @tool devolve um SdkMcpTool (a função fica em .handler); no stub dos testes, a própria função."""
    fn = getattr(ferramenta, "handler", ferramenta)
    return await fn(args)

async def test_ask_team_gera_human_request(ctx: dict[str, Any]) -> None:
    from brain.tools import handoff as tools_handoff
    lead = ctx["db"].add_lead(novo_lead())
    out = await _chamar(tools_handoff.ask_team, {"lead_id": lead["id"], "conversation_id": "conv1",
                                        "question": "Atlantis tem quarto família de 20 a 27/12? Qual o preço?",
                                        "context": "2 adultos + 1 criança de 6 anos, lua de mel"})
    await drenar()
    res = json.loads(out["content"][0]["text"])
    assert res["request_id"].startswith("hr_")
    instr = res["client_instruction"].lower()
    assert "equipe" in instr and "prazo" in instr
    assert not any(p in instr for p in (" ia ", "inteligência artificial", "robô", "bot ", "assistente virtual"))
    (ev,) = ctx["painel"].corpos()
    assert ev["event"] == "human_request" and ev["event_id"] == res["request_id"]   # o painel responde com este request_id
    assert set(ev) == CHAVES | {"handoff"}
    assert ev["handoff"]["trigger"] == "ask_team" and ev["handoff"]["question"].startswith("Atlantis tem quarto")
    assert ev["summary"] == "2 adultos + 1 criança de 6 anos, lua de mel"


async def test_ask_team_desligado_avisa_a_equipe_pelo_transbordo(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from brain.core import handoff
    from brain.tools import handoff as tools_handoff
    ctx["configurar"](HTC_OS_URL="")
    lead = ctx["db"].add_lead(novo_lead())
    registros: list[tuple[Any, ...]] = []
    alertas: list[str] = []

    async def registrar(conv: str, lead_id: str, det: dict[str, Any]) -> dict[str, Any]:
        registros.append((conv, lead_id, det["trigger"]))
        return {"id": "e7", "novo": True, "status": "open"}

    monkeypatch.setattr(handoff, "registrar", registrar)
    monkeypatch.setattr(handoff, "alertar_em_segundo_plano", alertas.append)
    out = await _chamar(tools_handoff.ask_team, {"lead_id": lead["id"], "conversation_id": "conv1", "question": "Preço do iate?", "context": ""})
    assert json.loads(out["content"][0]["text"])["request_id"] is None
    assert registros == [("conv1", lead["id"], "human_request")] and alertas == ["e7"]
    assert ctx["painel"].requests == []


def test_consultor_pode_usar_ask_team() -> None:
    from brain.agents.consultant import ConsultantAgent
    assert "mcp__handoff__ask_team" in ConsultantAgent.allowed


# ───────────────────────── resposta da equipe ─────────────────────────

def corpo(**over: Any) -> dict[str, Any]:
    return {"request_id": "r1", "external_id": f"whatsapp:{WA}", "phone": f"+{WA}", "text": "Tem sim: USD 900/noite.",
            "author": "Fatima", "mode": "send", **over}


async def test_send_envia_registra_como_huda_e_devolve_message_event(ctx: dict[str, Any]) -> None:
    lead = ctx["db"].add_lead(novo_lead())
    status, out = await htc_os.responder(corpo())
    await drenar()
    assert (status, out) == (200, {"ok": True, "message_id": "wamid.1"})
    (ev,) = ctx["enviados"]
    assert ev["channel_user_id"] == WA and ev["text"] == "Tem sim: USD 900/noite." and ev["author"] == "ai:consultant"
    ((args, kw),) = ctx["db"].logged
    assert args[1:] == ("out", "ai:consultant", "Tem sim: USD 900/noite.") and kw == {"channel_message_id": "wamid.1"}
    assert ctx["db"].replies["r1"]["status"] == "sent" and ctx["db"].replies["r1"]["lead_id"] == lead["id"]
    msg = ctx["db"].eventos("message")
    assert len(msg) == 1 and msg[0]["reply"] == "Tem sim: USD 900/noite."


async def test_reply_idempotente_por_request_id(ctx: dict[str, Any]) -> None:
    ctx["db"].add_lead(novo_lead())
    primeiro = await htc_os.responder(corpo())
    segundo = await htc_os.responder(corpo())
    terceiro = await htc_os.responder(corpo(text="outro texto"))
    await drenar()
    assert primeiro == (200, {"ok": True, "message_id": "wamid.1"})
    assert segundo == terceiro == (200, {"ok": True, "message_id": "wamid.1", "duplicate": True})
    assert len(ctx["enviados"]) == 1 and len(ctx["db"].logged) == 1


async def test_reply_em_andamento_nao_envia_de_novo(ctx: dict[str, Any]) -> None:
    ctx["db"].add_lead(novo_lead())
    ctx["db"].replies["r1"] = {"request_id": "r1", "status": "processing", "message_id": None}
    assert await htc_os.responder(corpo()) == (409, {"error": "em_andamento"})
    assert ctx["enviados"] == []


async def test_reply_que_falhou_pode_ser_reenviado(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    ctx["db"].add_lead(novo_lead())

    async def wa_fora(event: dict[str, Any]) -> str:
        raise httpx.ConnectError("graph fora")

    monkeypatch.setitem(channels.SENDERS, "whatsapp", wa_fora)
    assert await htc_os.responder(corpo()) == (502, {"error": "falha_no_envio"})
    assert ctx["db"].replies["r1"]["status"] == "failed"
    enviados: list[dict[str, Any]] = []

    async def wa_ok(event: dict[str, Any]) -> str:
        enviados.append(event)
        return "wamid.ok"

    monkeypatch.setitem(channels.SENDERS, "whatsapp", wa_ok)
    assert await htc_os.responder(corpo()) == (200, {"ok": True, "message_id": "wamid.ok"})
    await drenar()
    assert len(enviados) == 1


async def test_fora_da_janela_de_24h_nao_envia(ctx: dict[str, Any]) -> None:
    ctx["db"].add_lead(novo_lead())
    ctx["estado"]["janela"] = False
    assert await htc_os.responder(corpo()) == (409, {"error": "fora_da_janela_24h"})
    assert await htc_os.responder(corpo(mode="brief")) == (409, {"error": "fora_da_janela_24h"})
    assert ctx["enviados"] == [] and ctx["publicados"] == [] and ctx["db"].replies == {}
    ctx["estado"]["janela"] = True                                   # o cliente voltou a escrever: o mesmo request_id pode ir
    assert (await htc_os.responder(corpo()))[0] == 200
    await drenar()


@pytest.mark.parametrize("motivo", ["consentimento_revogado", "marketing_suspenso", "revogado_em_outro_canal"])
async def test_descadastrado_nao_recebe(ctx: dict[str, Any], motivo: str) -> None:
    ctx["db"].add_lead(novo_lead())
    ctx["estado"]["motivo"] = motivo
    assert await htc_os.responder(corpo()) == (409, {"error": "descadastrado"})
    assert await htc_os.responder(corpo(mode="brief")) == (409, {"error": "descadastrado"})
    assert ctx["enviados"] == [] and ctx["publicados"] == []


async def test_sem_registro_de_consentimento_de_marketing_ainda_recebe_resposta(ctx: dict[str, Any]) -> None:
    ctx["db"].add_lead(novo_lead())
    ctx["estado"]["motivo"] = "sem_registro_de_consentimento"       # nunca pediu descadastro: atendimento segue
    assert (await htc_os.responder(corpo()))[0] == 200
    await drenar()


async def test_brief_vai_para_o_consultor_sem_enviar_direto(ctx: dict[str, Any]) -> None:
    lead = ctx["db"].add_lead(novo_lead())
    status, out = await htc_os.responder(corpo(mode="brief", request_id="r2", text="Atlantis ok, USD 900/noite, café incluso"))
    assert (status, out) == (200, {"ok": True, "message_id": None, "queued": True})
    assert ctx["enviados"] == []
    assert ctx["publicados"] == [(bus.TASKS, {"agent": "consultant", "task": "team_brief", "lead_id": lead["id"],
                                              "text": "Atlantis ok, USD 900/noite, café incluso"})]
    assert ctx["db"].replies["r2"]["status"] == "queued"
    assert (await htc_os.responder(corpo(mode="brief", request_id="r2")))[1]["duplicate"] is True
    assert len(ctx["publicados"]) == 1


async def test_busca_pelo_telefone_quando_nao_vem_external_id(ctx: dict[str, Any]) -> None:
    ctx["db"].add_lead(novo_lead())
    body = corpo()
    body.pop("external_id")
    assert (await htc_os.responder(body))[0] == 200
    await drenar()


@pytest.mark.parametrize("over,erro", [
    ({"request_id": ""}, (400, {"error": "corpo_invalido"})),
    ({"text": "  "}, (400, {"error": "corpo_invalido"})),
    ({"mode": "broadcast"}, (400, {"error": "corpo_invalido"})),
    ({"external_id": "telegram:123"}, (400, {"error": "canal_nao_suportado"})),
    ({"external_id": "whatsapp:999"}, (404, {"error": "contato_nao_encontrado"})),
])
async def test_corpo_invalido(ctx: dict[str, Any], over: dict[str, Any], erro: tuple[int, dict[str, Any]]) -> None:
    ctx["db"].add_lead(novo_lead())
    assert await htc_os.responder(corpo(**over)) == erro
    assert ctx["enviados"] == []


async def test_team_brief_usa_o_fluxo_do_consultor(monkeypatch: pytest.MonkeyPatch) -> None:
    from brain.agents import consultant as consultant_mod
    lead = novo_lead()

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        if "FROM leads WHERE id" in sql:
            return lead
        if "m.direction = 'in'" in sql:
            return {"body": "Tem quarto família no Atlantis?"}
        raise AssertionError(sql)

    monkeypatch.setattr(consultant_mod.db, "fetchrow", fetchrow)
    agent = consultant_mod.ConsultantAgent.__new__(consultant_mod.ConsultantAgent)
    chamadas: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def handle_inbound(event: dict[str, Any], triage: dict[str, Any]) -> None:
        chamadas.append((event, triage))

    monkeypatch.setattr(agent, "handle_inbound", handle_inbound, raising=False)
    await agent.team_brief(lead["id"], "Tem sim, USD 900/noite")
    ((ev, tri),) = chamadas
    assert ev["team_brief"] == "Tem sim, USD 900/noite" and ev["text"] == "Tem quarto família no Atlantis?"
    assert ev["channel"] == "whatsapp" and ev["channel_user_id"] == WA
    assert tri == {"market_code": "BR", "language": "pt", "intent": "team_brief"}


# ───────────────────────── rota HTTP ─────────────────────────

@pytest.fixture
def client() -> TestClient:
    from brain import main
    return TestClient(main.app)   # sem `with`: não sobe banco, workers nem scheduler


@pytest.mark.parametrize("header", [None, "", "Bearer ", "Bearer errado", "Basic xyz", "token-sem-esquema"])
def test_rota_recusa_sem_bearer_valido(ctx: dict[str, Any], client: TestClient, header: str | None) -> None:
    headers = {} if header is None else {"Authorization": header}
    r = client.post("/webhooks/htc-os/reply", json=corpo(), headers=headers)
    assert r.status_code == 401 and ctx["enviados"] == []


def test_rota_sem_token_configurado_recusa_tudo(ctx: dict[str, Any], client: TestClient) -> None:
    ctx["configurar"](HTC_OS_HUB_TOKEN="")
    r = client.post("/webhooks/htc-os/reply", json=corpo(), headers={"Authorization": "Bearer "})
    assert r.status_code == 401


def test_rota_com_bearer_responde_no_contrato(ctx: dict[str, Any], client: TestClient, token: str,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(htc_os, "ao_trocar", lambda *a, **k: None)   # o evento "message" já é coberto acima
    ctx["db"].add_lead(novo_lead())
    h = {"Authorization": f"Bearer {token}"}
    r = client.post("/webhooks/htc-os/reply", json=corpo(), headers=h)
    assert r.status_code == 200 and r.json() == {"ok": True, "message_id": "wamid.1"}
    ctx["estado"]["janela"] = False
    r = client.post("/webhooks/htc-os/reply", json=corpo(request_id="r9"), headers=h)
    assert r.status_code == 409 and r.json() == {"error": "fora_da_janela_24h"}
    r = client.post("/webhooks/htc-os/reply", content=b"[1,2]", headers={**h, "content-type": "application/json"})
    assert r.status_code == 400
