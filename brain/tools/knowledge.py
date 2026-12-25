"""Base de conhecimento (RAG em pgvector) + leitura da web para o Market Intel."""
from __future__ import annotations

import os
from typing import Any

import httpx

from brain.core import db
from brain.settings import get_settings
from brain.tools import create_sdk_mcp_server, err, ok, tool

SERVER = "knowledge"
# Os dois têm 1024 dimensões (coluna vector(1024)). Vetores de modelos diferentes nunca são comparados: cada trecho guarda
# embedding_model (migração 018) e a busca só olha os do modelo atual; `make reembed-knowledge` recalcula o resto.
EMBED_MODELS = {"local": "BAAI/bge-m3", "voyage": "voyage-3"}
LOCAL_TIMEOUT_S = 15        # uma consulta; serviço fora ou baixando o modelo → cai na busca por palavras sem segurar o cliente
BATCH_TIMEOUT_S = 120       # lote do reindex (16 trechos na CPU)
_transport: httpx.AsyncBaseTransport | None = None   # testes trocam por httpx.MockTransport (sem rede)


def embed_provider() -> str:
    """EMBED_PROVIDER: "voyage" usa a Voyage AI (VOYAGE_API_KEY); qualquer outro valor (padrão) usa o BGE-M3 local (TEI)."""
    return "voyage" if os.getenv("EMBED_PROVIDER", "local").strip().lower() == "voyage" else "local"


def embed_model() -> str:
    """Nome do modelo do provedor atual — gravado em knowledge_chunks.embedding_model e usado no filtro da busca."""
    return EMBED_MODELS[embed_provider()]


async def embed_many(texts: list[str], timeout: float = BATCH_TIMEOUT_S) -> list[list[float]]:
    """Embeddings em lote pelo provedor atual, na ordem de `texts`. Levanta exceção se o serviço falhar."""
    if not texts:
        return []
    if embed_provider() == "voyage":
        key = os.getenv("VOYAGE_API_KEY")
        if not key:
            raise RuntimeError("VOYAGE_API_KEY ausente")
        async with httpx.AsyncClient(timeout=timeout, transport=_transport) as c:
            r = await c.post("https://api.voyageai.com/v1/embeddings", headers={"Authorization": f"Bearer {key}"},
                             json={"input": [t[:8000] for t in texts], "model": EMBED_MODELS["voyage"]})
            r.raise_for_status()
            vecs = [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d.get("index", 0))]
    else:
        url = os.getenv("EMBED_URL", "http://embeddings:80").rstrip("/")
        async with httpx.AsyncClient(timeout=timeout, transport=_transport) as c:
            r = await c.post(f"{url}/embed", json={"inputs": list(texts), "normalize": True, "truncate": True})
            r.raise_for_status()
            vecs = r.json()
    if not isinstance(vecs, list) or len(vecs) != len(texts):
        raise RuntimeError(f"resposta de embedding inesperada ({embed_provider()})")
    return vecs


async def embed(text: str) -> list[float]:
    """Embedding de um texto pelo provedor atual (timeout curto). Sem serviço/chave levanta exceção → busca textual."""
    return (await embed_many([text], timeout=LOCAL_TIMEOUT_S))[0]


_STOP = {"para", "com", "que", "uma", "das", "dos", "the", "and", "for", "what", "quais", "qual", "como", "onde", "fazer", "podemos", "tem", "sobre", "there", "about"}
_COLS = "id, market_code, topic, source_url, source_date, language, content"


def _filters(args: dict[str, Any]) -> tuple[list[str], list[Any]]:
    params: list[Any] = []
    conds = ["(valid_until IS NULL OR valid_until >= current_date)"]
    if args.get("market_code"):
        params.append(args["market_code"]); conds.append(f"(market_code IS NULL OR market_code = ${len(params)})")
    if args.get("topic"):
        params.append(args["topic"]); conds.append(f"topic = ${len(params)}")
    return conds, params


async def _vector_search(args: dict[str, Any], limit: int) -> list[dict]:
    """Só trechos com embedding do modelo atual. Levanta exceção se o embed (ou o banco sem a migração 018) falhar."""
    vec = await embed(args["query"])
    conds, params = _filters(args)
    params.append(embed_model()); conds += ["embedding IS NOT NULL", f"embedding_model = ${len(params)}"]
    params.append(str(vec)); order = f"embedding <=> ${len(params)}::vector"
    params.append(limit)
    return await db.fetch(
        f"SELECT {_COLS} FROM knowledge_chunks WHERE {' AND '.join(conds)} ORDER BY {order} LIMIT ${len(params)}", *params)


