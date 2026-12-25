"""Huda ↔ HTC OS sem rede e sem banco: catálogo (mapeamento, cache e reserva local), memória do cliente no contexto do
consultor e heartbeat. O HTC OS é um httpx.MockTransport; o banco e o agente são dublês."""
from __future__ import annotations

import asyncio
import json
import secrets
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from brain.agents import consultant as mod
from brain.agents.consultant import ConsultantAgent
from brain.core import bus, db
from brain.core.agent_base import AgentResult
from brain.integrations import htc_os
from brain.settings import Settings
from brain.tools import call_tool, catalog

ITEM = {"code": "EXP-0042", "type": "experience", "title_pt": "Safári no deserto", "title_en": "Desert safari",
        "title_es": "Safari en el desierto", "title_ar": "رحلة السفاري", "description": "Dunas, jantar e show.",
        "emirate": "Dubai", "duration": "6h", "capacity": 6, "price_usd": 95.0, "unit": "per_person", "stars": None,
        "room": None, "board": None, "photo": "https://cdn.example.test/safari.jpg",
        # o HTC OS não manda, mas se mandasse não pode chegar ao agente
        "net_price": 40.0, "cost_usd": 40.0, "supplier": "Fornecedor X"}
LOCAL = {"id": "c1", "sku": "LOCAL-1", "kind": "experience", "name": "Safari local", "sell_price_usd": 120.0}
OPCOES = {"total": 1, "options": [{
    "id": "honeymoon-5n", "name": "Lua de mel 5 noites", "profile": "lua de mel", "profile_en": "honeymoon", "nights": 5,
    "pax_hint": "2 adultos", "description": "Dubai e Abu Dhabi a dois.", "cities": ["Dubai", "Abu Dhabi"],
    "estimate_usd": 4200, "estimate_basis": "2 adultos, 5 noites, hotel incluído, sem aéreo",
    "days": [{"day": 1, "note_interna": "x", "items": [
        {"code": "TKT00024", "type": "atracao", "title": "Burj Khalifa", "emirate": "Dubai", "start": "17:30", "end": "19:00",
         "duration_h": 1.5, "price_usd": 60, "pricing": "pessoa", "highlights": ["pôr do sol"], "net_price": 30, "supplier": "X"}]}],
    # o HTC OS não manda, mas se mandasse não pode chegar ao agente
    "cost_usd": 1000, "supplier": "Fornecedor X", "margin": 0.3}]}
CAMPOS = {"sku", "kind", "name", "description", "location", "duration", "capacity", "sell_price_usd", "price_basis",
          "star_rating", "room", "board", "photo", "variants", "source"}


