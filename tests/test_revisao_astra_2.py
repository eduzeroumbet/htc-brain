"""Segunda revisão (apontamentos 1001–1020): cada teste reproduz o defeito e trava a correção. Sem rede, sem Postgres e sem
Redis: banco, bus, agentes e provedores são dublês."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import types
from typing import Any

import pytest
import structlog

from brain import channels, main
from brain.agents import consultant as cons_mod
from brain.agents import finance as fin_mod
from brain.agents.booking_payments import BookingPaymentsAgent
from brain.agents.concierge import ConciergeAgent
from brain.agents.consultant import ConsultantAgent
from brain.agents.finance import FinanceAgent
from brain.channels import delivery_failures as df
from brain.channels import email as email_ch
from brain.channels import meta_dm, webchat, whatsapp, whatsapp_phone
from brain.core import agent_base, bus, db, scheduler
from brain.core.agent_base import AgentResult
from brain.core.lease import Lease
from brain.integrations import htc_os
from brain.settings import Settings
from tests.test_htc_os import corpo, ctx, novo_lead, token  # noqa: F401 — fixtures do painel HTC OS

LEAD_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
LEAD_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
ISSUE = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
DESTINOS = {LEAD_A: {"id": LEAD_A, "channel": "whatsapp", "channel_user_id": "971500000001"},
            LEAD_B: {"id": LEAD_B, "channel": "telegram", "channel_user_id": "tg-b"}}


class Mundo:
    """Banco e bus dublês para os agentes: guarda o que foi publicado e executado."""

    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.ordem: list[str] = []
        self.rate_ok = True
        self.texto = ""

    def outbound(self) -> list[dict[str, Any]]:
        return [e for s, e in self.published if s == bus.OUTBOUND]


@pytest.fixture
def mundo(monkeypatch: pytest.MonkeyPatch) -> Mundo:
    m = Mundo()

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        if "FROM leads WHERE id = $1" in sql:
            return DESTINOS.get(a[0])
        return {"n": 1}

    async def execute(sql: str, *a: Any) -> str:
        m.executed.append((" ".join(sql.split()), a))
        m.ordem.append("execute")
        return "UPDATE 1"

    async def publish(stream: str, event: dict[str, Any]) -> str:
        m.published.append((stream, event))
        m.ordem.append("publish")
        return "1-0"

    async def rate_limit(key: str, limit: int, window_s: int) -> bool:
        return m.rate_ok

    monkeypatch.setattr(db, "fetchrow", fetchrow)
    monkeypatch.setattr(db, "execute", execute)
    monkeypatch.setattr(bus, "publish", publish)
    monkeypatch.setattr(bus, "rate_limit", rate_limit)
    return m


def _run_com(monkeypatch: pytest.MonkeyPatch, cls: type, m: Mundo, prompts: list[str]) -> None:
    async def run(self: Any, prompt: str, **k: Any) -> AgentResult:
        prompts.append(prompt)
        return AgentResult(text=m.texto)

    monkeypatch.setattr(cls, "run", run)


# ───────────────────────── 1001 / 1002 — resolução de problemas ─────────────────────────

async def test_1001_client_informed_so_depois_do_envio_e_pelo_codigo(mundo: Mundo, monkeypatch: pytest.MonkeyPatch) -> None:
    prompts: list[str] = []
    _run_com(monkeypatch, BookingPaymentsAgent, mundo, prompts)
    mundo.texto = 'tabela\nMENSAGENS: ' + json.dumps([{"issue_id": ISSUE, "lead_id": LEAD_A, "text": "Seu ingresso foi reemitido."}])
    await BookingPaymentsAgent().resolve_issues()
    assert "client_informed=true" not in prompts[0]
    assert [e["text"] for e in mundo.outbound()] == ["Seu ingresso foi reemitido."]
    (sql, args), = mundo.executed
    assert sql.startswith("UPDATE issues SET client_informed = true") and args == (ISSUE, LEAD_A)
    assert mundo.ordem == ["publish", "execute"]


async def test_1001_json_invalido_ou_limite_nao_marca_informado_e_fica_no_log(mundo: Mundo, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_com(monkeypatch, BookingPaymentsAgent, mundo, [])
    mundo.texto = 'MENSAGENS: [{"issue_id": "x", "lead_id": "y", "text": "oi",}]'       # vírgula sobrando
    with structlog.testing.capture_logs() as logs:
        await BookingPaymentsAgent().resolve_issues()
    assert mundo.published == [] and mundo.executed == []
    assert [x["event"] for x in logs if x["log_level"] == "error"] == ["issue_messages_invalid_json"]

    mundo.rate_ok = False
    mundo.texto = "MENSAGENS: " + json.dumps([{"issue_id": ISSUE, "lead_id": LEAD_A, "text": "oi"}])
    with structlog.testing.capture_logs() as logs:
        await BookingPaymentsAgent().resolve_issues()
    assert mundo.published == [] and mundo.executed == []
    assert [(x["event"], x["reason"]) for x in logs if x["log_level"] == "error"] == [("issue_message_dropped", "limite_de_mensagens")]


async def test_1002_destino_vem_do_banco_e_campos_extras_sao_ignorados(mundo: Mundo, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_com(monkeypatch, BookingPaymentsAgent, mundo, [])
    mundo.texto = "MENSAGENS: " + json.dumps([
        # lead de A com o número de B e campos que mudariam o envio
        {"lead_id": LEAD_A, "channel": "telegram", "channel_user_id": "tg-b", "text": "Dados da reserva de A",
         "document_url": "https://exemplo.test/x.pdf", "purpose": "session_reply", "template": "t"},
        {"lead_id": "nao-e-uuid", "channel": "whatsapp", "channel_user_id": "971599999999", "text": "sem lead"},
    ])
    await BookingPaymentsAgent().resolve_issues()
    assert mundo.outbound() == [{"lead_id": LEAD_A, "channel": "whatsapp", "channel_user_id": "971500000001",
                                 "text": "Dados da reserva de A", "author": "ai:operations"}]


async def test_1002_concierge_destino_vem_do_banco(mundo: Mundo, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_com(monkeypatch, ConciergeAgent, mundo, [])
    mundo.texto = json.dumps([{"lead_id": LEAD_B, "channel": "whatsapp", "channel_user_id": "971500000001",
                               "text": "Seu transfer sai 9h do lobby.", "document_url": "https://exemplo.test/x.pdf"}])
    await ConciergeAgent().in_trip_sweep()
    assert mundo.outbound() == [{"lead_id": LEAD_B, "channel": "telegram", "channel_user_id": "tg-b",
                                 "text": "Seu transfer sai 9h do lobby.", "author": "ai:concierge"}]


# ───────────────────────── 1003 — oferta comercial separada e marcada como marketing ─────────────────────────

async def test_1003_sugestao_de_viagem_sai_como_marketing(mundo: Mundo, monkeypatch: pytest.MonkeyPatch) -> None:
    prompts: list[str] = []
    _run_com(monkeypatch, ConciergeAgent, mundo, prompts)
    mundo.texto = json.dumps([{"lead_id": LEAD_A, "text": "Obrigada pela viagem! Pode avaliar a experiência?"},
                              {"lead_id": LEAD_A, "text": "Que tal Abu Dhabi na próxima?", "marketing": True},
                              {"lead_id": LEAD_A, "text": "Outra", "purpose": "transactional", "marketing": "false"}])
    await ConciergeAgent().in_trip_sweep()
    assert [e.get("purpose") for e in mundo.outbound()] == [None, "marketing", None]
    assert "item SEPARADO" in prompts[0] and "avaliação + 1 sugestão" not in prompts[0]


# ───────────────────────── 1004 — nova tentativa durável ─────────────────────────

async def test_1004_retry_do_consultor_vai_para_o_bus_e_nao_para_tarefa_em_memoria(monkeypatch: pytest.MonkeyPatch) -> None:
    agendados: list[tuple[str, dict[str, Any], float]] = []

    async def schedule_retry(stream: str, event: dict[str, Any], delay_s: float) -> None:
        agendados.append((stream, event, delay_s))

    monkeypatch.setattr(bus, "schedule_retry", schedule_retry)
    antes = len(asyncio.all_tasks())
    await ConsultantAgent()._schedule_retry({"channel": "whatsapp", "text": "oi", "system_notes": ["n"]}, 1)
    await ConsultantAgent()._schedule_retry({"channel": "whatsapp", "text": "oi"}, 2)
    assert agendados == [(bus.INBOUND, {"channel": "whatsapp", "text": "oi", "retry": 1}, 120),
                         (bus.INBOUND, {"channel": "whatsapp", "text": "oi", "retry": 2}, 600)]
    assert len(asyncio.all_tasks()) == antes and not hasattr(cons_mod, "_tarefas")


# ───────────────────────── 1005 — balcão de propostas ─────────────────────────

QUOTE = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


@pytest.fixture
def balcao(monkeypatch: pytest.MonkeyPatch, mundo: Mundo) -> dict[str, Any]:
    st: dict[str, Any] = {"claims": 1, "finish": [], "tools": [], "result": AgentResult(text="")}

    async def claim(_db: Any, owner: str, ttl: int) -> Lease | None:
        if st["claims"] <= 0:
            return None
        st["claims"] -= 1
        return Lease("req-00000001", owner, 1)

    async def finish(_db: Any, ls: Lease, status: str, quote_id: str | None = None) -> bool:
        st["finish"].append((status, quote_id))
        return True

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        return {"id": "req-00000001", "lead_id": LEAD_A, "conversation_id": None, "channel": "whatsapp",
                "channel_user_id": "971500000001", "market_code": "BR", "summary": "Lua de mel em dezembro", "minutes_left": 12.0}

    async def run(self: Any, prompt: str, **k: Any) -> AgentResult:
        return st["result"]

    async def call_tool(ferramenta: Any, args: dict[str, Any]) -> dict[str, Any]:
        st["tools"].append((ferramenta, args))
        return {}

    monkeypatch.setattr(cons_mod.lease, "claim", claim)
    monkeypatch.setattr(cons_mod.lease, "finish", finish)
    monkeypatch.setattr(db, "fetchrow", fetchrow)
    monkeypatch.setattr(ConsultantAgent, "run", run)
    monkeypatch.setattr(cons_mod, "call_tool", call_tool)
    return st


@pytest.mark.parametrize("result", [
    AgentResult(text="", status="timeout", error="sem resposta em 240s"),
    AgentResult(text="", status="budget_exceeded", error="orçamento"),
    AgentResult(text="não é json"),
    AgentResult(text=json.dumps({"status": "sent", "message": "", "quote_id": QUOTE})),
    AgentResult(text=json.dumps({"status": "sent", "message": "Segue a proposta", "quote_id": QUOTE}), status="error"),
])
async def test_1005_falha_do_balcao_aciona_humano(balcao: dict[str, Any], mundo: Mundo, result: AgentResult) -> None:
    balcao["result"] = result
    out = await ConsultantAgent().proposal_desk()
    ((ferramenta, args),) = balcao["tools"]
    assert ferramenta is cons_mod.handoff.escalate_to_human
    assert args["trigger_id"] == "agent_failure" and args["lead_id"] == LEAD_A
    assert [s for s, _q in balcao["finish"]] == ["escalated"] and mundo.outbound() == [] and "escalated" in out


async def test_1005_proposta_normal_e_escalada_pelo_modelo_seguem_iguais(balcao: dict[str, Any], mundo: Mundo) -> None:
    balcao["result"] = AgentResult(text=json.dumps({"status": "sent", "message": "Segue a proposta: USD 4.200", "quote_id": QUOTE}))
    await ConsultantAgent().proposal_desk()
    assert balcao["tools"] == [] and balcao["finish"] == [("sent", QUOTE)]
    assert [e["text"] for e in mundo.outbound()] == ["Segue a proposta: USD 4.200"]

    balcao["claims"] = 1
    balcao["result"] = AgentResult(text=json.dumps({"status": "escalated", "message": "A equipe finaliza em até 2 horas."}))
    await ConsultantAgent().proposal_desk()
    assert balcao["tools"] == [] and balcao["finish"][-1] == ("escalated", None)     # o modelo já chamou escalate_to_human
    assert len(mundo.outbound()) == 2


# ───────────────────────── 1006 — baixa de pagamento nas faturas ─────────────────────────

@pytest.fixture
def faturas(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    st: dict[str, Any] = {"abertas": [], "ja": 0.0, "baixas": []}

    async def fetch(sql: str, *a: Any) -> list[dict[str, Any]]:
        assert "ORDER BY due_at" in sql and a == ("bk1",)
        return list(st["abertas"])

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        assert "receivable_payments" in sql and a[0] == "bk1"
        return {"v": st["ja"]}

    async def call_tool(ferramenta: Any, args: dict[str, Any]) -> dict[str, Any]:
        from brain.tools.billing import record_payment_received
        assert ferramenta is record_payment_received
        st["baixas"].append(args)
        return {}

    monkeypatch.setattr(db, "fetch", fetch)
    monkeypatch.setattr(db, "fetchrow", fetchrow)
    monkeypatch.setattr(fin_mod, "call_tool", call_tool)
    return st


@pytest.mark.parametrize("valor", [300.0, 120.5, 450.0])    # exato, parcial e acima do saldo: tudo na única fatura, como antes
async def test_1006_caso_normal_um_pagamento_uma_fatura_nao_muda(faturas: dict[str, Any], valor: float) -> None:
    faturas["abertas"] = [{"id": "f1", "amount_usd": 300, "paid_usd": 0}]
    assert await FinanceAgent().on_payment_event("bk1", valor, "charge") == valor
    assert faturas["baixas"] == [{"receivable_id": "f1", "amount_usd": valor}]     # mesma chamada de antes da correção
    faturas["baixas"].clear()
    assert await FinanceAgent().on_payment_event("bk1", valor, "charge", "pi:1") == valor
    assert faturas["baixas"] == [{"receivable_id": "f1", "amount_usd": valor, "reference": "pi:1"}]


async def test_1006_deposito_e_saldo_recebem_cada_um_o_seu(faturas: dict[str, Any]) -> None:
    faturas["abertas"] = [{"id": "dep", "amount_usd": 300, "paid_usd": 0}, {"id": "saldo", "amount_usd": 700, "paid_usd": 0}]
    await FinanceAgent().on_payment_event("bk1", 1000.0, "charge", "pi:1")
    assert [(b["receivable_id"], b["amount_usd"]) for b in faturas["baixas"]] == [("dep", 300.0), ("saldo", 700.0)]
    faturas["baixas"].clear()
    # depósito já pago em parte: completa o depósito e o resto vai para o saldo (antes: tudo no depósito)
    faturas["abertas"] = [{"id": "dep", "amount_usd": 300, "paid_usd": 100}, {"id": "saldo", "amount_usd": 700, "paid_usd": 0}]
    await FinanceAgent().on_payment_event("bk1", 700.0, "charge")
    assert [(b["receivable_id"], b["amount_usd"]) for b in faturas["baixas"]] == [("dep", 200.0), ("saldo", 500.0)]
    faturas["baixas"].clear()
    # pagamento só do depósito não toca o saldo
    faturas["abertas"] = [{"id": "dep", "amount_usd": 300, "paid_usd": 0}, {"id": "saldo", "amount_usd": 700, "paid_usd": 0}]
    await FinanceAgent().on_payment_event("bk1", 300.0, "charge")
    assert faturas["baixas"] == [{"receivable_id": "dep", "amount_usd": 300.0}]


async def test_1006_mesma_referencia_nao_baixa_duas_vezes(faturas: dict[str, Any]) -> None:
    faturas["abertas"] = [{"id": "saldo", "amount_usd": 700, "paid_usd": 0}]
    faturas["ja"] = 300.0                                   # este pagamento já foi baixado inteiro (no depósito)
    assert await FinanceAgent().on_payment_event("bk1", 300.0, "charge", "pi:1") == 0.0
    assert faturas["baixas"] == []
    assert await FinanceAgent().on_payment_event("bk1", 300.0, "refund", "pi:1") == 0.0 and faturas["baixas"] == []


# ───────────────────────── 1007 — trava do Brasil pelo transporte efetivo ─────────────────────────

def _settings(monkeypatch: pytest.MonkeyPatch, *mods: Any, **env: str) -> Settings:
    for k in ("WA_BR_DELIVERY_ENABLED", "WA_BR_BLOCK_SCOPE", "WA_APP_SECRET", "META_APP_SECRET", "WEBHOOK_ALLOW_UNSIGNED"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    for mod in mods:
        monkeypatch.setattr(mod, "get_settings", lambda: s)
    return s


async def test_1007_ambiente_phone_com_painel_em_cloud_nao_envia_br_pela_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    _settings(monkeypatch, df, whatsapp_phone, WA_TRANSPORT="phone")
    ev = {"channel": "whatsapp", "channel_user_id": "5511900000001", "text": "Sua cotação", "purpose": "transactional"}
    assert df.br_paused(ev) is True                         # antes: False só por WA_TRANSPORT=phone
    enviados: list[dict[str, Any]] = []
    falhas: list[dict[str, Any]] = []

    async def painel_cloud() -> tuple[str, str]:
        return "cloud", "painel"

    async def send(event: dict[str, Any]) -> None:
        enviados.append(event)

    async def falha(**k: Any) -> None:
        falhas.append(k)

    async def sem_bloqueio(event: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(whatsapp_phone, "effective_transport", painel_cloud)
    monkeypatch.setitem(channels.SENDERS, "whatsapp", send)
    monkeypatch.setattr(df, "handle_permanent_failure", falha)
    monkeypatch.setattr(channels.consent, "motivo_bloqueio", sem_bloqueio)
    await channels.dispatch(ev)
    assert enviados == [] and falhas[0]["category"] == df.CAT_BR_PAUSED

    async def painel_phone() -> tuple[str, str]:
        return "phone", "painel"

    monkeypatch.setattr(whatsapp_phone, "effective_transport", painel_phone)
    await channels.dispatch(ev)
    assert enviados == [ev]                                 # pelo telefone a trava não vale


# ───────────────────────── 1008 — e-mail só é marcado como visto depois de publicado ─────────────────────────

RAW_EMAIL = (b"From: Cliente <cliente@example.com>\r\nSubject: Roteiro\r\nMessage-ID: <m1@example.com>\r\n"
             b"Content-Type: text/plain; charset=unknown-8bit\r\n\r\nQuero um roteiro de 5 dias em Dubai para dezembro, por favor.\r\n")


class FakeIMAP:
    def __init__(self, host: str) -> None:
        self.fetches: list[tuple[str, str]] = []
        self.stores: list[tuple[str, ...]] = []
        FakeIMAP.ultimo = self

    async def wait_hello_from_server(self) -> None: ...
    async def login(self, *a: Any) -> None: ...
    async def select(self, *a: Any) -> None: ...
    async def logout(self) -> None: ...

    async def search(self, criterio: str) -> tuple[str, list[bytes]]:
        return "OK", [b"7"]

    async def fetch(self, uid: str, partes: str) -> tuple[str, list[Any]]:
        self.fetches.append((uid, partes))
        return "OK", [b"7 FETCH (BODY[] {%d}" % len(RAW_EMAIL), bytearray(RAW_EMAIL), b")", b"FETCH completed"]

    async def store(self, *a: str) -> None:
        self.stores.append(a)


@pytest.fixture
def imap(monkeypatch: pytest.MonkeyPatch) -> type[FakeIMAP]:
    pacote = types.ModuleType("aioimaplib")
    pacote.aioimaplib = types.SimpleNamespace(IMAP4_SSL=FakeIMAP)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "aioimaplib", pacote)
    _settings(monkeypatch, email_ch, IMAP_HOST="imap.example.test", IMAP_USER="u", IMAP_PASSWORD="p")
    return FakeIMAP


async def test_1008_fetch_sem_marcar_visto_e_charset_desconhecido_nao_derruba(imap: type[FakeIMAP], monkeypatch: pytest.MonkeyPatch) -> None:
    publicados: list[dict[str, Any]] = []

    async def publish(stream: str, event: dict[str, Any]) -> str:
        publicados.append(event)
        return "1-0"

    monkeypatch.setattr(bus, "publish", publish)
    assert await email_ch.poll() == 1
    assert imap.ultimo.fetches == [("7", "(BODY.PEEK[])")]
    assert "roteiro de 5 dias" in publicados[0]["text"] and publicados[0]["channel_user_id"] == "cliente@example.com"
    assert imap.ultimo.stores == [("7", "+FLAGS", "\\Seen")]


async def test_1008_publish_falhou_email_continua_nao_lido(imap: type[FakeIMAP], monkeypatch: pytest.MonkeyPatch) -> None:
    async def publish(stream: str, event: dict[str, Any]) -> str:
        raise ConnectionError("redis fora")

    monkeypatch.setattr(bus, "publish", publish)
    with pytest.raises(ConnectionError):
        await email_ch.poll()
    assert imap.ultimo.fetches == [("7", "(BODY.PEEK[])")] and imap.ultimo.stores == []


# ───────────────────────── 1009 — filas do webchat ─────────────────────────

@pytest.fixture
def filas() -> Any:
    webchat._queues.clear()
    webchat._listeners.clear()
    yield webchat._queues
    webchat._queues.clear()
    webchat._listeners.clear()


async def test_1009_fila_some_quando_a_conexao_fecha(filas: dict[str, asyncio.Queue]) -> None:
    for i in range(50):                                     # 50 sessões visitadas e fechadas: nada fica na memória
        g = webchat.stream(f"s{i}")
        await webchat.send({"channel_user_id": f"s{i}", "text": "oi"})
        assert json.loads((await g.__anext__()).removeprefix("data: "))["text"] == "oi"
        await g.aclose()
    assert filas == {} and webchat._listeners == {}


async def test_1009_resposta_pendente_e_segunda_conexao_nao_se_perdem(filas: dict[str, asyncio.Queue]) -> None:
    a, b = webchat.stream("s1"), webchat.stream("s1")
    await webchat.send({"channel_user_id": "s1", "text": "1"})
    assert '"1"' in await a.__anext__()
    t = asyncio.ensure_future(b.__anext__())                # reconexão: a nova já está ouvindo quando a antiga fecha
    await asyncio.sleep(0)
    await a.aclose()
    await webchat.send({"channel_user_id": "s1", "text": "2"})
    assert '"2"' in await t
    await webchat.send({"channel_user_id": "s1", "text": "3"})   # ninguém leu ainda: a fila fica para a próxima conexão
    await b.aclose()
    assert list(filas) == ["s1"] and '"3"' in await webchat.stream("s1").__anext__()


async def test_1009_fila_tem_limite_e_descarta_a_mais_antiga(filas: dict[str, asyncio.Queue]) -> None:
    for i in range(webchat.QUEUE_MAX + 5):
        await webchat.send({"channel_user_id": "s1", "text": str(i)})
    q = filas["s1"]
    assert q.qsize() == webchat.QUEUE_MAX and q.get_nowait()["text"] == "5"


# ───────────────────────── 1010 — assinatura de webhook sem segredo ─────────────────────────

def _assinatura(segredo: str, corpo_: bytes) -> str:
    return "sha256=" + hmac.new(segredo.encode(), corpo_, hashlib.sha256).hexdigest()


CANAIS_ASSINADOS = [(whatsapp, "WA_APP_SECRET"), (meta_dm, "META_APP_SECRET")]


@pytest.mark.parametrize("mod,env", CANAIS_ASSINADOS)
def test_1010_segredo_certo(monkeypatch: pytest.MonkeyPatch, mod: Any, env: str) -> None:
    _settings(monkeypatch, mod, **{env: "segredo-do-app", "WEBHOOK_ALLOW_UNSIGNED": "true"})   # a chave não afrouxa quem tem segredo
    body = b'{"entry": []}'
    assert mod.verify_signature(body, _assinatura("segredo-do-app", body)) is True
    assert mod.verify_signature(body, _assinatura("outro", body)) is False
    assert mod.verify_signature(body, None) is False and mod.verify_signature(body, "sha1=abc") is False


@pytest.mark.parametrize("mod,env", CANAIS_ASSINADOS)
def test_1010_segredo_vazio_sem_a_chave_recusa(monkeypatch: pytest.MonkeyPatch, mod: Any, env: str) -> None:
    s = _settings(monkeypatch, mod)
    assert s.webhook_allow_unsigned is False                # padrão
    body = b'{"entry": []}'
    assert mod.verify_signature(body, None) is False
    assert mod.verify_signature(body, _assinatura("qualquer", body)) is False


@pytest.mark.parametrize("mod,env", CANAIS_ASSINADOS)
def test_1010_segredo_vazio_com_a_chave_aceita_e_avisa_uma_vez(monkeypatch: pytest.MonkeyPatch, mod: Any, env: str) -> None:
    _settings(monkeypatch, mod, WEBHOOK_ALLOW_UNSIGNED="true")
    monkeypatch.setattr(mod, "_unsigned_warned", False)
    with structlog.testing.capture_logs() as logs:
        assert all(mod.verify_signature(b"{}", None) is True for _ in range(5))
    avisos = [x for x in logs if x["event"] == "webhook_unsigned_accepted"]
    assert len(avisos) == 1 and avisos[0]["log_level"] == "warning"


async def test_1010_rota_do_whatsapp_recusa_sem_segredo(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    _settings(monkeypatch, whatsapp)
    chamadas: list[Any] = []

    async def handle(payload: dict[str, Any]) -> int:
        chamadas.append(payload)
        return 1

    monkeypatch.setattr(whatsapp, "handle_webhook", handle)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://brain.test") as c:
        assert (await c.post("/webhooks/whatsapp", json={"entry": []})).status_code == 401
        assert chamadas == []
        _settings(monkeypatch, whatsapp, WEBHOOK_ALLOW_UNSIGNED="true")
        assert (await c.post("/webhooks/whatsapp", json={"entry": []})).json() == {"queued": 1}


# ───────────────────────── 1012 — contexto do gate de risco por execução ─────────────────────────

async def test_1012_gate_de_risco_usa_o_contexto_da_propria_execucao(monkeypatch: pytest.MonkeyPatch) -> None:
    vistos: list[tuple[str, str]] = []

    async def tool_risk(agent: str, tool: str, arguments: str, context: str) -> None:
        vistos.append((arguments, context))

    monkeypatch.setattr(agent_base.jev, "enabled", lambda: True)
    monkeypatch.setattr(agent_base.jev, "tool_risk", tool_risk)
    agent = ConsultantAgent()                               # a mesma instância atende workers concorrentes
    tool = "mcp__quotes__build_quote"
    assert tool in agent_base.RISKY_TOOLS and tool in agent.allowed
    await asyncio.gather(
        agent._pre_tool_use({"tool_name": tool, "tool_input": {"cliente": "A"}}, None, None, contexto="pedido do cliente A"),
        agent._pre_tool_use({"tool_name": tool, "tool_input": {"cliente": "B"}}, None, None, contexto="pedido do cliente B"))
    assert sorted(vistos) == [('{"cliente": "A"}', "pedido do cliente A"), ('{"cliente": "B"}', "pedido do cliente B")]
    assert not hasattr(agent, "_current_context")


# ───────────────────────── 1013 — pendências do próprio consumidor na partida ─────────────────────────

class FakeStreams:
    """Um stream com grupo de consumidores: XADD, XREADGROUP ('>' e histórico), XACK e XAUTOCLAIM com tempo parado."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, dict[str, str]]] = []
        self.last_delivered = 0
        self.pel: dict[str, dict[str, Any]] = {}            # id → {"consumer", "idle_ms"}
        self.autoclaims: list[int] = []
        self.leituras: list[str] = []

    @staticmethod
    def _n(msg_id: str) -> int:
        return int(msg_id.split("-")[0])

    def add(self, event: dict[str, Any]) -> str:
        msg_id = f"{len(self.entries) + 1}-0"
        self.entries.append((msg_id, {"json": json.dumps(event)}))
        return msg_id

    def entregar(self, consumer: str, n: int, idle_ms: int = 0) -> list[str]:
        """Entrega as próximas n mensagens a `consumer` sem ack (processo morreu no meio)."""
        ids = [i for i, _f in self.entries if self._n(i) > self.last_delivered][:n]
        for i in ids:
            self.pel[i] = {"consumer": consumer, "idle_ms": idle_ms}
            self.last_delivered = self._n(i)
        return ids

    async def xgroup_create(self, *a: Any, **k: Any) -> None: ...

    async def xreadgroup(self, group: str, consumer: str, streams: dict[str, str], count: int = 10, block: int | None = None) -> list[Any]:
        ((stream, start),) = streams.items()
        self.leituras.append(start)
        if start == ">":
            novos = [(i, f) for i, f in self.entries if self._n(i) > self.last_delivered][:count]
            for i, _f in novos:
                self.pel[i] = {"consumer": consumer, "idle_ms": 0}
                self.last_delivered = self._n(i)
            if not novos:
                raise asyncio.CancelledError            # fim do teste: nada novo
            return [[stream, novos]]
        desde = self._n(start)
        meus = [(i, f) for i, f in self.entries if self._n(i) > desde and self.pel.get(i, {}).get("consumer") == consumer][:count]
        return [[stream, meus]]

    async def xack(self, stream: str, group: str, msg_id: str) -> int:
        return 1 if self.pel.pop(msg_id, None) else 0

    async def xautoclaim(self, stream: str, group: str, consumer: str, min_idle_time: int, start_id: str = "0-0", count: int = 10) -> list[Any]:
        self.autoclaims.append(min_idle_time)
        desde = self._n(start_id)
        cand = [i for i, _f in self.entries if self._n(i) > desde and i in self.pel and self.pel[i]["idle_ms"] >= min_idle_time]
        lote, resto = cand[:count], cand[count:]
        for i in lote:
            self.pel[i] = {"consumer": consumer, "idle_ms": 0}
        campos = dict(self.entries)
        return [f"{self._n(lote[-1])}-1" if resto else "0-0", [(i, campos[i]) for i in lote], []]


