"""Ponto de entrada: FastAPI com webhooks dos canais, API do dashboard, workers e scheduler no mesmo processo."""
from __future__ import annotations

import asyncio
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from brain.core import logsafe

logsafe.configure()  # redação de segredos em todo log, antes de qualquer módulo logar

from brain.channels import huda, meta_dm, telegram, webchat, whatsapp, whatsapp_phone  # noqa: E402
from brain.core import db, orchestrator, panel_auth, payment_webhook, scheduler  # noqa: E402
from brain.dashboard.api import maquina_router as whatsapp_telefone_router  # noqa: E402
from brain.dashboard.api import router as dashboard_router  # noqa: E402
from brain.integrations import htc_os  # noqa: E402
from brain.integrations.embed_api import router as embed_router  # noqa: E402
from brain.integrations.roteiro_api import router as roteiro_router  # noqa: E402
from brain.settings import arquivos, get_settings  # noqa: E402

log = structlog.get_logger(__name__)
STATIC = Path(__file__).parent / "dashboard" / "static"
security = HTTPBasic()
_cf_verifier: panel_auth.CloudflareVerifier | None = None


def access_config() -> panel_auth.AccessConfig:
    s = get_settings()
    return panel_auth.AccessConfig(
        mode=s.panel_auth_mode.strip().lower(), require_strong=s.panel_require_strong_auth,
        cf_team_domain=s.cf_access_team_domain, cf_aud=s.cf_access_aud, cf_jwks_url=s.cf_access_jwks_url,
        tailscale_allowed=tuple(a for a in s.tailscale_allowed_logins.split(",") if a.strip()))


def enforce_panel_config() -> None:
    """Partida fail-closed: senha ausente/vazia/fraca ou autenticação forte incompleta → PanelConfigError."""
    panel_auth.check_admin_password(get_settings().dashboard_password)
    panel_auth.check_access_config(access_config())


async def require_strong_identity(request: Request) -> str | None:
    """Camada na frente do Basic: JWT do Cloudflare Access ou identidade do Tailscale, conforme PANEL_AUTH_MODE."""
    global _cf_verifier
    cfg = access_config()
    try:
        if cfg.mode == "cloudflare":
            if _cf_verifier is None or _cf_verifier.cfg != cfg:
                _cf_verifier = panel_auth.CloudflareVerifier(cfg)
            claims = await _cf_verifier.verify(request.headers.get("Cf-Access-Jwt-Assertion"))
            return str(claims.get("email") or claims.get("sub") or "")
        if cfg.mode == "tailscale":
            return panel_auth.verify_tailscale(request.client.host if request.client else None,
                                               request.headers.get("Tailscale-User-Login"), cfg)
        if cfg.mode != "basic" or cfg.require_strong:
            raise panel_auth.PanelAuthError(403, "panel_auth_misconfigured")
        return None
    except panel_auth.PanelAuthError as exc:
        log.warning("panel_access_denied", reason=exc.reason, path=request.url.path)
        raise HTTPException(status_code=exc.status) from None


def require_ceo(credentials: HTTPBasicCredentials = Depends(security),
                identity: str | None = Depends(require_strong_identity)) -> str:
    pw = get_settings().dashboard_password
    if not pw or not pw.strip():  # nunca libera sem senha (a partida já recusa; isto cobre troca de config em execução)
        raise HTTPException(status_code=503)
    if not (secrets.compare_digest(credentials.username.encode(), b"ceo")
            and secrets.compare_digest(credentials.password.encode(), pw.encode())):
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": "Basic"})
    return identity or credentials.username


async def require_ceo_or_htc_os(request: Request) -> str:
    """Só as rotas de máquina do WhatsApp no telefone (dashboard.api.maquina_router): Authorization: Bearer
    HTC_OS_HUB_TOKEN (htc_os.verificar_token, tempo constante; sem token configurado não vale) OU o login do dashboard."""
    if htc_os.verificar_token(request.headers.get("Authorization")):
        return "htc_os"
    credentials = await security(request)
    identity = await require_strong_identity(request)
    return require_ceo(credentials, identity)