class HTC:
    """HTC OS falso: rotas por caminho; `status` força resposta de erro; `cair` = erro de conexão."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status: int | None = None
        self.cair = False
        self.busca: Any = {"items": [ITEM]}
        self.item: dict[str, Any] | None = ITEM
        self.memoria: dict[str, Any] = {"found": False}
        self.opcoes: Any = OPCOES
        self.atraso = 0.0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.atraso:
            await asyncio.sleep(self.atraso)
        if self.cair:
            raise httpx.ConnectError(f"recusado (Authorization: {request.headers.get('Authorization')})")
        if self.status:
            return httpx.Response(self.status, json={"error": "x"})
        p = request.url.path
        if p == "/api/hub/catalog/search":
            return httpx.Response(200, json=self.busca)
        if p.startswith("/api/hub/catalog/item/"):
            return httpx.Response(200, json=self.item) if self.item else httpx.Response(404, json={"error": "not_found"})
        if p == "/api/hub/memory":
            return httpx.Response(200, json=self.memoria)
        if p == "/api/hub/trip-options":
            return httpx.Response(200, json=self.opcoes)
        if p == "/api/hub/ingest":
            return httpx.Response(200, json={"ok": True, "heartbeat": True})
        return httpx.Response(404)

    def caminhos(self) -> list[str]:
        return [r.url.path for r in self.requests]


@pytest.fixture
def token() -> str:
    return secrets.token_hex(16)


@pytest.fixture
def htc(monkeypatch: pytest.MonkeyPatch, token: str) -> HTC:
    fake = HTC()

    def configurar(**env: str) -> None:
        for k, v in {"HTC_OS_URL": "https://htc.example.test/", "HTC_OS_HUB_TOKEN": token, "APP_VERSION": "abc1234", **env}.items():
            monkeypatch.setenv(k, v)
        s = Settings(_env_file=None)  # type: ignore[call-arg]
        monkeypatch.setattr(htc_os, "get_settings", lambda: s)

    configurar()
    fake.configurar = configurar  # type: ignore[attr-defined]
    monkeypatch.setattr(htc_os, "_transport", httpx.MockTransport(fake))
    monkeypatch.setattr(htc_os, "_cache_busca", {})
    monkeypatch.setattr(htc_os, "_versao", None)
    return fake


@pytest.fixture
def local_db(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """catalog_items local (reserva): guarda o SQL executado."""
    sqls: list[str] = []

    async def fetch(sql: str, *a: Any) -> list[dict[str, Any]]:
        sqls.append(sql)
        return [dict(LOCAL)]

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        sqls.append(sql)
        return dict(LOCAL) if a and a[0] in ("LOCAL-1", "c1") else None

    monkeypatch.setattr(db, "fetch", fetch)
    monkeypatch.setattr(db, "fetchrow", fetchrow)
    return sqls


def corpo(res: dict[str, Any]) -> Any:
    return json.loads(res["content"][0]["text"])


# ───────────────────────── catálogo ─────────────────────────

async def test_search_catalog_mapeia_item_do_htc_os(htc: HTC, local_db: list[str], token: str) -> None:
    out = corpo(await call_tool(catalog.search_catalog, {"query": "safari", "kind": "experience", "emirate": "Dubai",
                                                         "language": "pt-BR", "limit": 5}))
    (item,) = out
    assert set(item) == CAMPOS                      # lista fechada: nada de net_price, custo ou fornecedor
    assert item == {"sku": "EXP-0042", "kind": "experience", "name": "Safári no deserto", "description": "Dunas, jantar e show.",
                    "location": "Dubai", "duration": "6h", "capacity": 6, "sell_price_usd": 95.0, "price_basis": "per_person",
                    "star_rating": None, "room": None, "board": None, "photo": "https://cdn.example.test/safari.jpg", "variants": [],
                    "source": "htc_os"}
    assert local_db == []                           # não tocou no catálogo local
    (req,) = htc.requests
    assert req.url.path == "/api/hub/catalog/search"
    assert dict(req.url.params) == {"q": "safari", "emirate": "Dubai", "limit": "5"}  # experience não existe no HTC OS: sem filtro de tipo
    assert req.headers["Authorization"] == f"Bearer {token}" and req.headers["X-HTC"] == "1"


async def test_search_catalog_nome_em_ingles_sem_idioma_e_resposta_em_lista(htc: HTC, local_db: list[str]) -> None:
    htc.busca = [ITEM]                              # a busca pode vir como lista direto
    (item,) = corpo(await call_tool(catalog.search_catalog, {"query": "safari", "language": "ru"}))
    assert item["name"] == "Desert safari" and item["source"] == "htc_os"


async def test_busca_igual_usa_cache_de_60s(htc: HTC, local_db: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    t = [1000.0]
    monkeypatch.setattr(htc_os, "_relogio", lambda: t[0])
    await call_tool(catalog.search_catalog, {"query": "safari"})
    await call_tool(catalog.search_catalog, {"query": "Safari "})
    assert len(htc.requests) == 1
    t[0] += 61
    await call_tool(catalog.search_catalog, {"query": "safari"})
    assert len(htc.requests) == 2


@pytest.mark.parametrize("caso", ["erro", "vazio", "desligado", "caiu"])
async def test_search_catalog_cai_no_catalogo_local(htc: HTC, local_db: list[str], caso: str) -> None:
    if caso == "erro":
        htc.status = 500
    elif caso == "vazio":
        htc.busca = {"items": []}
    elif caso == "caiu":
        htc.cair = True
    else:
        htc.configurar(HTC_OS_URL="")  # type: ignore[attr-defined]
    out = corpo(await call_tool(catalog.search_catalog, {"query": "safari"}))
    assert out == [{**LOCAL, "source": "local_fallback"}]
    assert any("FROM catalog_items" in s for s in local_db)
    if caso == "desligado":
        assert htc.requests == []


async def test_get_item_pelo_code_do_htc_os_e_reserva_local(htc: HTC, local_db: list[str]) -> None:
    item = corpo(await call_tool(catalog.get_item, {"sku": "EXP-0042", "language": "es"}))
    assert set(item) == CAMPOS and item["name"] == "Safari en el desierto" and item["source"] == "htc_os"
    assert htc.caminhos() == ["/api/hub/catalog/item/EXP-0042"] and local_db == []

    htc.item = None                                 # 404 no HTC OS → catálogo local
    assert corpo(await call_tool(catalog.get_item, {"sku": "LOCAL-1"})) == {**LOCAL, "source": "local_fallback"}
    assert corpo(await call_tool(catalog.get_item, {"sku": "NAO-EXISTE"})) == {"found": False, "source": "local_fallback"}


async def test_erro_do_htc_os_nao_vaza_token_no_log(htc: HTC, token: str, capsys: pytest.CaptureFixture[str]) -> None:
    htc.cair = True
    assert await htc_os.catalogo_buscar("x") is None
    assert await htc_os.catalogo_item("EXP-1") is None
    assert await htc_os.memoria_cliente(external_id="whatsapp:971500000001") is None
    assert token not in capsys.readouterr().out


# ───────────────────────── memória do cliente no contexto ─────────────────────────

LEAD = {"id": "11111111-2222-3333-4444-555555555555", "channel": "whatsapp", "channel_user_id": "971500000001",
        "market_code": "AE", "phone": "+971 50 000 0001"}
CONV = {"id": "99999999-8888-7777-6666-555555555555", "status": "ai", "agent_session_id": None, "first_response_ms": 1}
EVENT = {"channel": "whatsapp", "channel_user_id": "971500000001", "text": "Oi, de novo por aqui", "message_id": "wamid.1"}
TRIAGE = {"market_code": "AE", "language": "pt", "intent": "inquiry"}
MEMORIA = {"found": True, "contact_id": "ct_1", "name": "Ana Souza",
           "memory": {"prefere": "hotel na praia", "alergia": "camarão", "extra": "x" * 3000},
           "last_trip": {"code": "HTC-2026-118", "stage": "done", "stage_label": "Concluída", "arrival": "2026-03-02",
                         "departure": "2026-03-09"}}


@pytest.fixture
def consultor(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Consultor com banco, bus e modelo falsos; devolve os prompts que chegariam ao modelo."""
    prompts: list[str] = []

    async def upsert_lead(*a: Any, **k: Any) -> dict[str, Any]:
        return dict(LEAD)

    async def open_conversation(*a: Any, **k: Any) -> dict[str, Any]:
        return dict(CONV)

    async def nada(*a: Any, **k: Any) -> None:
        return None

    async def fetchrow(q: str, *a: Any) -> dict[str, Any] | None:
        return {"n": 0}

    async def fetch(q: str, *a: Any) -> list[dict[str, Any]]:
        return []

    for name, fn in (("upsert_lead", upsert_lead), ("open_conversation", open_conversation), ("log_message", nada),
                     ("fetchrow", fetchrow), ("fetch", fetch), ("execute", nada)):
        monkeypatch.setattr(db, name, fn)
    monkeypatch.setattr(bus, "publish", nada)
    real_sleep = asyncio.sleep

    async def sleep(delay: float, *a: Any, **k: Any) -> None:   # debounce de 6 s
        await real_sleep(0)

    monkeypatch.setattr(mod.asyncio, "sleep", sleep)

    async def run(self: Any, prompt: str, *a: Any, **k: Any) -> AgentResult:
        prompts.append(prompt)
        return AgentResult(text="", status="error", error="parar aqui")

    monkeypatch.setattr(ConsultantAgent, "run", run)
    monkeypatch.setattr(ConsultantAgent, "_on_failure", nada)
    return prompts


