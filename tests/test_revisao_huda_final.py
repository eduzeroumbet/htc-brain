"""Cobertura do commit 1cd91a9 (revisão final da Huda): limites por agente, filtro de log do uvicorn, fan-out de "ALL" e
descarte de tarefa mal montada no orquestrador, db.resolver_uuid, settings.arquivos, monitor da conexão do WhatsApp do
telefone e a SQL do search_knowledge. Banco, Redis, bus, Evolution e HTC OS são dublês: nada sai daqui.
"""
from __future__ import annotations

import itertools
import logging
import re
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from brain.core import agent_base, db, logsafe, orchestrator
from brain.settings import arquivos


# ───────────────────────── (a) BaseAgent._aplicar_limites ─────────────────────────

@pytest.fixture
def sem_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_base, "get_settings", lambda: SimpleNamespace(langfuse_public_key=None, langfuse_secret_key=None))


def _agente(nome: str, max_turns: int = 12) -> type[agent_base.BaseAgent]:
    return type(f"Fake_{nome}", (agent_base.BaseAgent,), {"name": nome, "max_turns": max_turns})


def test_auditor_recebe_600s_do_agents_yaml(sem_langfuse: None) -> None:
    from brain.agents.auditor import AuditorAgent
    a = AuditorAgent()
    assert a.timeout_s == 600
    assert a.max_turns == AuditorAgent.max_turns   # o yaml não define max_turns do auditor: fica o da classe


def test_limites_de_lote_do_agents_yaml(sem_langfuse: None) -> None:
    from brain.agents.compliance import ComplianceAgent
    from brain.agents.market_intel import MarketIntelAgent
    assert (ComplianceAgent().timeout_s, ComplianceAgent().max_turns) == (600, 24)
    assert (MarketIntelAgent().timeout_s, MarketIntelAgent().max_turns) == (600, 30)


def test_consultant_nunca_passa_do_timeout_da_classe(sem_langfuse: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from brain.agents.consultant import ConsultantAgent
    monkeypatch.setattr(agent_base, "agents_config",
                        lambda: {"defaults": {"timeout_s": 900}, "agents": {"consultant": {"timeout_s": 900}}})
    assert ConsultantAgent().timeout_s == ConsultantAgent.timeout_s == 240
    # valor menor que o da classe é aceito (só aumento é bloqueado)
    monkeypatch.setattr(agent_base, "agents_config", lambda: {"agents": {"consultant": {"timeout_s": 120}}})
    assert ConsultantAgent().timeout_s == 120


def test_consultant_com_o_yaml_real_fica_em_240(sem_langfuse: None) -> None:
    from brain.agents.consultant import ConsultantAgent
    assert ConsultantAgent().timeout_s == 240


def test_max_turns_por_agente_e_defaults(sem_langfuse: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_base, "agents_config",
                        lambda: {"defaults": {"timeout_s": 300}, "agents": {"lote": {"max_turns": 40, "timeout_s": 700}}})
    lote, outro = _agente("lote")(), _agente("outro", max_turns=9)()
    assert (lote.timeout_s, lote.max_turns) == (700, 40)
    assert (outro.timeout_s, outro.max_turns) == (300, 9)   # sem entrada: defaults.timeout_s e max_turns da classe
    assert agent_base.BaseAgent.timeout_s == 240 and agent_base.BaseAgent.max_turns == 12   # classe intacta


def test_sem_agents_yaml_fica_o_da_classe(sem_langfuse: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_base, "agents_config", lambda: {})
    a = _agente("x", max_turns=7)()
    assert (a.timeout_s, a.max_turns) == (240, 7)


# ───────────────────────── (b) logsafe.RedactingFilter (uvicorn access log) ─────────────────────────

SEGREDO = "tok-segredo-123456"


def _access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                             ("127.0.0.1:5000", "POST", path, "1.1", 200), None)


def test_access_log_com_token_mantem_args_tupla() -> None:
    rec = _access_record(f"/webhooks/evolution?token={SEGREDO}")
    assert logsafe.RedactingFilter().filter(rec) is True
    assert isinstance(rec.args, tuple) and len(rec.args) == 5
    msg = rec.getMessage()
    assert SEGREDO not in msg and logsafe.REDACTED in msg and "POST /webhooks/evolution?token=" in msg


def test_access_log_formatter_do_uvicorn_nao_quebra() -> None:
    uv = pytest.importorskip("uvicorn.logging")
    rec = _access_record(f"/webhooks/evolution?token={SEGREDO}")
    logsafe.RedactingFilter().filter(rec)
    linha = uv.AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(rec)
    assert SEGREDO not in linha and "200" in linha


