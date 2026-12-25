"""Rota de máquina do HTC OS para a página "Crie seu roteiro" (https://highclass.llc/crie-seu-roteiro, en /build-your-trip,
es /arma-tu-viaje). Contrato do lado do painel: repos/htc-os/server/roteiro.js (chatSend / chatStream).

POST /internal/webchat · Authorization: Bearer {HTC_OS_HUB_TOKEN} (htc_os.verificar_token, tempo constante) ·
  {"session_id": "roteiro-<8 a 64 [A-Za-z0-9-]>", "text": str, "lang": "pt|en|es|ar", "mode": "builder",
   "builder": {estado da montagem, até 6 KB; maior é cortado}, "page": str}
  → 202 {"ok": true}. 401 sem Bearer ou errado; 503 sem token configurado; 400 corpo/sessão inválidos; 413 texto grande;
  429 (Retry-After) no limite por sessão do webchat (WEBCHAT_RATE_LIMIT_SESSION).
Publica em bus.INBOUND como o widget (channel "webchat", channel_user_id = session_id, market pelo idioma ou INTL) com
"mode" e "builder". A resposta da Huda sai pelo caminho do webchat: fila em memória por sessão + SSE
GET /webchat/stream/{session_id} (sem assinatura; quem conecta depois recebe o que ficou na fila).
O consultor injeta o bloco [modo crie seu roteiro] (prompts/consultant_builder.md) e filtra valores da resposta.
"""
from __future__ import annotations

import json
import re
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from brain.channels import webchat
from brain.integrations import htc_os
from brain.settings import get_settings

log = structlog.get_logger()
router = APIRouter()

SESSION_RX = re.compile(r"^roteiro-[A-Za-z0-9-]{8,64}$")   # o mesmo SESSION_RE do HTC OS
BUILDER_MAX_BYTES = 6144
MAX_BODY_BYTES = 16384
LANGS = ("pt", "en", "es", "ar")
LANG_MARKET = {"pt": "BR", "ar": "SA"}                      # en/es: INTL (escalation_router faz o resto)
INTL = "INTL"


def _autorizar(request: Request) -> None:
    if not get_settings().htc_os_hub_token.strip():
        raise HTTPException(503)
    if not htc_os.verificar_token(request.headers.get("Authorization")):
        raise HTTPException(401)


def cortar_builder(builder: Any) -> dict[str, Any] | None:
    """Estado da montagem em até BUILDER_MAX_BYTES (JSON compacto). Maior: dias só com os códigos (como compactBuilder do
    HTC OS) e, se ainda passar, só datas e pessoas com truncated=true. Não-objeto → None."""
    if not isinstance(builder, dict):
        return None

    def _tam(o: Any) -> int:
        return len(json.dumps(o, ensure_ascii=False, separators=(",", ":"), default=str).encode())

    if _tam(builder) <= BUILDER_MAX_BYTES:
        return builder
    dias = builder.get("days") if isinstance(builder.get("days"), list) else []
    lite = {**builder, "days": [{"day": d.get("day"), "items": [(x.get("code") or x.get("id")) if isinstance(x, dict) else x
                                                               for x in (d.get("items") or [])][:8]}
                                for d in dias if isinstance(d, dict)], "truncated": True}
    if _tam(lite) <= BUILDER_MAX_BYTES:
        return lite
    return {**{k: builder.get(k) for k in ("arrival", "departure", "adults", "children")}, "truncated": True}


def validar(body: Any) -> dict[str, Any]:
    """Corpo do HTC OS → payload para webchat.handle_builder_post; HTTPException 400/413 se inválido."""
    if not isinstance(body, dict):
        raise HTTPException(400)
    sid = body.get("session_id")
    if not isinstance(sid, str) or not SESSION_RX.fullmatch(sid):
        raise HTTPException(400, "session_id inválido")
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(400, "text vazio")
    if len(text) > get_settings().webchat_max_text_chars:
        raise HTTPException(413)
    lang = str(body.get("lang") or "").strip().lower()[:5].split("-")[0]
    lang = lang if lang in LANGS else "pt"
    mode = "builder" if body.get("mode") in (None, "builder") else str(body.get("mode"))[:20]
    page = body.get("page") if isinstance(body.get("page"), str) else None
    return {"session_id": sid, "text": text, "lang": lang, "mode": mode, "builder": cortar_builder(body.get("builder")),
            "page": (page or "crie-seu-roteiro")[:200], "market": LANG_MARKET.get(lang, INTL)}


@router.post("/internal/webchat")
async def internal_webchat(request: Request) -> JSONResponse:
    _autorizar(request)
    cl = request.headers.get("content-length", "")
    if cl.isdigit() and int(cl) > MAX_BODY_BYTES:
        raise HTTPException(413)
    try:
        body = await request.json()
    except ValueError:
        body = None
    payload = validar(body)
    wait = await webchat.session_retry_after(payload["session_id"])
    if wait:
        log.warning("internal_webchat_rate_limited", retry_after=wait)
        raise HTTPException(429, headers={"Retry-After": str(wait)})
    await webchat.handle_builder_post(payload)
    return JSONResponse({"ok": True}, status_code=202)