async def test_memoria_entra_no_contexto_do_consultor(htc: HTC, consultor: list[str]) -> None:
    htc.memoria = MEMORIA
    await ConsultantAgent().handle_inbound(dict(EVENT), dict(TRIAGE))
    (prompt,) = consultor
    assert "Memória do cliente (HTC OS)" in prompt
    assert "nome: Ana Souza" in prompt
    assert '"prefere":"hotel na praia"' in prompt          # JSON compacto
    assert "última viagem: HTC-2026-118 · Concluída · 2026-03-02 a 2026-03-09" in prompt
    bloco = prompt.split("Memória do cliente (HTC OS)", 1)[1]
    assert len(bloco.split("memória: ", 1)[1].split("\n", 1)[0]) == mod.MEMORIA_MAX_CHARS
    (req,) = htc.requests
    assert req.url.path == "/api/hub/memory" and dict(req.url.params) == {"external_id": "whatsapp:971500000001"}


async def test_memoria_busca_pelo_telefone_se_o_external_id_nao_existe(htc: HTC, monkeypatch: pytest.MonkeyPatch) -> None:
    respostas = iter([{"found": False}, MEMORIA])
    chamadas: list[dict[str, Any]] = []

    async def memoria_cliente(external_id: str | None = None, phone: str | None = None) -> dict[str, Any] | None:
        chamadas.append({"external_id": external_id, "phone": phone})
        return next(respostas)

    monkeypatch.setattr(htc_os, "memoria_cliente", memoria_cliente)
    bloco = await mod.memoria_htc_os(dict(LEAD))
    assert "nome: Ana Souza" in bloco
    assert chamadas == [{"external_id": "whatsapp:971500000001", "phone": None},
                        {"external_id": None, "phone": "+971 50 000 0001"}]