def test_segredo_montado_entre_pedacos_vira_mensagem_pronta() -> None:
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "API_TOKEN=%s%s", ("abc", "def123456"), None)
    logsafe.RedactingFilter().filter(rec)
    assert rec.args == ()   # tupla vazia, nunca None
    assert "def123456" not in rec.getMessage()


def test_mensagem_sem_segredo_fica_intacta() -> None:
    rec = _access_record("/health")
    logsafe.RedactingFilter().filter(rec)
    assert rec.args == ("127.0.0.1:5000", "POST", "/health", "1.1", 200)


# ───────────────────────── (c) orchestrator.handle_task ─────────────────────────

class FakeBus:
    TASKS, ALERTS, OUTBOUND = "tasks", "alerts", "outbound"

    def __init__(self) -> None:
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, stream: str, event: dict[str, Any]) -> str:
        self.published.append((stream, event))
        return f"{len(self.published)}-0"


class FakeAgent:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def daily_batch(self, market_code: str) -> str:
        if market_code.upper() == "ALL":
            raise ValueError(f"mercado desconhecido: {market_code}")
        self.calls.append(("daily_batch", {"market_code": market_code}))
        return "ok"

    async def followup(self, lead_id: str, note: str) -> str:
        self.calls.append(("followup", {"lead_id": lead_id, "note": note}))
        return "ok"


@pytest.fixture
def orq(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeBus, FakeAgent]:
    fb, ag = FakeBus(), FakeAgent()
    monkeypatch.setattr(orchestrator, "bus", fb)
    monkeypatch.setattr(orchestrator.registry, "get", lambda name: ag)
    monkeypatch.setattr(orchestrator, "active_markets", lambda: ["IN", "RU", "BR"])

    async def sem_banco(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("não deveria consultar o banco")

    monkeypatch.setattr(orchestrator.db, "fetch", sem_banco)
    return fb, ag


@pytest.mark.parametrize("mercado", ["ALL", "all", "", None])
async def test_all_vira_uma_tarefa_por_mercado_ativo(orq: tuple[FakeBus, FakeAgent], mercado: Any) -> None:
    fb, ag = orq
    task = {"agent": "content_studio", "task": "daily_batch", "market_code": mercado, "delegated_by": "ceo"}
    await orchestrator.handle_task(task)
    assert ag.calls == []   # não executa com "ALL"
    assert [(s, e["market_code"]) for s, e in fb.published] == [("tasks", "IN"), ("tasks", "RU"), ("tasks", "BR")]
    assert all(e["task"] == "daily_batch" and e["delegated_by"] == "ceo" for _, e in fb.published)


async def test_mercado_concreto_executa_direto(orq: tuple[FakeBus, FakeAgent]) -> None:
    fb, ag = orq
    await orchestrator.handle_task({"agent": "content_studio", "task": "daily_batch", "market_code": "IN"})
    assert ag.calls == [("daily_batch", {"market_code": "IN"})]
    assert [e["task"] for _, e in fb.published] == ["review_pending"]   # só a tarefa encadeada


async def test_followup_sem_lead_id_e_descartado(orq: tuple[FakeBus, FakeAgent]) -> None:
    fb, ag = orq
    await orchestrator.handle_task({"agent": "consultant", "task": "followup", "note": "D+1"})
    assert ag.calls == [] and fb.published == []


async def test_followup_com_lead_id_completo(orq: tuple[FakeBus, FakeAgent]) -> None:
    _, ag = orq
    lid = str(uuid.uuid4())
    await orchestrator.handle_task({"agent": "consultant", "task": "followup", "lead_id": lid.upper()})
    assert ag.calls == [("followup", {"lead_id": lid, "note": ""})]


# ───────────────────────── (d) db.resolver_uuid ─────────────────────────

class Consultas(list):
    """Consultas feitas (sql, args); `linhas` é o que o banco dublê devolve."""

    def __init__(self) -> None:
        super().__init__()
        self.linhas: list[dict] = []


@pytest.fixture
def consultas(monkeypatch: pytest.MonkeyPatch) -> Consultas:
    feitas = Consultas()

    async def fetch(sql: str, *args: Any) -> list[dict]:
        feitas.append((sql, args))
        return list(feitas.linhas)

    monkeypatch.setattr(db, "fetch", fetch)
    return feitas


async def test_uuid_valido_normalizado_sem_consulta(consultas: list) -> None:
    u = uuid.uuid4()
    assert await db.resolver_uuid("leads", f"  {str(u).upper()} ") == str(u)
    assert await db.resolver_uuid("leads", u.hex) == str(u)
    assert consultas == []


@pytest.mark.parametrize("valor", ["", None, "lead", "6f36b", "zzzzzzzz", "6f36b386; DROP TABLE leads", "1" * 40])
async def test_invalido_volta_none_sem_consulta(consultas: list, valor: Any) -> None:
    assert await db.resolver_uuid("leads", valor) is None
    assert consultas == []


async def test_prefixo_usa_a_query(consultas: list) -> None:
    u = uuid.uuid4()
    consultas.linhas.append({"id": u})
    assert await db.resolver_uuid("leads", "6F36B386") == str(u)
    sql, args = consultas[0]
    assert "FROM leads" in sql and "LIKE $1" in sql and args == ("6f36b386%",)


async def test_prefixo_ambiguo_volta_none(consultas: list) -> None:
    consultas.linhas.extend([{"id": uuid.uuid4()}, {"id": uuid.uuid4()}])
    assert await db.resolver_uuid("leads", "6f36b386") is None
    assert len(consultas) == 1


async def test_prefixo_sem_par_volta_none(consultas: list) -> None:
    assert await db.resolver_uuid("leads", "6f36b386") is None


async def test_tabela_fora_da_lista_recusa(consultas: list) -> None:
    with pytest.raises(ValueError):
        await db.resolver_uuid("leads; DROP TABLE x", "6f36b386")
    assert consultas == []


# ───────────────────────── (e) settings.arquivos ─────────────────────────

def test_arquivos_ignora_lixo_do_macos(tmp_path) -> None:
    for nome in ("b.yaml", "a.yaml", "._x.yaml", ".DS_Store"):
        (tmp_path / nome).write_bytes(b"\x00\x05\x16\x07" if nome.startswith(".") else b"code: X\n")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "c.yaml").write_text("code: C\n")
    (sub / "._c.yaml").write_bytes(b"\x00\x05")
    assert [p.name for p in arquivos(tmp_path, "*.yaml")] == ["a.yaml", "b.yaml"]
    assert [p.name for p in arquivos(tmp_path, "*")] == ["a.yaml", "b.yaml", "sub"]
    assert [p.relative_to(tmp_path).as_posix() for p in arquivos(tmp_path, "*.yaml", recursivo=True)] == [
        "a.yaml", "b.yaml", "sub/c.yaml"]


