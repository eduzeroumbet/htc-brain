"""build_quote aceita o uuid do catalog_items ou o code/sku do HTC OS (bug em produção: a Huda passava o code devolvido
pelo search_catalog, ex.: HTL00102, e o `id = ANY($1::uuid[])` estourava UUID inválido).

Sem banco e sem rede: db e a integração do HTC OS são trocados por dublês.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from brain.tools import call_tool, ops, quotes, resolution

UUID_LOCAL = "6f1c2a9e-3b4d-4e5f-8a7b-9c0d1e2f3a4b"
LOCAL = {"id": UUID_LOCAL, "sku": "LOC-001", "name": "Safari no deserto", "sell_price_usd": 100, "net_price_usd": 60,
         "seasonality": {"2026-12-20/2027-01-05": 1.5}, "price_basis": "per_person"}
LOCAL_SEM_PRECO = {"id": "0b1c2a9e-3b4d-4e5f-8a7b-9c0d1e2f3a4b", "sku": "LOC-000", "name": "Sob consulta",
                   "sell_price_usd": 0, "net_price_usd": 0, "seasonality": {}, "price_basis": "flat"}
HTC = {
    "HTL00102": {"code": "HTL00102", "type": "hotel", "title_pt": "Atlantis The Palm", "title_en": "Atlantis", "price_usd": 450,
                 "pricing": "per_room_night", "cost_usd": 300, "supplier": "segredo"},
    "TKT00015": {"code": "TKT00015", "type": "atracao", "title_en": "Burj Khalifa 124", "price_usd": None,
                 "variants": [{"code": "TKT00015-P", "label": "Prime", "price_usd": 120, "pricing": "per_person"},
                              {"code": "TKT00015-N", "label": "Non-prime", "price_usd": 60}]},
    "TDS00001": {"code": "TDS00001", "type": "tour", "title_en": "Sob consulta", "price_usd": None},
    "SEA00001": {"code": "SEA00001", "type": "tour", "title_en": "Dhow", "price_usd": 80,
                 "season_from": "2026-10-15", "season_to": "2027-04-15"},
}


def _out(r: dict[str, Any]) -> dict[str, Any]:
    return json.loads(r["content"][0]["text"])


@pytest.fixture
def cenario(monkeypatch) -> dict[str, Any]:
    st: dict[str, Any] = {"sql": [], "htc": [], "insert": None, "enabled": True}

    async def fetch(sql: str, *a: Any) -> list[dict[str, Any]]:
        st["sql"].append((sql, a))
        uuids, refs = a
        assert all(len(u) == 36 for u in uuids)           # só uuid válido vai para o ::uuid[]
        return [r for r in (LOCAL, LOCAL_SEM_PRECO) if r["id"] in uuids or r["sku"] in refs]

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        if sql.lstrip().startswith("INSERT INTO quotes"):
            st["insert"] = a
            return {"id": "q1"}
        return None

    async def execute(sql: str, *a: Any) -> str:
        return "OK"

    async def fx(cur: str) -> float:
        return 1.0

    async def catalogo_item(code: str | None) -> dict[str, Any] | None:
        st["htc"].append(code)
        return HTC.get(str(code))

    monkeypatch.setattr(quotes.db, "fetch", fetch)
    monkeypatch.setattr(quotes.db, "fetchrow", fetchrow)
    monkeypatch.setattr(quotes.db, "execute", execute)
    monkeypatch.setattr(quotes, "fx", fx)
    monkeypatch.setattr(quotes.htc_os, "enabled", lambda: st["enabled"])
    monkeypatch.setattr(quotes.htc_os, "catalogo_item", catalogo_item)
    return st


async def _cotar(itens: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return _out(await call_tool(quotes.build_quote, {"lead_id": "l1", "market_code": "BR", "items": itens, **extra}))


async def test_uuid_do_catalogo_local_como_antes(cenario) -> None:
    out = await _cotar([{"catalog_item_id": UUID_LOCAL, "qty": 2, "date": "2027-01-01"}])
    assert out["subtotal_usd"] == 300 and out["margin_pct"] == 40.0        # temporada 1.5x aplicada
    assert out["lines"][0]["catalog_item_id"] == UUID_LOCAL and out["lines"][0]["unit_net_usd"] == 90
    assert cenario["htc"] == []


async def test_sku_fora_do_htc_os_cai_no_local(cenario) -> None:
    out = await _cotar([{"catalog_item_id": "LOC-001"}])
    linha = out["lines"][0]
    assert linha["catalog_item_id"] == UUID_LOCAL and linha["sku"] == "LOC-001" and out["total_usd"] == 100
    assert cenario["htc"] == ["LOC-001"] and cenario["sql"][0][1] == ([], ["LOC-001"])   # HTC OS primeiro, local depois


async def test_mesmo_sku_nos_dois_usa_preco_do_htc_os(cenario, monkeypatch) -> None:
    # catalog_items local defasado: mesmo sku com outro preço; vale o do HTC OS e o local nem é consultado
    monkeypatch.setitem(HTC, "LOC-001", {"code": "LOC-001", "type": "tour", "title_pt": "Safari no deserto", "price_usd": 130,
                                         "pricing": "per_person"})
    out = await _cotar([{"catalog_item_id": "LOC-001", "qty": 2}])
    linha = out["lines"][0]
    assert linha["unit_sell_usd"] == 130 and linha["source"] == "htc_os" and linha["catalog_item_id"] is None
    assert out["subtotal_usd"] == 260 and cenario["sql"] == []


async def test_htc_os_desligado_cai_no_local(cenario, monkeypatch) -> None:
    monkeypatch.setitem(HTC, "LOC-001", {"code": "LOC-001", "price_usd": 130})
    cenario["enabled"] = False
    out = await _cotar([{"catalog_item_id": "LOC-001"}])
    assert out["lines"][0]["catalog_item_id"] == UUID_LOCAL and out["total_usd"] == 100 and cenario["htc"] == []


async def test_code_so_no_htc_os_usa_preco_de_venda_e_guarda_code(cenario) -> None:
    out = await _cotar([{"catalog_item_id": "HTL00102", "qty": 3, "date": "2027-02-01"}])
    linha = out["lines"][0]
    assert cenario["htc"] == ["HTL00102"]
    assert linha["catalog_item_id"] is None and linha["sku"] == "HTL00102" and linha["source"] == "htc_os"
    assert linha["name"] == "Atlantis The Palm" and linha["unit_sell_usd"] == 450 and linha["price_basis"] == "per_room_night"
    assert linha["unit_net_usd"] is None and "cost_usd" not in json.dumps(out) and "segredo" not in json.dumps(out)
    assert out["subtotal_usd"] == 1350 and out["margin_pct"] is None          # sem custo: margem desconhecida
    ins = cenario["insert"]
    assert ins[3] == out["lines"] and ins[9] is None and ins[10] is None      # items jsonb, margin_usd, margin_pct


async def test_mistura_uuid_sku_e_code(cenario) -> None:
    out = await _cotar([{"catalog_item_id": UUID_LOCAL}, {"catalog_item_id": "LOC-001"}, {"catalog_item_id": "HTL00102"}])
    assert out["subtotal_usd"] == 650 and cenario["htc"] == ["LOC-001", "HTL00102"]
    assert cenario["sql"][0][1] == ([UUID_LOCAL], ["LOC-001"])      # HTL00102 veio do HTC OS: não vai ao catalog_items


async def test_code_com_preco_so_nas_variacoes(cenario) -> None:
    out = await _cotar([{"catalog_item_id": "TKT00015"}])
    assert "variant_sku" in out["error"]
    out = await _cotar([{"catalog_item_id": "TKT00015", "variant_sku": "TKT00015-P", "qty": 2}])
    linha = out["lines"][0]
    assert linha["unit_sell_usd"] == 120 and linha["variant_sku"] == "TKT00015-P" and linha["name"] == "Burj Khalifa 124 — Prime"
    assert out["subtotal_usd"] == 240
    assert "não existe" in (await _cotar([{"catalog_item_id": "TKT00015", "variant_sku": "XX"}]))["error"]


async def test_code_fora_de_temporada(cenario) -> None:
    assert "fora de temporada" in (await _cotar([{"catalog_item_id": "SEA00001", "date": "2027-06-01"}]))["error"]
    assert (await _cotar([{"catalog_item_id": "SEA00001", "date": "2027-01-10"}]))["subtotal_usd"] == 80


async def test_item_sem_preco_nao_cota(cenario) -> None:
    for ref in ("TDS00001", "LOC-000"):
        out = await _cotar([{"catalog_item_id": ref}])
        assert out["error"] == f"item {ref} sem preço no catálogo: passe a proposta para a equipe"
    assert cenario["insert"] is None


async def test_item_inexistente_erro_claro_sem_sql(cenario) -> None:
    out = await _cotar([{"catalog_item_id": "NAO00000"}])
    assert "NAO00000 não existe no catálogo" in out["error"]
    # uuid desconhecido não vai ao HTC OS; HTC OS desligado também dá erro claro
    out = await _cotar([{"catalog_item_id": "11111111-2222-3333-4444-555555555555"}])
    assert "não existe no catálogo" in out["error"] and cenario["htc"] == ["NAO00000"]
    cenario["enabled"] = False
    assert "HTL00102 não existe no catálogo" in (await _cotar([{"catalog_item_id": "HTL00102"}]))["error"]
    assert "catalog_item_id" in (await _cotar([{"qty": 1}]))["error"]
    assert cenario["insert"] is None


def test_descricao_da_tool_fala_do_code() -> None:
    t = quotes.build_quote                                     # SdkMcpTool (.description) ou stub (._tool_meta)
    descricao = getattr(t, "description", None) or getattr(t, "_tool_meta", ("", ""))[1]
    assert "code/sku devolvido pelo search_catalog" in descricao


async def test_aceite_com_item_sem_custo_grava_custo_e_margem_nulos(monkeypatch) -> None:
    itens = [{"catalog_item_id": None, "sku": "HTL00102", "qty": 1, "date": "2027-02-01", "unit_sell_usd": 450, "unit_net_usd": None}]
    gravado: dict[str, Any] = {}

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        if "FROM quotes" in sql:
            return {"id": "q1", "lead_id": "l1", "market_code": "BR", "status": "sent", "valid_until": None, "vencida": False,
                    "items": itens, "total_usd": 450}
        if sql.lstrip().startswith("UPDATE quotes"):
            return {"id": "q1"}
        if "INSERT INTO bookings" in sql:
            gravado["args"] = a
            return {"id": "b1", "ref": a[0]}
        return None

    async def execute(sql: str, *a: Any) -> str:
        return "OK"

    monkeypatch.setattr(quotes.db, "fetchrow", fetchrow)
    monkeypatch.setattr(quotes.db, "execute", execute)
    out = _out(await call_tool(quotes.accept_quote, {"quote_id": "q1"}))
    assert out["booking_id"] == "b1" and gravado["args"][8] is None and gravado["args"][9] is None


async def test_confirmacao_de_fornecedor_pelo_sku_da_linha(monkeypatch) -> None:
    itens = [{"catalog_item_id": UUID_LOCAL, "sku": "LOC-001"}, {"catalog_item_id": None, "sku": "HTL00102"}]
    estado = {"confs": [{"catalog_item_id": UUID_LOCAL, "confirmed": True}]}

    class Con:
        async def fetchrow(self, sql: str, *a: Any) -> dict[str, Any]:
            return {"items": itens, "supplier_confirmations": estado["confs"], "status": "confirming"}

        async def execute(self, sql: str, *a: Any) -> str:
            estado["status"] = a[2]
            return "OK"

    class Ctx:
        def __init__(self, v: Any) -> None:
            self.v = v

        async def __aenter__(self) -> Any:
            return self.v

        async def __aexit__(self, *a: Any) -> None:
            return None

    con = Con()
    con.transaction = lambda: Ctx(None)  # type: ignore[attr-defined]

    class Pool:
        def acquire(self) -> Ctx:
            return Ctx(con)

    async def pool() -> Pool:
        return Pool()

    monkeypatch.setattr(ops.db, "pool", pool)
    out = _out(await call_tool(ops.record_supplier_confirmation, {"booking_id": "b1", "catalog_item_id": "HTL00102", "confirmed": True}))
    assert out["status"] == "confirmed"


@pytest.mark.parametrize("ref, achado, id_gravado, sku_gravado", [
    ("HTL00102", None, None, "HTL00102"),                        # só no HTC OS: uuid NULL, code em issuances.sku
    ("LOC-001", {"id": UUID_LOCAL}, UUID_LOCAL, "LOC-001"),      # sku com uuid local: grava o uuid
    (UUID_LOCAL, None, UUID_LOCAL, None),                        # uuid: como antes
])
async def test_emissao_com_code_do_htc_os_nao_estoura_sql(monkeypatch, ref, achado, id_gravado, sku_gravado) -> None:
    st: dict[str, Any] = {"select": []}

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        if "FROM catalog_items" in sql:
            st["select"].append(a)
            return achado
        if sql.lstrip().startswith("INSERT INTO issuances"):
            st["sql"], st["args"] = sql, a
            return {"id": "i1"}
        return None

    monkeypatch.setattr(resolution.db, "fetchrow", fetchrow)
    out = _out(await call_tool(resolution.request_issuance, {"booking_id": "b1", "catalog_item_id": ref, "kind": "voucher",
                                                            "provider": "direct", "service_date": "2027-02-01"}))
    assert out["issuance_id"] == "i1"
    colunas = st["sql"].split("(", 1)[1].split(")", 1)[0].replace(" ", "").split(",")
    gravado = dict(zip(colunas, st["args"]))
    assert gravado["catalog_item_id"] == id_gravado and gravado.get("sku") == sku_gravado
    assert st["select"] == ([] if sku_gravado is None else [(ref,)])   # uuid não é procurado por sku