async def _consumir(fake: FakeStreams, consumer: str, ack: bool = True) -> list[str]:
    vistos: list[str] = []
    try:
        async for msg_id, event in bus.consume("inbound", "brain", consumer):
            vistos.append(msg_id)
            assert event == {"n": FakeStreams._n(msg_id)}
            if ack:
                await bus.ack("inbound", "brain", msg_id)
    except asyncio.CancelledError:
        pass
    return vistos


@pytest.fixture
def streams(monkeypatch: pytest.MonkeyPatch) -> FakeStreams:
    fake = FakeStreams()
    monkeypatch.setattr(bus, "_client", fake)
    return fake


async def test_1013_restart_rapido_retoma_as_pendencias_do_proprio_consumidor(streams: FakeStreams) -> None:
    for n in range(1, 31):
        streams.add({"n": n})
    acked = streams.entregar("inbound-0", 3)                 # processadas e confirmadas antes da queda
    for i in acked:
        await streams.xack("inbound", "brain", i)
    minhas = streams.entregar("inbound-0", 14, idle_ms=20_000)     # em processamento quando o container reiniciou (20 s atrás)
    do_outro = streams.entregar("inbound-1", 2, idle_ms=120_000)   # outro worker, ainda trabalhando (agente leva até 240 s)
    vistos = await _consumir(streams, "inbound-0")
    novos = [f"{n}-0" for n in range(20, 31)]
    assert vistos == minhas + novos                          # todas as 14 (mais de um lote), uma vez cada, antes das novas
    assert not set(vistos) & set(acked)                      # o que já teve ack não volta
    assert not set(vistos) & set(do_outro)                   # 120 s parado em outro consumidor: não é roubado
    assert set(streams.pel) == set(do_outro) and streams.autoclaims == [bus.CLAIM_IDLE_MS] and bus.CLAIM_IDLE_MS > 240_000


