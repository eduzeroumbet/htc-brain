"""Rota de máquina do HTC OS: embeddings pelo provedor atual (BGE-M3 local via TEI, serviço "embeddings") para a busca por
significado do catálogo do painel.

POST /internal/embed · Authorization: Bearer {HTC_OS_HUB_TOKEN} · {"inputs": [str, ...]} (1 a 16 textos, cada um cortado
em 4000 caracteres) → {"model", "dim", "vectors": [[float arredondado a 6 casas, ...], ...]}.
GET /internal/embed/health · mesmo Bearer → {"ok": true, "model"} se o serviço responde; senão 503.
Só o token (htc_os.verificar_token, tempo constante; sem token configurado recusa tudo) — sem login do dashboard e fora de /api.
"""
from __future__ import annotations

import asyncio
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from brain.integrations import htc_os
from brain.tools import knowledge

log = structlog.get_logger()
router = APIRouter()

MAX_INPUTS = 16
MAX_CHARS = 4000
TIMEOUT_S = 60
_sem = asyncio.Semaphore(2)   # no máximo 2 chamadas simultâneas ao TEI


def _autorizar(request: Request) -> None:
    if not htc_os.verificar_token(request.headers.get("Authorization")):
        raise HTTPException(401)


def _indisponivel() -> JSONResponse:
    return JSONResponse({"error": "embeddings indisponivel"}, status_code=503)


def _textos(body: Any) -> list[str] | None:
    inputs = body.get("inputs") if isinstance(body, dict) else None
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUTS:
        return None
    if not all(isinstance(t, str) and t.strip() for t in inputs):
        return None
    return [t[:MAX_CHARS] for t in inputs]


@router.post("/internal/embed")
async def embed(request: Request) -> JSONResponse:
    _autorizar(request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    texts = _textos(body)
    if texts is None:
        return JSONResponse({"error": f"inputs: lista de 1 a {MAX_INPUTS} textos não vazios"}, status_code=422)
    try:
        async with _sem:
            vecs = await knowledge.embed_many(texts, timeout=TIMEOUT_S)
        vectors = [[round(float(x), 6) for x in v] for v in vecs]
    except Exception as exc:  # noqa: BLE001
        log.warning("internal_embed_failed", error=str(exc)[:300], n=len(texts))
        return _indisponivel()
    return JSONResponse({"model": knowledge.embed_model(), "dim": len(vectors[0]), "vectors": vectors})


@router.get("/internal/embed/health")
async def embed_health(request: Request) -> JSONResponse:
    _autorizar(request)
    try:
        async with _sem:
            await knowledge.embed_many(["ok"], timeout=knowledge.LOCAL_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        log.warning("internal_embed_health_failed", error=str(exc)[:300])
        return _indisponivel()
    return JSONResponse({"ok": True, "model": knowledge.embed_model()})