async def test_htc_os_memoria_por_telefone_vai_em_e164(htc: HTC) -> None:
    htc.memoria = MEMORIA
    assert (await htc_os.memoria_cliente(phone="+971 50 000 0001"))["found"] is True
    assert dict(htc.requests[0].url.params) == {"phone": "+971500000001"}


@pytest.mark.parametrize("caso", ["caiu", "erro", "nao_encontrado", "desligado"])
async def test_sem_bloco_de_memoria_quando_falha(htc: HTC, consultor: list[str], caso: str) -> None:
    htc.memoria = MEMORIA
    if caso == "caiu":
        htc.cair = True
    elif caso == "erro":
        htc.status = 503
    elif caso == "nao_encontrado":
        htc.memoria = {"found": False}
    else:
        htc.configurar(HTC_OS_URL="")  # type: ignore[attr-defined]
    await ConsultantAgent().handle_inbound(dict(EVENT), dict(TRIAGE))
    (prompt,) = consultor
    assert "Memória do cliente" not in prompt
    assert "[mensagem do cliente agora]" in prompt          # a resposta segue normalmente


async def test_memoria_lenta_nao_segura_alem_do_timeout(htc: HTC, monkeypatch: pytest.MonkeyPatch) -> None:
    htc.memoria = MEMORIA
    htc.atraso = 5.0
    monkeypatch.setattr(htc_os, "CONSULTA_TIMEOUT_S", 0.05)
    t0 = asyncio.get_running_loop().time()
    assert await mod.memoria_htc_os(dict(LEAD)) == ""
    assert asyncio.get_running_loop().time() - t0 < 1.0


# ───────────────────────── heartbeat ─────────────────────────