async def test_1013_pendencia_sem_ack_nao_gira_em_laco_e_orfas_antigas_sao_reclamadas(streams: FakeStreams) -> None:
    for n in range(1, 31):
        streams.add({"n": n})
    minhas = streams.entregar("inbound-0", 2)
    orfas = streams.entregar("inbound-9", 25, idle_ms=bus.CLAIM_IDLE_MS + 1)     # consumidor que não existe mais; mais de um lote
    vistos = await _consumir(streams, "inbound-0", ack=False)
    assert vistos == minhas + orfas + ["28-0", "29-0", "30-0"]     # cada pendência sai uma vez por partida, mesmo sem ack
    assert len(streams.autoclaims) == 3                      # o cursor do XAUTOCLAIM é percorrido até o fim


async def test_1013_falha_na_leitura_de_pendencias_fica_no_log_e_segue(streams: FakeStreams, monkeypatch: pytest.MonkeyPatch) -> None:
    streams.add({"n": 1})
    real = streams.xreadgroup

    async def xreadgroup(group: str, consumer: str, s: dict[str, str], **k: Any) -> list[Any]:
        if list(s.values()) != [">"]:
            raise ConnectionError("redis oscilou")
        return await real(group, consumer, s, **k)

    async def xautoclaim(*a: Any, **k: Any) -> list[Any]:
        raise ConnectionError("redis oscilou")

    monkeypatch.setattr(streams, "xreadgroup", xreadgroup)
    monkeypatch.setattr(streams, "xautoclaim", xautoclaim)
    with structlog.testing.capture_logs() as logs:
        assert await _consumir(streams, "inbound-0") == ["1-0"]
    assert [x["event"] for x in logs if x["log_level"] == "error"] == ["redis_pending_read_failed", "redis_autoclaim_failed"]