async def _knowledge_autoingest() -> None:
    """Na partida: se knowledge/**/*.md mudou desde a última ingestão (hash em Redis), reindexa em segundo plano."""
    import hashlib
    try:
        from brain.core import bus
        from scripts.ingest_knowledge import main as ingest
        files = arquivos(Path("knowledge"), "*.md", recursivo=True)   # sem '._x.md' do macOS
        h = hashlib.sha256()
        for f in files:
            h.update(f.read_bytes())
        digest = h.hexdigest()
        if await bus.client().get("knowledge_hash") == digest:
            return
        log.info("knowledge_ingest_start", files=len(files))
        await ingest("knowledge", close_pool=False)
        await bus.client().set("knowledge_hash", digest)
        log.info("knowledge_ingest_done")
    except Exception as exc:  # noqa: BLE001
        log.error("knowledge_ingest_failed", error=str(exc)[:300])


@asynccontextmanager
async def lifespan(app: FastAPI):
    import os
    try:
        enforce_panel_config()  # antes de tudo: sem senha válida a máquina não sobe (uvicorn sai com código ≠ 0)
    except panel_auth.PanelConfigError as exc:
        log.critical("panel_config_refused", reason=str(exc))
        raise
    os.makedirs(os.environ.get("CLAUDE_CONFIG_DIR", "/app/state/claude"), exist_ok=True)  # sessões do SDK persistem no volume
    await db.pool()
    asyncio.create_task(_knowledge_autoingest(), name="knowledge_autoingest")
    # WhatsApp da Huda no telefone: instância + webhook na Evolution se o transporte efetivo (painel ou WA_TRANSPORT)
    # for "phone"; senão retorna na hora (falha só loga)
    asyncio.create_task(whatsapp_phone.ensure_instance(), name="evolution_setup")
    app.state.workers = await orchestrator.run_workers()
    app.state.scheduler = scheduler.build()
    app.state.scheduler.start()
    log.info("brain_up")
    try:
        yield
    finally:
        app.state.scheduler.shutdown(wait=False)
        for t in app.state.workers:
            t.cancel()
        await asyncio.gather(*app.state.workers, return_exceptions=True)
        await db.close()


app = FastAPI(title="brain — agência 100% IA", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None)
app.include_router(dashboard_router, prefix="/api", dependencies=[Depends(require_ceo)])
app.include_router(whatsapp_telefone_router, prefix="/api", dependencies=[Depends(require_ceo_or_htc_os)])
app.include_router(embed_router)   # /internal/embed*: só Bearer HTC_OS_HUB_TOKEN (sem login do dashboard, fora de /api)
app.include_router(roteiro_router)   # /internal/webchat ("Crie seu roteiro" do HTC OS): só Bearer HTC_OS_HUB_TOKEN


@app.get("/docs/{key:path}")
async def serve_doc(key: str) -> FileResponse:
    """PDFs de cotação/voucher gravados em disco local (quando não há object store) — links enviados ao cliente."""
    from pathlib import Path
    base = Path("/app/state/docs").resolve()
    path = (base / key).resolve()
    if base not in path.parents or not path.is_file():
        raise HTTPException(404)
    return FileResponse(str(path), media_type="application/pdf")


@app.get("/api/debug/tasks", response_class=PlainTextResponse, dependencies=[Depends(require_ceo)])
async def debug_tasks() -> str:
    """Diagnóstico: onde cada tarefa assíncrona está parada (stack das corrotinas). Só CEO."""
    import traceback
    out: list[str] = []
    for t in asyncio.all_tasks():
        name = t.get_name()
        coro = getattr(t.get_coro(), "__qualname__", str(t.get_coro()))
        frames = t.get_stack(limit=12)
        out.append(f"=== {name} · {coro} · done={t.done()}")
        for f in frames:
            out.append("".join(traceback.format_stack(f, limit=1)).rstrip())
    return "\n".join(out)


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> str:
    await db.fetchrow("SELECT 1")
    return "ok"