async def test_heartbeat_monta_o_payload(htc: HTC, monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    ultima = datetime(2026, 12, 20, 14, 30, 5, tzinfo=UTC)
    sqls: list[str] = []

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        sqls.append(" ".join(sql.split()))
        return {"n": 3} if "htc_os_outbox" in sql else {"created_at": ultima}

    monkeypatch.setattr(db, "fetchrow", fetchrow)
    monkeypatch.setattr(htc_os, "agora", lambda: datetime(2026, 12, 20, 15, 0, tzinfo=UTC))
    assert await htc_os.heartbeat() == {"ok": True, "heartbeat": True}
    (req,) = htc.requests
    assert str(req.url) == "https://htc.example.test/api/hub/ingest"
    assert req.headers["Authorization"] == f"Bearer {token}" and req.headers["X-HTC"] == "1"
    assert json.loads(req.content) == {"event": "heartbeat", "source": "huda", "at": "2026-12-20T15:00:00Z",
                                       "version": "abc1234", "outbox_pending": 3, "last_message_at": "2026-12-20T14:30:05Z"}
    assert any("status = 'pending'" in s for s in sqls)
    assert any("direction = 'in' AND author = 'client'" in s for s in sqls)


async def test_heartbeat_sem_mensagem_e_banco_fora_manda_null(htc: HTC, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        if "htc_os_outbox" in sql:
            raise OSError("banco fora")
        return None

    monkeypatch.setattr(db, "fetchrow", fetchrow)
    await htc_os.heartbeat()
    body = json.loads(htc.requests[0].content)
    assert body["outbox_pending"] is None and body["last_message_at"] is None
    assert "event_id" not in body and "external_id" not in body


async def test_heartbeat_desligado_ou_com_erro_nao_levanta(htc: HTC, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        return None

    monkeypatch.setattr(db, "fetchrow", fetchrow)
    htc.cair = True
    assert await htc_os.heartbeat() is None
    htc.configurar(HTC_OS_URL="")  # type: ignore[attr-defined]
    n = len(htc.requests)
    assert await htc_os.heartbeat() is None and len(htc.requests) == n


def test_scheduler_tem_heartbeat_e_retencao() -> None:
    from brain.core import scheduler
    jobs = {j.id: j for j in scheduler.build().get_jobs()}
    assert jobs["htc_os_heartbeat"].trigger.interval.total_seconds() == 300
    trig = str(jobs["retention"].trigger)
    assert "hour='4'" in trig and "minute='30'" in trig and "Asia/Dubai" in str(jobs["retention"].trigger.timezone)


def test_item_no_formato_real_do_htc_os():
    """Campos como o HTC OS manda (server/hub.js catalogForClient): desc_*, duration_h, pricing, room_type, image, variants."""
    from brain.tools.catalog import _do_htc_os, _kind_htc_os
    real = {"code": "TKT00026", "type": "atracao", "title_pt": "Burj Khalifa no topo", "title_en": "Burj Khalifa At the Top",
            "title_ar": "برج خليفة", "desc_pt": "Andar 148.", "desc_en": "Level 148.", "emirate": "Dubai", "duration_h": 1.5,
            "capacity": None, "price_usd": 210.68, "pricing": "pessoa", "stars": None, "room_type": None, "board": None,
            "image": "https://highclass.llc/assets/fotos/burj.jpg",
            "variants": [{"code": "TKT00024", "label": "Nível 124", "capacity": None, "pricing": "pessoa", "price_usd": 60, "duration_h": 1}]}
    pt = _do_htc_os(real, "pt")
    assert pt["name"] == "Burj Khalifa no topo" and pt["description"] == "Andar 148." and pt["duration"] == 1.5
    assert pt["photo"].endswith("burj.jpg") and pt["price_basis"] == "pessoa"
    assert pt["variants"][0]["sku"] == "TKT00024" and pt["variants"][0]["sell_price_usd"] == 60
    assert _do_htc_os(real, "ar")["name"] == "برج خليفة" and _do_htc_os(real, "ar")["description"] == "Level 148."
    assert _kind_htc_os("experience") is None and _kind_htc_os("hotel") == "hotel" and _kind_htc_os("insurance") == "seguro"


def test_prompt_do_consultor_preco_null_e_variantes():
    """Item do HTC OS sem preço (sell_price_usd null) vai para a equipe, sem estimativa; variante pelo nº de pessoas."""
    from pathlib import Path
    texto = (Path(__file__).resolve().parents[1] / "prompts" / "consultant.md").read_text(encoding="utf-8")
    paragrafo = next(p for p in texto.split("\n\n") if p.startswith("O catálogo (`search_catalog`) traz a Price List 2026"))
    assert "sem `sell_price_usd` (null), não diga valor nenhum nem estime" in paragrafo
    assert "a equipe confirma o valor e chame `ask_team` com o item e o que o cliente pediu" in paragrafo
    assert "Quando o item tiver `variants`, use o preço da variante" in paragrafo
    assert "IA" not in paragrafo.split()


# ───────────────────────── variação pelo tamanho do grupo ─────────────────────────

AUH = {"code": "TOUR-AUH", "type": "tour", "title_pt": "Abu Dhabi dia inteiro", "emirate": "Abu Dhabi", "price_usd": 400,
       "pricing": "veiculo",
       "variants": [{"code": "AUH-BUS", "label": "Mini Bus até 35 pessoas", "capacity": None, "price_usd": 900, "pricing": "veiculo"},
                    {"code": "AUH-SUV", "label": "SUV", "capacity": None, "price_usd": 550, "pricing": "veiculo"},
                    {"code": "AUH-SEDAN", "label": "Sedan", "capacity": None, "price_usd": 400, "pricing": "veiculo"},
                    {"code": "AUH-VAN", "label": "Van up to 12 pax", "capacity": None, "price_usd": 700, "pricing": "veiculo"}]}


@pytest.mark.parametrize(("variante", "cap"), [
    ({"label": "Mini Bus até 35 pessoas"}, 35), ({"label": "Van up to 12 pax"}, 12), ({"label": "Coaster 22 seats"}, 22),
    ({"label": "7-seater"}, 7), ({"label": "Lexus 4 pax"}, 4), ({"label": "Sedan"}, 3), ({"label": "GMC SUV"}, 6),
    ({"label": "Hasta 8 personas"}, 8), ({"label": "X", "capacity": 10}, 10), ({"label": "Nível 124"}, None),
])
def test_capacidade_da_variacao(variante: dict[str, Any], cap: int | None) -> None:
    assert catalog._capacidade(variante) == cap


async def test_casal_nao_recebe_mini_bus_35(htc: HTC, local_db: list[str]) -> None:
    htc.busca = {"items": [AUH]}
    (item,) = corpo(await call_tool(catalog.search_catalog, {"query": "Abu Dhabi", "adults": 2, "children": 0}))
    skus = [v["sku"] for v in item["variants"]]
    assert skus[0] == "AUH-SEDAN" and item["variants"][0]["recommended"] is True
    assert skus[-1] == "AUH-BUS" and item["variants"][-1]["note"] == "para grupos"
    assert skus == ["AUH-SEDAN", "AUH-SUV", "AUH-VAN", "AUH-BUS"] and item["group_pax"] == 2
    assert sum(1 for v in item["variants"] if v.get("recommended")) == 1


async def test_grupo_de_20_escolhe_mini_bus(htc: HTC, local_db: list[str]) -> None:
    htc.item = AUH
    item = corpo(await call_tool(catalog.get_item, {"sku": "TOUR-AUH", "pax": 20}))
    primeira = item["variants"][0]
    assert primeira["sku"] == "AUH-BUS" and primeira["recommended"] is True and primeira["fits_group"] is True
    assert "note" not in primeira
    assert all(v["fits_group"] is False for v in item["variants"][1:])     # Van 12, SUV, Sedan: pequenas demais


async def test_sem_pax_variantes_intactas(htc: HTC, local_db: list[str]) -> None:
    htc.busca = {"items": [AUH]}
    (item,) = corpo(await call_tool(catalog.search_catalog, {"query": "Abu Dhabi"}))
    assert [v["sku"] for v in item["variants"]] == ["AUH-BUS", "AUH-SUV", "AUH-SEDAN", "AUH-VAN"]
    assert "group_pax" not in item and all("recommended" not in v for v in item["variants"])


def test_prompts_variacao_pelo_tamanho_do_grupo() -> None:
    from pathlib import Path
    raiz = Path(__file__).resolve().parents[1] / "prompts"
    for nome in ("consultant.md", "consultant_builder.md"):
        texto = (raiz / nome).read_text(encoding="utf-8")
        assert "variação pelo tamanho do grupo" in texto and "nunca ofereça veículo ou passeio para 35 pessoas a um casal" in texto


# ───────────────────────── roteiros-modelo (trip-options) e data no catálogo ─────────────────────────

async def test_opcoes_viagem_sucesso(htc: HTC, token: str) -> None:
    dados = await htc_os.opcoes_viagem(profile="honeymoon", nights=5, lang="pt")
    assert dados == OPCOES
    (req,) = htc.requests
    assert req.url.path == "/api/hub/trip-options"
    assert dict(req.url.params) == {"profile": "honeymoon", "nights": "5", "lang": "pt", "limit": "6"}
    assert req.headers["Authorization"] == f"Bearer {token}" and req.headers["X-HTC"] == "1"


@pytest.mark.parametrize("caso", ["erro", "caiu", "invalido", "desligado"])
async def test_opcoes_viagem_erro_ou_desligado_e_none(htc: HTC, caso: str) -> None:
    if caso == "erro":
        htc.status = 500
    elif caso == "caiu":
        htc.cair = True
    elif caso == "invalido":
        htc.opcoes = {"total": 0}
    else:
        htc.configurar(HTC_OS_URL="")  # type: ignore[attr-defined]
    assert await htc_os.opcoes_viagem() is None
    if caso == "desligado":
        assert htc.requests == []


async def test_trip_options_lista_fechada_de_campos(htc: HTC) -> None:
    out = corpo(await call_tool(catalog.trip_options, {"profile": "honeymoon", "nights": 5, "language": "pt-BR"}))
    assert out["available"] is True and out["total"] == 1
    (opcao,) = out["options"]
    assert set(opcao) == set(catalog.CAMPOS_OPCAO)          # nada de custo, margem nem fornecedor
    (dia,) = opcao["days"]
    assert set(dia) == {"day", "items"}
    (item,) = dia["items"]
    assert set(item) == set(catalog.CAMPOS_ITEM_DIA)
    assert item["title"] == "Burj Khalifa" and item["price_usd"] == 60
    assert opcao["estimate_usd"] == 4200 and opcao["estimate_basis"].startswith("2 adultos")
    assert dict(htc.requests[0].url.params)["lang"] == "pt"
    assert dict(htc.requests[0].url.params)["limit"] == "3"       # padrão enxuto


@pytest.mark.parametrize(("pedido", "esperado"), [(None, "3"), (2, "2"), (6, "6"), (50, "6"), (0, "3"), ("x", "3")])
async def test_trip_options_limit_padrao_3_max_6(htc: HTC, pedido: Any, esperado: str) -> None:
    args: dict[str, Any] = {"profile": "honeymoon"}
    if pedido is not None:
        args["limit"] = pedido
    await call_tool(catalog.trip_options, args)
    assert dict(htc.requests[0].url.params)["limit"] == esperado


async def test_trip_options_corta_opcoes_highlights_e_nulos(htc: HTC) -> None:
    base = OPCOES["options"][0]
    item = {**base["days"][0]["items"][0], "highlights": ["a", "b", "c", "d"], "start": None, "end": None, "emirate": None}
    opcao = {**base, "days": [{"day": 1, "items": [item]}]}
    htc.opcoes = {"total": 5, "options": [{**opcao, "id": f"op{n}"} for n in range(5)]}   # HTC OS ignorou o limit
    out = corpo(await call_tool(catalog.trip_options, {"profile": "honeymoon"}))
    assert [o["id"] for o in out["options"]] == ["op0", "op1", "op2"] and out["total"] == 5
    (it,) = out["options"][0]["days"][0]["items"]
    assert it["highlights"] == ["a", "b"]
    assert not {"start", "end", "emirate"} & set(it) and None not in it.values()
    assert it["title"] == "Burj Khalifa" and "net_price" not in it and "supplier" not in it


@pytest.mark.parametrize("caso", ["erro", "desligado"])
async def test_trip_options_sem_htc_os_available_false(htc: HTC, caso: str) -> None:
    if caso == "erro":
        htc.status = 503
    else:
        htc.configurar(HTC_OS_URL="")  # type: ignore[attr-defined]
    assert corpo(await call_tool(catalog.trip_options, {"profile": "family"})) == {"available": False}


async def test_search_catalog_repassa_travel_date_e_temporada(htc: HTC, local_db: list[str]) -> None:
    htc.busca = {"items": [{**ITEM, "season_from": "2026-10-15", "season_to": "2027-04-15"}]}
    (item,) = corpo(await call_tool(catalog.search_catalog, {"query": "safari", "travel_date": "2027-01-10"}))
    assert dict(htc.requests[0].url.params) == {"q": "safari", "limit": "8", "date": "2027-01-10"}
    assert item["season_from"] == "2026-10-15" and item["season_to"] == "2027-04-15" and "event_date" not in item
    # sem travel_date: nada de date na consulta (e a data entra na chave do cache)
    await call_tool(catalog.search_catalog, {"query": "safari"})
    assert "date" not in dict(htc.requests[1].url.params)


async def test_ficha_fora_do_contexto_em_in_trip_support(htc: HTC, consultor: list[str]) -> None:
    await ConsultantAgent().handle_inbound(dict(EVENT), dict(TRIAGE))
    await ConsultantAgent().handle_inbound(dict(EVENT), {**TRIAGE, "intent": "in_trip_support"})
    normal, em_viagem = consultor
    assert "[ficha da viagem: uso interno]" in normal
    assert normal.index("</perfil_lead>") < normal.index("[ficha da viagem") < normal.index("[histórico da conversa")
    assert "[ficha da viagem" not in em_viagem