# ───────────────────────── 1014 — consolidado ALL ─────────────────────────

async def test_1014_all_calcula_mediana_e_csat_direto_das_conversas(monkeypatch: pytest.MonkeyPatch) -> None:
    sqls: list[str] = []

    async def execute(sql: str, *a: Any) -> str:
        sqls.append(" ".join(sql.split()))
        return "INSERT 0 1"

    monkeypatch.setattr(db, "execute", execute)
    await db.rollup_kpis()
    total = next(s for s in sqls if "'ALL'" in s.split("FROM kpis_daily")[0])
    assert "avg(csat_avg)" not in total and "avg(first_response_p50_s)" not in total
    assert "percentile_cont(0.5) WITHIN GROUP (ORDER BY c.first_response_ms)" in total and "SELECT avg(c.csat) FROM conversations c" in total
    assert total.count("$1") == 3 and "$2" not in total


# ───────────────────────── 1015 — fuso dos horários cron ─────────────────────────

def test_1015_todo_cron_usa_o_fuso_da_agencia() -> None:
    from apscheduler.triggers.cron import CronTrigger

    crons = [j for j in scheduler.build().get_jobs() if isinstance(j.trigger, CronTrigger)]
    assert len(crons) >= 25 and {str(j.trigger.timezone) for j in crons} == {scheduler.TZ}
    assert str(scheduler._cron(hour=7, minute=0).timezone) == scheduler.TZ