# ───────────────────────── dashboard ─────────────────────────
@app.get("/", dependencies=[Depends(require_ceo)])
async def dashboard() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/dashboard/whatsapp-telefone", dependencies=[Depends(require_ceo)])
async def dashboard_whatsapp_telefone() -> FileResponse:
    """Conexão do WhatsApp da Huda no telefone: estado, número, QR Code e código de pareamento (API em /api/whatsapp-telefone)."""
    return FileResponse(STATIC / "whatsapp_telefone.html")


# ───────────────────────── WhatsApp Cloud API ─────────────────────────
@app.get("/webhooks/whatsapp")
async def wa_verify(request: Request) -> Response:
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == get_settings().wa_verify_token:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403)


@app.post("/webhooks/whatsapp")
async def wa_webhook(request: Request) -> dict:
    body = await request.body()
    if not whatsapp.verify_signature(body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(401)
    n = await whatsapp.handle_webhook(await request.json())
    return {"queued": n}


# ───────────────────────── WhatsApp no telefone (Evolution API) ─────────────────────────
async def _evolution_process(payload: dict) -> None:
    try:
        await whatsapp_phone.handle_webhook(payload)
    except Exception as exc:  # noqa: BLE001 — já respondemos 200 e a Evolution não reentrega: o log é o único rastro
        data = payload.get("data")
        itens = data if isinstance(data, list) else (data.get("messages") if isinstance(data, dict) and isinstance(data.get("messages"), list) else [data])
        ids = [str((i.get("key") or {}).get("id")) for i in itens if isinstance(i, dict) and isinstance(i.get("key"), dict)][:20]
        log.error("evolution_webhook_failed", evolution_event=str(payload.get("event"))[:60], message_ids=ids, lost=len(ids),
                  error=f"{type(exc).__name__}: {exc}"[:300])


@app.post("/webhooks/evolution")
async def evolution_webhook(request: Request, background: BackgroundTasks) -> dict:
    """Token EVOLUTION_WEBHOOK_TOKEN no header X-Evolution-Token ou em ?token= (tempo constante; sem token configurado = 401).
    Responde 200 na hora e processa depois da resposta."""
    if not whatsapp_phone.verify_token(request.headers.get("X-Evolution-Token"), request.query_params.get("token")):
        raise HTTPException(401)
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400) from None
    if not isinstance(payload, dict):
        raise HTTPException(400)
    background.add_task(_evolution_process, payload)
    return {"ok": True}


# ───────────────────────── Messenger + Instagram ─────────────────────────
@app.get("/webhooks/meta")
async def meta_verify(request: Request) -> Response:
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == get_settings().meta_verify_token:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403)


@app.post("/webhooks/meta")
async def meta_webhook(request: Request) -> dict:
    body = await request.body()
    if not meta_dm.verify_signature(body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(401)
    n = await meta_dm.handle_webhook(await request.json())
    return {"queued": n}


# ───────────────────────── Telegram ─────────────────────────
@app.post("/webhooks/telegram")
async def tg_webhook(request: Request) -> dict:
    secret = get_settings().telegram_webhook_secret
    if secret and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
        raise HTTPException(401)
    n = await telegram.handle_webhook(await request.json())
    return {"queued": n}


# ───────────────────────── Huda (WhatsApp já em operação — Manus WebDev + Evolution) ─────────────────────────
@app.post("/webhooks/huda")
async def huda_webhook(request: Request) -> dict:
    if not huda.verify(request.headers.get("X-Huda-Token")):
        raise HTTPException(401)
    return await huda.handle(await request.json())


# ───────────────────────── HTC OS (painel da High Class): resposta da equipe ─────────────────────────
@app.post("/webhooks/htc-os/reply")
async def htc_os_reply(request: Request) -> Response:
    """Authorization: Bearer HTC_OS_HUB_TOKEN (tempo constante). Idempotente por request_id; 409 fora da janela de 24 h ou descadastrado."""
    import json as _json
    if not htc_os.verificar_token(request.headers.get("Authorization")):
        raise HTTPException(401)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400)
    status, out = await htc_os.responder(body)
    return Response(content=_json.dumps(out, ensure_ascii=False), status_code=status, media_type="application/json")