async def _keyword_search(args: dict[str, Any], limit: int, exclude_ids: list[int]) -> list[dict]:
    """Busca textual por palavras-chave (qualquer uma; ordena por quantas batem)."""
    import re as _re
    conds, params = _filters(args)
    words = [w for w in _re.findall(r"[\wÀ-ÿ]{4,}", args["query"].lower()) if w not in _STOP][:8] or [args["query"][:40]]
    score_terms = []
    for w in words:
        params.append(f"%{w}%"); score_terms.append(f"(content ILIKE ${len(params)})::int")
    conds.append("(" + " OR ".join(t.removesuffix("::int") for t in score_terms) + ")")  # cada termo é "(content ILIKE $n)::int"; tira só o ::int
    if exclude_ids:
        params.append(exclude_ids); conds.append(f"id <> ALL(${len(params)}::bigint[])")
    order = "(" + " + ".join(score_terms) + ") DESC, source_date DESC NULLS LAST"
    params.append(limit)
    return await db.fetch(
        f"SELECT {_COLS} FROM knowledge_chunks WHERE {' AND '.join(conds)} ORDER BY {order} LIMIT ${len(params)}", *params)


@tool("search_knowledge", "Busca na base de conhecimento (segurança 2026, vistos, regras para visitantes, hotéis, respostas a objeções). Filtre por market_code e/ou topic. Sempre cite source_url ao responder ao cliente.", {"query": str, "market_code": str, "topic": str, "limit": int})
async def search_knowledge(args: dict[str, Any]) -> dict[str, Any]:
    limit = int(args.get("limit") or 6)
    try:
        rows = list(await _vector_search(args, limit))
    except Exception:  # noqa: BLE001 — serviço de embeddings fora (ou sem migração 018): só a busca por palavras
        rows = []
    if len(rows) < limit:   # híbrida: completa com palavras-chave sem repetir trecho
        rows += await _keyword_search(args, limit - len(rows), [r["id"] for r in rows])
    return ok(rows)


def _as_date(v: Any):
    """asyncpg exige datetime.date em $n::date; o modelo manda texto ("2026-12-20", "2026-12", "2026-12-20T10:00Z").
    Data ilegível vira None em vez de derrubar a gravação inteira."""
    import datetime as _dt
    if v is None or isinstance(v, _dt.date):
        return v
    t = str(v).strip()
    if not t:
        return None
    for fmt, n in (("%Y-%m-%d", 10), ("%Y-%m", 7), ("%Y", 4), ("%d/%m/%Y", 10)):
        try:
            return _dt.datetime.strptime(t[:n], fmt).date()
        except ValueError:
            continue
    return None


@tool("upsert_knowledge", "Grava ou atualiza um trecho de conhecimento (usado pelo Market Intel). topic estável (ex.: safety_2026), market_code opcional, source_url obrigatório para fatos externos.", {"topic": str, "content": str, "market_code": str, "source_url": str, "source_date": str, "language": str, "valid_days": int})
async def upsert_knowledge(args: dict[str, Any]) -> dict[str, Any]:
    if len(args.get("content", "")) < 40:
        return err("conteúdo curto demais")
    vec = model = None
    try:
        vec, model = str(await embed(args["content"])), embed_model()
    except Exception:  # noqa: BLE001
        pass
    await db.execute("DELETE FROM knowledge_chunks WHERE topic = $1 AND coalesce(market_code,'') = coalesce($2,'') AND coalesce(source_url,'') = coalesce($3,'')",
                     args["topic"], args.get("market_code"), args.get("source_url"))
    await db.execute(
        """INSERT INTO knowledge_chunks (market_code, topic, source_url, source_date, language, content, embedding, embedding_model, valid_until)
           VALUES ($1,$2,$3,$4::date,$5,$6,$7::vector,$8, CASE WHEN $9::int IS NULL THEN NULL ELSE current_date + $9::int END)""",
        args.get("market_code"), args["topic"], args.get("source_url"), _as_date(args.get("source_date")), args.get("language"),
        args["content"], vec, model, args.get("valid_days"),
    )
    return ok({"stored": True})


def _public_url(url: str) -> str | None:
    """Motivo da recusa, ou None se a URL é http(s) e o host resolve só para endereço público. A URL vem do modelo (que lê
    texto de cliente): sem isto, a ferramenta alcançava o metadata da AWS (169.254.169.254), o Redis e o painel interno."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url)
    except ValueError:
        return "URL inválida"
    if u.scheme not in ("http", "https") or not u.hostname:
        return "só http(s) com host"
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError:
        return "host não resolve"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global:
            return "host fora da internet pública"
    return None


@tool("fetch_url", "Baixa o texto de uma página pública (DET, WAM, advisories, companhias aéreas). Máx. 20k caracteres.", {"url": str})
async def fetch_url(args: dict[str, Any]) -> dict[str, Any]:
    try:
        url = str(args["url"])
        async with httpx.AsyncClient(timeout=25, follow_redirects=False, headers={"User-Agent": "brain/0.1 (+agency)"}) as c:
            for _ in range(6):   # redirecionamentos seguidos à mão: cada destino passa pela mesma checagem
                motivo = _public_url(url)
                if motivo:
                    return err(f"URL recusada: {motivo}")
                r = await c.get(url)
                if r.is_redirect and r.headers.get("location"):
                    url = str(r.url.join(r.headers["location"]))
                    continue
                break
            else:
                return err("redirecionamentos demais")
            r.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        return err(f"falha ao buscar: {exc}")
    import re
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", r.text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return ok({"url": str(r.url), "status": r.status_code, "text": text[:20000]})


def server():
    return create_sdk_mcp_server(SERVER, "1.0.0", [search_knowledge, upsert_knowledge, fetch_url])
