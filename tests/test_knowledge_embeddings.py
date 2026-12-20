"""Busca por significado (BGE-M3 local via TEI) em brain/tools/knowledge.py e scripts/reembed_knowledge.py.

HTTP é httpx.MockTransport e o banco é um dublê que só registra o SQL: nada sai daqui.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from brain.tools import call_tool, knowledge
from scripts import reembed_knowledge

VEC = [0.1] * 1024


class FakeDB:
    def __init__(self, vector_rows: list[dict] | None = None, keyword_rows: list[dict] | None = None) -> None:
        self.vector_rows = vector_rows or []
        self.keyword_rows = keyword_rows or []
        self.queries: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict]:
        self.queries.append((sql, args))
        return list(self.vector_rows if "<=>" in sql else self.keyword_rows)


def _row(i: int) -> dict:
    return {"id": i, "market_code": None, "topic": "t", "source_url": "u", "source_date": None, "language": "pt",
            "content": f"trecho {i}"}


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    monkeypatch.setenv("EMBED_PROVIDER", "local")
    monkeypatch.setenv("EMBED_URL", "http://embeddings:80")
    seen: list[httpx.Request] = []

    def tei(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        n = len(json.loads(request.content)["inputs"])
        return httpx.Response(200, json=[VEC] * n)

    monkeypatch.setattr(knowledge, "_transport", httpx.MockTransport(tei))
    return seen


def _out(res: dict) -> Any:
    return json.loads(res["content"][0]["text"])


async def test_local_monta_corpo_e_le_resposta(requests: list[httpx.Request]) -> None:
    vec = await knowledge.embed("Is the desert safari safe?")
    assert vec == VEC
    req = requests[0]
    assert (req.method, req.url.host, req.url.port or 80, req.url.path) == ("POST", "embeddings", 80, "/embed")
    assert json.loads(req.content) == {"inputs": ["Is the desert safari safe?"], "normalize": True, "truncate": True}
    assert knowledge.embed_model() == "BAAI/bge-m3"


async def test_embed_many_em_lote(requests: list[httpx.Request]) -> None:
    vecs = await knowledge.embed_many(["a", "b", "c"])
    assert len(vecs) == 3 and len(requests) == 1
    assert json.loads(requests[0].content)["inputs"] == ["a", "b", "c"]


def test_modelo_segue_o_provedor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBED_PROVIDER", raising=False)
    assert knowledge.embed_model() == "BAAI/bge-m3"
    monkeypatch.setenv("EMBED_PROVIDER", "voyage")
    assert knowledge.embed_model() == "voyage-3"


async def test_search_filtra_pelo_modelo_atual(requests: list[httpx.Request], monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDB(vector_rows=[_row(i) for i in range(1, 4)])
    monkeypatch.setattr(knowledge.db, "fetch", fake.fetch)
    out = _out(await call_tool(knowledge.search_knowledge, {"query": "чем заняться в Дубае", "market_code": "RU", "limit": 3}))
    assert [r["id"] for r in out] == [1, 2, 3]
    assert len(fake.queries) == 1   # vetorial bastou: sem busca por palavras
    sql, args = fake.queries[0]
    assert "embedding IS NOT NULL" in sql and "embedding_model = $" in sql
    assert "BAAI/bge-m3" in args and "RU" in args
    assert "valid_until" in sql


async def test_hibrida_completa_com_palavras_sem_repetir(requests: list[httpx.Request],
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeDB(vector_rows=[_row(1), _row(2)], keyword_rows=[_row(7)])
    monkeypatch.setattr(knowledge.db, "fetch", fake.fetch)
    out = _out(await call_tool(knowledge.search_knowledge, {"query": "safari no deserto", "topic": "t", "limit": 5}))
    assert [r["id"] for r in out] == [1, 2, 7]
    sql, args = fake.queries[1]
    assert "ILIKE" in sql and "id <> ALL(" in sql
    assert [1, 2] in args and args[-1] == 3   # completa só o que faltou
    assert "t" in args   # mesmo filtro de topic


async def test_servico_fora_cai_em_palavras(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_PROVIDER", "local")

    def fora(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("embeddings baixando o modelo")

    monkeypatch.setattr(knowledge, "_transport", httpx.MockTransport(fora))
    fake = FakeDB(keyword_rows=[_row(9)])
    monkeypatch.setattr(knowledge.db, "fetch", fake.fetch)
    out = _out(await call_tool(knowledge.search_knowledge, {"query": "hotéis em Dubai Marina"}))
    assert [r["id"] for r in out] == [9]
    assert len(fake.queries) == 1
    sql, args = fake.queries[0]
    assert "<=>" not in sql and "ILIKE" in sql and "id <> ALL(" not in sql and args[-1] == 6


async def test_upsert_grava_modelo(requests: list[httpx.Request], monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[tuple[str, tuple]] = []

    async def execute(sql: str, *args: Any) -> None:
        executed.append((sql, args))

    monkeypatch.setattr(knowledge.db, "execute", execute)
    await call_tool(knowledge.upsert_knowledge, {"topic": "safety_2026", "content": "x" * 50, "source_url": "https://wam.ae"})
    sql, args = executed[-1]
    assert "embedding_model" in sql and "BAAI/bge-m3" in args


async def test_reembed_em_lotes_de_16(requests: list[httpx.Request], monkeypatch: pytest.MonkeyPatch) -> None:
    pendentes = [{"id": i, "content": f"c{i}"} for i in range(1, 21)]
    updates: list[tuple] = []

    async def fetch(sql: str, model: str, last_id: int, batch: int) -> list[dict]:
        assert "embedding_model IS DISTINCT FROM" in sql and model == "BAAI/bge-m3"
        return [r for r in pendentes if r["id"] > last_id][:batch]

    async def execute(sql: str, *args: Any) -> None:
        updates.append(args)

    monkeypatch.setattr(reembed_knowledge.db, "fetch", fetch)
    monkeypatch.setattr(reembed_knowledge.db, "execute", execute)
    assert await reembed_knowledge.main(close_pool=False) == 0
    assert [len(json.loads(r.content)["inputs"]) for r in requests] == [16, 4]
    assert len(updates) == 20 and all(a[1] == "BAAI/bge-m3" for a in updates)


def test_keyword_search_sql_parenteses_balanceados(monkeypatch):
    """Regressão: o filtro de palavras cortava o ')' de cada termo (t[:-6]) e o Postgres recusava o SQL."""
    import asyncio
    from brain.tools import knowledge as k
    captured = {}

    async def fake_fetch(sql, *params):
        captured["sql"] = sql
        return []

    monkeypatch.setattr(k.db, "fetch", fake_fetch)
    asyncio.run(k._keyword_search({"query": "pagamento cartao deposito"}, 3, []))
    sql = captured["sql"]
    assert sql.count("(") == sql.count(")")
    assert "(content ILIKE $2) OR (content ILIKE $3)" in sql or "(content ILIKE $1) OR (content ILIKE $2)" in sql