# ───────────────────────── Webchat ─────────────────────────
@app.post("/webhooks/webchat")
async def webchat_webhook(request: Request) -> dict:
    """Só processa depois de verificar a assinatura (HMAC sobre o corpo bruto, tempo constante, janela anti-replay)
    e os limites por IP e por sessão; recusa sem detalhe ao cliente (o motivo vai só para o log)."""
    cl = request.headers.get("content-length", "")
    if cl.isdigit() and int(cl) > get_settings().webchat_max_body_bytes:   # antes de ler o corpo
        raise HTTPException(413)
    raw = await request.body()
    try:
        payload = webchat.verify(raw, request.headers.get("X-Webchat-Signature"))
    except payment_webhook.SignatureError as exc:
        log.warning("webchat_rejected", reason=exc.reason)
        raise HTTPException(exc.status) from None
    wait = await webchat.retry_after(request.client.host if request.client else None, payload["session_id"])
    if wait:
        log.warning("webchat_rate_limited", retry_after=wait)
        raise HTTPException(429, headers={"Retry-After": str(wait)})
    n = await webchat.handle_post(payload)
    return {"queued": n}


@app.get("/webchat/stream/{session_id}")
async def webchat_stream(session_id: str) -> StreamingResponse:
    return StreamingResponse(webchat.stream(session_id), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ───────────────────────── Público: dados para o site (bloco "Dubai em 2026") ─────────────────────────
@app.get("/public/dubai-now.json")
async def dubai_now() -> Response:
    """Números da semana que o site lê sem autenticação. O Market Intel grava o topic 'dubai_now' (JSON) todo dia às 05:00."""
    import json as _json
    row = await db.fetchrow(
        "SELECT content, source_url, source_date FROM knowledge_chunks WHERE topic = 'dubai_now' AND market_code IS NULL ORDER BY created_at DESC LIMIT 1")
    payload: dict = {"updated": None, "items": [], "source": None}
    if row:
        try:
            payload = _json.loads(row["content"])
        except Exception:  # noqa: BLE001 — conteúdo em texto
            payload = {"updated": str(row["source_date"]), "items": [{"label": "Resumo", "value": row["content"][:400]}], "source": row["source_url"]}
    return Response(content=_json.dumps(payload, ensure_ascii=False), media_type="application/json",
                    headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600"})


# ───────────────────────── Pagamentos (webhooks dos gateways) ─────────────────────────
PAID_EVENTS = payment_webhook.STRIPE_PAID_EVENTS


async def apply_stripe_event(payload: dict) -> tuple[bool, str | None, float]:
    """Registra o evento e aplica o efeito na MESMA transação: (novo?, booking_id, valor). Reentrega → (False, …).
    O que credita e por quê está em payment_webhook.stripe_credit (só pagamento liquidado, em USD, uma vez por pagamento)."""
    ref, amount, pay_key, skip = payment_webhook.stripe_credit(payload)
    if skip:
        log.warning("payment_webhook_not_credited", provider="stripe", event_id=payload.get("id"), reason=skip, amount=amount)
    p = await db.pool()
    async with p.acquire() as con, con.transaction():
        fresh = await con.fetchval(
            """INSERT INTO payment_webhook_events (provider, event_id, event_type) VALUES ('stripe', $1, $2)
               ON CONFLICT DO NOTHING RETURNING event_id""", payload["id"], payload.get("type"))
        if not fresh:
            return False, None, amount
        if not ref:
            return True, None, amount
        # o mesmo pagamento chega como sessão de checkout e como cobrança (eventos diferentes): credita uma vez só
        if pay_key and not await con.fetchval(
                """INSERT INTO payment_webhook_events (provider, event_id, event_type) VALUES ('stripe', $1, 'payment')
                   ON CONFLICT DO NOTHING RETURNING event_id""", pay_key):
            log.info("payment_webhook_same_payment", provider="stripe", event_id=payload["id"], payment=pay_key)
            return True, None, amount
        b = await con.fetchrow(
            """UPDATE bookings SET paid_usd = paid_usd + $2,
                 payment_status = CASE WHEN paid_usd + $2 >= total_usd THEN 'paid' ELSE 'deposit' END
               WHERE ref = $1 RETURNING id""", ref, amount)
        return True, (str(b["id"]) if b else None), amount


def _stripe_reference(payload: dict) -> str:
    """Referência da baixa na fatura: a chave do pagamento (a mesma na sessão de checkout e na cobrança) ou o id do evento."""
    return payment_webhook.stripe_credit(payload)[2] or f"evt:{payload['id']}"


async def _stripe_redo_effects(payload: dict) -> None:
    """Reentrega de um evento já registrado: a reserva foi creditada na transação do evento, mas a baixa da fatura roda
    depois e pode ter falhado (a rota devolveu 500 e a Stripe reenviou). Refaz só o que falta: a baixa é idempotente pela
    referência do pagamento e só é tentada se as faturas da reserva somam menos do que a reserva já recebeu."""
    ref, amount, _pay_key, _skip = payment_webhook.stripe_credit(payload)
    if not ref or amount <= 0:
        return
    b = await db.fetchrow(
        """SELECT b.id, b.paid_usd, (SELECT coalesce(sum(r.paid_usd), 0) FROM receivables r WHERE r.booking_id = b.id) AS baixado
           FROM bookings b WHERE b.ref = $1""", ref)
    if not b or float(b["baixado"] or 0) >= float(b["paid_usd"] or 0) - 0.01:
        return
    from brain.core import bus, registry
    # no máximo o que falta baixar: numa entrega simultânea do mesmo evento a primeira pode ter baixado parte entre as leituras
    amount = min(amount, round(float(b["paid_usd"] or 0) - float(b["baixado"] or 0), 2))
    done = await registry.get("finance").on_payment_event(str(b["id"]), amount, "charge", _stripe_reference(payload))  # type: ignore[attr-defined]
    if done:
        log.warning("payment_webhook_effects_redone", provider="stripe", event_id=payload["id"], amount=done)
        await bus.publish(bus.TASKS, {"agent": "booking_payments", "task": "confirm_pending"})


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request) -> dict:
    """Confirma pagamento → atualiza reserva e avisa o consultor. Só processa depois de verificar a assinatura
    (HMAC sobre o corpo bruto, tempo constante, janela de 300 s); cada evento é aplicado uma única vez."""
    s = get_settings()
    raw = await request.body()
    try:
        payload = payment_webhook.verify(raw, request.headers.get("Stripe-Signature"), s.stripe_webhook_secret,
                                         s.payment_webhook_tolerance_s)
    except payment_webhook.SignatureError as exc:
        log.warning("payment_webhook_rejected", provider="stripe", reason=exc.reason)
        raise HTTPException(exc.status) from None
    fresh, booking_id, amount = await apply_stripe_event(payload)
    if not fresh:
        log.info("payment_webhook_duplicate", provider="stripe", event_id=payload["id"])
        await _stripe_redo_effects(payload)
        return {"ok": True, "duplicate": True}
    if booking_id:
        from brain.core import bus, registry
        await registry.get("finance").on_payment_event(booking_id, amount, "charge", _stripe_reference(payload))  # type: ignore[attr-defined]  # baixa a fatura (A/R)
        await bus.publish(bus.TASKS, {"agent": "booking_payments", "task": "confirm_pending"})
    return {"ok": True}