# ───────────────────────── (f) whatsapp_phone.verificar_conexao ─────────────────────────

class FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.kv[key] = value


class FakeBusWa(FakeBus):
    INBOUND = "inbound"

    def __init__(self) -> None:
        super().__init__()
        self.redis = FakeRedis()

    def client(self) -> FakeRedis:
        return self.redis


@pytest.fixture
def wa(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Estado da Evolution chega pelos eventos connection.update (_on_connection); relógio e HTC OS são dublês."""
    from brain.channels import whatsapp_phone
    from brain.integrations import htc_os
    fb, relogio, enviados = FakeBusWa(), [1_000_000.0], []
    monkeypatch.setattr(whatsapp_phone, "bus", fb)
    monkeypatch.setattr(whatsapp_phone, "_estado", {})
    monkeypatch.setattr(whatsapp_phone.time, "time", lambda: relogio[0])
    monkeypatch.setattr(whatsapp_phone, "get_settings",
                        lambda: SimpleNamespace(huda_phone_number="971500000001", evolution_instance="huda"))
    monkeypatch.setattr(htc_os, "enabled", lambda: True)

    def montar(event_id: str, texto: str, **kw: Any) -> dict[str, Any]:
        return {"event_id": event_id, "texto": texto, **kw}

    async def publicar(evento: dict[str, Any]) -> None:
        enviados.append(evento)

    monkeypatch.setattr(htc_os, "montar_alerta_sistema", montar)
    monkeypatch.setattr(htc_os, "publicar", publicar)

    async def evento(state: str) -> None:
        await whatsapp_phone._on_connection({"state": state})

    return SimpleNamespace(mod=whatsapp_phone, bus=fb, relogio=relogio, enviados=enviados, evento=evento)


async def test_queda_curta_nao_alerta(wa: SimpleNamespace) -> None:
    await wa.evento("open")
    t0 = wa.relogio[0]
    await wa.evento("close")
    assert await wa.mod.verificar_conexao(agora=t0 + 299) is False
    wa.relogio[0] = t0 + 200
    await wa.evento("open")
    assert await wa.mod.verificar_conexao(agora=t0 + 1000) is False
    assert wa.enviados == []
    assert [e for s, e in wa.bus.published if s == "alerts" and e.get("severity") == "low"] == []   # sem "reconectou"


async def test_queda_longa_alerta_uma_vez_e_avisa_a_volta_uma_vez(wa: SimpleNamespace) -> None:
    await wa.evento("open")
    t0 = wa.relogio[0]
    await wa.evento("close")
    wa.relogio[0] = t0 + 60
    await wa.evento("connecting")   # tentativa de reconexão não reinicia a contagem
    assert await wa.mod.verificar_conexao(agora=t0 + 299) is False
    assert await wa.mod.verificar_conexao(agora=t0 + 301) is True
    assert await wa.mod.verificar_conexao(agora=t0 + 400) is False
    assert await wa.mod.verificar_conexao(agora=t0 + 3600) is False
    assert len(wa.enviados) == 1
    queda = wa.enviados[0]
    assert queda["resolvido"] is False and queda["severity"] == "high" and queda["numero"] == "971500000001"

    wa.relogio[0] = t0 + 900
    await wa.evento("open")
    await wa.evento("open")   # evento repetido da Evolution: sem segundo aviso
    assert await wa.mod.verificar_conexao(agora=t0 + 2000) is False
    assert len(wa.enviados) == 2
    volta = wa.enviados[1]
    assert volta["resolvido"] is True and "reconectou depois de 15 min" in volta["texto"]
    assert volta["event_id"] != queda["event_id"]
    assert len([e for s, e in wa.bus.published if s == "alerts" and e["severity"] == "low"]) == 1


async def test_nova_queda_depois_da_volta_alerta_de_novo(wa: SimpleNamespace) -> None:
    t0 = wa.relogio[0]
    await wa.evento("close")
    assert await wa.mod.verificar_conexao(agora=t0 + 400) is True
    wa.relogio[0] = t0 + 500
    await wa.evento("open")
    wa.relogio[0] = t0 + 1000
    await wa.evento("close")
    assert await wa.mod.verificar_conexao(agora=t0 + 1200) is False
    assert await wa.mod.verificar_conexao(agora=t0 + 1301) is True
    assert [e["resolvido"] for e in wa.enviados] == [False, True, False]


async def test_monitor_nunca_levanta(wa: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from brain.integrations import htc_os
    t0 = wa.relogio[0]
    await wa.evento("close")

    async def quebrado(evento: dict[str, Any]) -> None:
        raise ConnectionError("HTC OS fora")

    monkeypatch.setattr(htc_os, "publicar", quebrado)
    assert await wa.mod.verificar_conexao(agora=t0 + 400) is False
    assert await wa.mod.verificar_conexao(agora=t0 + 500) is False   # já marcado: não tenta de novo a cada minuto


# ───────────────────────── search_knowledge: SQL com e sem filtros ─────────────────────────

def _sql_valida(sql: str, args: tuple) -> None:
    norm = " ".join(sql.split())
    for ruim in ("WHERE AND", "WHERE ORDER", "AND ORDER", "AND AND", "OR )", "( OR", "AND )", "WHERE LIMIT", "()"):
        assert ruim not in norm, (ruim, norm)
    assert re.search(r"\bWHERE \S", norm) and " ORDER BY " in norm and norm.index(" WHERE ") < norm.index(" ORDER BY ")
    assert norm.count("(") == norm.count(")")
    nums = sorted({int(n) for n in re.findall(r"\$(\d+)", norm)})
    assert nums == list(range(1, len(args) + 1)), (nums, len(args))   # todo parâmetro usado, nenhum faltando


FILTROS = [dict(zip(("market_code", "topic"), c)) for c in itertools.product([None, "", "RU"], [None, "", "safety_2026"])]


@pytest.mark.parametrize("filtros", FILTROS)
@pytest.mark.parametrize("query", ["hotéis em Dubai Marina", "the and para", "a", ""])
async def test_search_knowledge_sql_valida(monkeypatch: pytest.MonkeyPatch, filtros: dict, query: str) -> None:
    from brain.tools import call_tool, knowledge
    consultas: list[tuple[str, tuple]] = []

    async def fetch(sql: str, *args: Any) -> list[dict]:
        consultas.append((sql, args))
        return [{"id": 1}] if "<=>" in sql else []

    async def embed(_t: str) -> list[float]:
        return [0.1] * 4

    monkeypatch.setattr(knowledge.db, "fetch", fetch)
    monkeypatch.setattr(knowledge, "embed", embed)
    await call_tool(knowledge.search_knowledge, {"query": query, **{k: v for k, v in filtros.items() if v is not None}})
    assert len(consultas) == 2   # vetorial + palavras (com exclusão do id já achado)
    for sql, args in consultas:
        _sql_valida(sql, args)
        assert ("market_code = $" in sql) == bool(filtros["market_code"])
        assert ("topic = $" in sql) == bool(filtros["topic"])
    assert "id <> ALL(" in consultas[1][0]


async def test_search_knowledge_so_palavras_sem_filtro(monkeypatch: pytest.MonkeyPatch) -> None:
    from brain.tools import knowledge
    consultas: list[tuple[str, tuple]] = []

    async def fetch(sql: str, *args: Any) -> list[dict]:
        consultas.append((sql, args))
        return []

    monkeypatch.setattr(knowledge.db, "fetch", fetch)
    await knowledge._keyword_search({"query": "safari"}, 6, [])
    sql, args = consultas[0]
    _sql_valida(sql, args)
    assert "id <> ALL(" not in sql and args == ("%safari%", 6)


# ---------- vazamento de instrução interna (teste com Sonnet, 25/12/2026) ----------
from brain.core.guardrails import strip_internal_notes  # noqa: E402

def test_instrucao_interna_e_rotulo_huda_saem() -> None:
    txt = ("Good, that's logged. Now reply to the client with a warm opening tied to April, a preliminary family itinerary "
           "sketch, and one combined question (nights + kids' ages).\n\n"
           "Huda: Hi, I'm Huda, your consultant in Dubai at High Class Travel Experiences. April's a smart call.\n\n"
           "How many nights are you thinking?")
    out = strip_internal_notes(txt)
    assert out.startswith("Hi, I'm Huda"), out
    assert "logged" not in out and "reply to the client" not in out
    assert out.endswith("How many nights are you thinking?")


def test_texto_normal_fica_igual() -> None:
    txt = "Oi! Eu sou a Huda, da High Class.\n\nDia 1: chegada. Já deixei registrado o pedido da proposta, chega em 30 minutos."
    assert strip_internal_notes(txt) == txt
    assert strip_internal_notes("Pronto, registrado. Agora vou responder ao cliente.\n\nOi, tudo bem?") == "Oi, tudo bem?"


def test_confirmacao_ao_cliente_nao_some() -> None:
    for txt in ("Pronto, registrado! Sua proposta chega em 30 minutos.", "Salvo engano, maio é ótimo para Dubai.",
                "Registrado: 2 adultos e 2 crianças em abril."):
        assert strip_internal_notes(txt) == txt


def test_upsert_knowledge_converte_data_texto():
    import datetime as dt
    from brain.tools.knowledge import _as_date
    assert _as_date("2026-12-20") == dt.date(2026, 12, 20)
    assert _as_date("2026-12-20T10:00:00Z") == dt.date(2026, 12, 20)
    assert _as_date("2026-12") == dt.date(2026, 12, 1)
    assert _as_date("20/12/2026") == dt.date(2026, 12, 20)
    assert _as_date("") is None and _as_date(None) is None and _as_date("ontem") is None


def test_instrucao_interna_colada_na_resposta_sai_so_a_linha() -> None:
    txt = "Good, that's logged. Now reply to the client.\nHuda: Hi Sarah, welcome to High Class!"
    assert strip_internal_notes(txt) == "Hi Sarah, welcome to High Class!"
    normal = "Now that you told me the dates, I can reply with options.\nAgora vou montar o roteiro do cliente."
    assert strip_internal_notes(normal) == normal


def test_balcao_de_propostas_tem_mais_etapas_que_a_conversa() -> None:
    import inspect
    from brain.agents import consultant as c
    from brain.core import agent_base
    assert c.DESK_MAX_TURNS > c.ConsultantAgent.max_turns if hasattr(c, "ConsultantAgent") else c.DESK_MAX_TURNS > 10
    src = inspect.getsource(c)
    assert "max_turns=DESK_MAX_TURNS" in src and "timeout_s=DESK_TIMEOUT_S" in src
    assert agent_base._TURNS_OVERRIDE.get() is None



def test_prospector_nao_registra_email_sem_smtp(monkeypatch) -> None:
    import asyncio
    from brain.tools import prospects
    monkeypatch.setattr(prospects, "smtp_pronto", lambda: False)
    chamadas = []

    async def fetchrow(*a, **k):
        return {"contact_email": "a@b.com", "name": "X"}

    async def execute(*a, **k):
        chamadas.append(a)
    monkeypatch.setattr(prospects.db, "fetchrow", fetchrow)
    monkeypatch.setattr(prospects.db, "execute", execute)
    fn = getattr(prospects.log_outreach, "handler", prospects.log_outreach)
    out = asyncio.run(fn({"partner_id": "1", "channel": "email", "body": "oi", "sequence_step": 2}))
    assert chamadas == [] and "SMTP" in str(out)