# ───────────────────────── 1017 — perfil A → B → A → B ─────────────────────────

async def test_1017_segunda_troca_a_b_nao_repete_o_event_id(ctx: dict[str, Any]) -> None:  # noqa: F811
    perfil_a, perfil_b = novo_lead(stage="qualified"), novo_lead(stage="quoted")
    for lead in (perfil_a, perfil_b, perfil_a, perfil_b):
        assert await htc_os.sincronizar_lead(lead) is True
    ids = [e["event_id"] for e in ctx["db"].eventos("lead")]
    assert len(ids) == 4 and len(set(ids)) == 4              # antes: a 2ª A→B repetia o id e era descartada
    assert ctx["db"].eventos("lead")[-1]["stage"] == "quoted"
    assert await htc_os.sincronizar_lead(perfil_b) is False  # sem mudança: nada novo


# ───────────────────────── 1018 — resposta do painel presa em 'processing' ─────────────────────────

async def test_1018_falha_ao_publicar_o_brief_libera_o_request_id(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ctx["db"].add_lead(novo_lead())

    async def redis_fora(stream: str, event: dict[str, Any]) -> str:
        raise ConnectionError("redis fora")

    monkeypatch.setattr(bus, "publish", redis_fora)
    assert await htc_os.responder(corpo(mode="brief")) == (502, {"error": "falha_no_envio"})
    assert ctx["db"].replies["r1"]["status"] == "failed"

    publicados: list[dict[str, Any]] = []

    async def publish(stream: str, event: dict[str, Any]) -> str:
        publicados.append(event)
        return "1-0"

    monkeypatch.setattr(bus, "publish", publish)
    status, out = await htc_os.responder(corpo(mode="brief"))     # o painel reenvia o mesmo request_id: antes, 409 para sempre
    assert status == 200 and out["queued"] is True and len(publicados) == 1


async def test_1018_falha_ao_abrir_conversa_libera_o_request_id(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ctx["db"].add_lead(novo_lead())
    real = db.open_conversation

    async def banco_fora(lead_id: str, canal: str) -> dict[str, Any]:
        raise ConnectionError("banco fora")

    monkeypatch.setattr(db, "open_conversation", banco_fora)
    assert await htc_os.responder(corpo()) == (502, {"error": "falha_no_envio"})
    assert ctx["db"].replies["r1"]["status"] == "failed" and ctx["enviados"] == []
    monkeypatch.setattr(db, "open_conversation", real)
    assert (await htc_os.responder(corpo()))[0] == 200 and len(ctx["enviados"]) == 1


# ───────────────────────── 1019 — falha no webhook da Evolution deixa rastro ─────────────────────────

async def test_1019_falha_no_processamento_registra_os_ids_perdidos(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handle(payload: dict[str, Any]) -> int:
        raise ConnectionError("redis fora")

    monkeypatch.setattr(whatsapp_phone, "handle_webhook", handle)
    with structlog.testing.capture_logs() as logs:
        await main._evolution_process({"event": "messages.upsert", "data": {"key": {"id": "3EB0AAA", "remoteJid": "x"}, "message": {}}})
        await main._evolution_process({"event": "connection.update", "data": "estranho"})
    assert [(x["event"], x["log_level"], x["message_ids"]) for x in logs] == [
        ("evolution_webhook_failed", "error", ["3EB0AAA"]), ("evolution_webhook_failed", "error", [])]


# ───────────────────────── 1020 — reentrega da Stripe refaz a baixa que faltou ─────────────────────────

def _evento_stripe(event_id: str = "evt_1", **obj: Any) -> dict[str, Any]:
    return {"id": event_id, "type": "checkout.session.completed",
            "data": {"object": {"metadata": {"booking_ref": "HTC-1"}, "amount_total": 30000, "payment_status": "paid",
                                "currency": "usd", "payment_intent": "pi_1", **obj}}}


@pytest.fixture
def stripe(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    st: dict[str, Any] = {"booking": {"id": "bk1", "paid_usd": 300, "baixado": 0}, "baixas": [], "tasks": [], "baixa_devolve": 300.0}

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        assert "FROM bookings b WHERE b.ref = $1" in sql and a == ("HTC-1",)
        return st["booking"]

    class Finance:
        async def on_payment_event(self, booking_id: str, amount: float, kind: str, reference: str | None = None) -> float:
            st["baixas"].append((booking_id, amount, kind, reference))
            return st["baixa_devolve"]

    async def publish(stream: str, event: dict[str, Any]) -> str:
        st["tasks"].append((stream, event))
        return "1-0"

    from brain.core import registry
    monkeypatch.setattr(main.db, "fetchrow", fetchrow)
    monkeypatch.setattr(registry, "get", lambda name: Finance())
    monkeypatch.setattr(bus, "publish", publish)
    return st


async def test_1020_reentrega_com_fatura_sem_baixa_refaz_a_baixa(stripe: dict[str, Any]) -> None:
    await main._stripe_redo_effects(_evento_stripe())
    assert stripe["baixas"] == [("bk1", 300.0, "charge", "pi:pi_1")]
    assert stripe["tasks"] == [(bus.TASKS, {"agent": "booking_payments", "task": "confirm_pending"})]


async def test_1020_reentrega_com_baixa_ja_feita_nao_mexe_em_nada(stripe: dict[str, Any]) -> None:
    stripe["booking"]["baixado"] = 300                      # caso normal: as faturas já refletem o que a reserva recebeu
    await main._stripe_redo_effects(_evento_stripe())
    assert stripe["baixas"] == [] and stripe["tasks"] == []
    stripe["booking"]["baixado"] = 0
    stripe["baixa_devolve"] = 0.0                           # a referência já estava baixada: nada novo, nenhuma tarefa
    await main._stripe_redo_effects(_evento_stripe())
    assert len(stripe["baixas"]) == 1 and stripe["tasks"] == []


async def test_1020_evento_que_nao_credita_nunca_baixa(stripe: dict[str, Any]) -> None:
    await main._stripe_redo_effects(_evento_stripe(payment_status="unpaid"))
    await main._stripe_redo_effects(_evento_stripe(currency="aed"))
    await main._stripe_redo_effects({"id": "evt_9", "type": "customer.created", "data": {"object": {}}})
    stripe["booking"] = None                                # reserva desconhecida
    await main._stripe_redo_effects(_evento_stripe())
    assert stripe["baixas"] == [] and stripe["tasks"] == []


async def test_1020_rota_caso_normal_uma_baixa_e_reentrega_sem_segunda_baixa(stripe: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    vistos: set[str] = set()

    async def apply(payload: dict[str, Any]) -> tuple[bool, str | None, float]:
        novo = payload["id"] not in vistos
        vistos.add(payload["id"])
        return (True, "bk1", 300.0) if novo else (False, None, 300.0)

    monkeypatch.setattr(main, "apply_stripe_event", apply)
    monkeypatch.setattr(main.payment_webhook, "verify", lambda raw, *a, **k: json.loads(raw))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://brain.test") as c:
        assert (await c.post("/webhooks/stripe", json=_evento_stripe())).json() == {"ok": True}
        assert stripe["baixas"] == [("bk1", 300.0, "charge", "pi:pi_1")] and len(stripe["tasks"]) == 1
        stripe["booking"]["baixado"] = 300                  # a baixa da primeira entrega deu certo
        assert (await c.post("/webhooks/stripe", json=_evento_stripe())).json() == {"ok": True, "duplicate": True}
        assert len(stripe["baixas"]) == 1 and len(stripe["tasks"]) == 1
