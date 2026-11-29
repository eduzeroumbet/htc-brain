"""HTC OS — painel da High Class (https://higclass.llc). A Huda (consultor no WhatsApp) alimenta o painel e recebe as respostas da equipe.

Saída: POST {HTC_OS_URL}/api/hub/ingest · Authorization: Bearer {HTC_OS_HUB_TOKEN} · X-HTC: 1 · JSON:
{
  "source": "huda", "event": "lead" | "message" | "handoff" | "human_request",
  "external_id": "whatsapp:<wa_id>", "event_id": "<único; o painel deduplica por ele>",
  "channel": "whatsapp" | "instagram" | "messenger" | "webchat" | "email",
  "name", "phone" (E.164 com +), "email", "language", "country", "market",
  "message" (última do cliente, ≤ 4000), "reply" (última da Huda, ≤ 4000), "summary" (resumo interno, ≤ 1500), "stage",
  "travel": {"destination", "start", "end", "dates_text", "adults", "children", "party_description", "purpose", "preferences", "budget"},
  "handoff": {"trigger", "severity", "suggested_action", "question"},      # só em handoff e human_request
  "referral": {"source_id", "ad_id", "headline", "ctwa_clid"} | null, "utm": {...}, "at": "<ISO UTC>"
}
- lead: lead novo ou perfil mudou (nome, e-mail, datas, pessoas, estágio…) — comparado com a impressão do último evento "lead".
- message: uma por troca (mensagem do cliente + resposta da Huda), também quando a equipe responde pelo painel.
- handoff: transbordo aberto (core/handoff.registrar, tools/handoff.escalate_to_human).
- human_request: a Huda precisa da equipe para continuar (tools/handoff.ask_team); event_id = request_id da resposta.

Entrega: fila persistente htc_os_outbox (014_htc_os_outbox.sql). Cada evento é gravado e enviado na hora em segundo plano
(timeout de 10 s, 3 tentativas com espera crescente); o que falhar fica pending e o scheduler reprocessa a cada minuto.
Nada aqui levanta exceção para o atendimento nem segura a resposta ao cliente. Token só no cabeçalho; nunca em log nem em last_error.
HTC_OS_URL vazio = desligado: nenhum evento é criado.

Entrada: POST /webhooks/htc-os/reply (responder()): Bearer em tempo constante; idempotente por request_id (htc_os_replies).
mode "send" envia o texto pelo canal; "brief" entrega ao consultor, que redige no tom da Huda. Fora da janela de 24 h → 409
{"error": "fora_da_janela_24h"}; contato descadastrado → 409 {"error": "descadastrado"}. Registro na conversa como mensagem da Huda
(author ai:consultant), para não pausar o atendimento.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import structlog

from brain.core import bus, consent, db
from brain.core.logsafe import redact
from brain.settings import get_settings

log = structlog.get_logger(__name__)

SOURCE = "huda"
EVENTOS = ("lead", "message", "handoff", "human_request")
CANAIS = ("whatsapp", "instagram", "messenger", "webchat", "email")
TIMEOUT_S = 10.0
TENTATIVAS_POR_RODADA = 3
ESPERA_BASE_S = 1.0            # entre as tentativas da rodada: 1 s, 2 s
REPROCESSO_BASE_S = 60         # entre rodadas: 1, 2, 4… min (teto 1 h)
REPROCESSO_MAX_S = 3600
MAX_TENTATIVAS = 30            # 10 rodadas; depois 'dead'
LOCK_S = 120
JANELA_H = 24
CANAIS_COM_JANELA = ("whatsapp", "instagram", "messenger")
MOTIVOS_DESCADASTRO = ("consentimento_revogado", "marketing_suspenso", "revogado_em_outro_canal")

# gatilhos de core/handoff.py (sem severidade no handoff.yaml): mesma régua do config/escalation.yaml
SEVERIDADE_TRANSBORDO = {"human_request": "medium", "proposal": "low", "payment": "high", "complaint": "high", "dsar": "medium"}
ACAO_TRANSBORDO = {
    "human_request": "Assumir a conversa e responder ao cliente.",
    "proposal": "Acompanhar a proposta do balcão (prazo de 30 min) e completar o que faltar.",
    "payment": "Tratar o pagamento/reembolso com o cliente.",
    "complaint": "Ligar ou responder ao cliente e resolver a reclamação.",
    "dsar": "Encaminhar o pedido sobre dados pessoais ao Jurídico (prazo legal).",
}

_dormir = asyncio.sleep                          # testes trocam por um sono instantâneo
_transport: httpx.AsyncBaseTransport | None = None   # testes trocam por httpx.MockTransport (sem rede)


def agora() -> datetime:
    return datetime.now(timezone.utc)


def enabled() -> bool:
    return bool(get_settings().htc_os_url.strip())


class EnvioFalhou(Exception):
    pass


# ───────────────────────── contrato ─────────────────────────

def external_id(channel: str, channel_user_id: str) -> str:
    return f"{channel}:{channel_user_id}"


def ler_external_id(valor: Any) -> tuple[str, str] | None:
    canal, _, cuid = str(valor or "").partition(":")
    return (canal.strip(), cuid.strip()) if canal.strip() and cuid.strip() else None


def e164(phone: Any) -> str | None:
    digits = re.sub(r"\D", "", str(phone or ""))
    return f"+{digits}" if digits else None


def _corta(texto: Any, n: int) -> str | None:
    return str(texto)[:n] if texto else None


def _iso(d: Any) -> str | None:
    return d.isoformat() if isinstance(d, (date, datetime)) else (str(d) if d else None)


def _datas(r: Any) -> tuple[date | None, date | None]:
    """daterange do asyncpg (Range: lower/upper, upper exclusivo no formato canônico) → (início, fim inclusivo)."""
    if r is None or getattr(r, "isempty", False):
        return None, None
    lo, up = getattr(r, "lower", None), getattr(r, "upper", None)
    if isinstance(up, date) and not getattr(r, "upper_inc", False):
        up = up - timedelta(days=1)
    return lo, up


def _viagem(lead: dict[str, Any]) -> dict[str, Any]:
    ini, fim = _datas(lead.get("travel_dates"))
    adultos, criancas = lead.get("pax_adults"), lead.get("pax_children")
    grupo = ", ".join(p for p in (f"{adultos} adulto(s)" if adultos else "", f"{criancas} criança(s)" if criancas else "") if p) or None
    bmin, bmax = lead.get("budget_usd_min"), lead.get("budget_usd_max")
    orcamento = (f"USD {float(bmin):,.0f}–{float(bmax):,.0f}" if bmin and bmax else f"USD {float(bmin or bmax):,.0f}" if (bmin or bmax)
                 else lead.get("budget_tier"))
    utm = lead.get("utm") if isinstance(lead.get("utm"), dict) else {}
    return {
        "destination": utm.get("destination"),
        "start": _iso(ini), "end": _iso(fim),
        "dates_text": (f"{ini:%d/%m/%Y} – {fim:%d/%m/%Y}" if ini and fim and fim != ini else f"{ini:%d/%m/%Y}" if ini else None),
        "adults": adultos, "children": criancas, "party_description": grupo,
        "purpose": lead.get("occasion"), "preferences": lead.get("segment"), "budget": orcamento,
    }


def _pais(phone: str | None) -> str | None:
    from brain.channels.delivery_failures import market_from_phone
    code = market_from_phone(phone)[0]
    return None if code in ("unknown", "ambiguous") else code


def montar_evento(tipo: str, lead: dict[str, Any], *, event_id: str | None = None, message: Any = None, reply: Any = None,
                  summary: Any = None, handoff: dict[str, Any] | None = None, at: datetime | None = None) -> dict[str, Any]:
    """Payload exatamente no contrato do HTC OS. Campos sem valor vão como null."""
    if tipo not in EVENTOS:
        raise ValueError(f"evento desconhecido: {tipo}")
    canal = lead["channel"]
    phone = e164(lead.get("phone") or (lead["channel_user_id"] if canal == "whatsapp" else None))
    utm = dict(lead.get("utm") or {}) if isinstance(lead.get("utm"), dict) else {}
    ctwa = utm.pop("ctwa", None) or {}
    utm.pop("attended_by", None)
    utm.pop("destination", None)
    out: dict[str, Any] = {
        "source": SOURCE, "event": tipo,
        "external_id": external_id(canal, lead["channel_user_id"]),
        "event_id": event_id or f"{tipo}:{uuid.uuid4().hex}",
        "channel": canal,
        "name": lead.get("display_name"), "phone": phone, "email": lead.get("email"),
        "language": lead.get("language"), "country": _pais(phone), "market": lead.get("market_code"),
        "message": _corta(message, 4000), "reply": _corta(reply, 4000),
        "summary": _corta(summary if summary is not None else lead.get("notes"), 1500),
        "stage": lead.get("stage"),
        "travel": _viagem(lead),
        "referral": {k: ctwa.get(k) for k in ("source_id", "ad_id", "headline", "ctwa_clid")} if ctwa else None,
        "utm": utm,
        "at": (at or agora()).astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if tipo in ("handoff", "human_request"):
        h = handoff or {}
        out["handoff"] = {k: h.get(k) for k in ("trigger", "severity", "suggested_action", "question")}
    return out


def impressao(lead: dict[str, Any]) -> str:
    """Impressão do perfil: muda quando nome, contato, idioma, mercado, estágio, datas, pessoas, propósito ou orçamento mudam."""
    campos = {k: lead.get(k) for k in ("display_name", "phone", "email", "language", "market_code", "stage", "pax_adults",
                                       "pax_children", "occasion", "segment", "budget_usd_min", "budget_usd_max", "budget_tier")}
    campos["travel"] = [_iso(d) for d in _datas(lead.get("travel_dates"))]
    campos["destination"] = (lead.get("utm") or {}).get("destination") if isinstance(lead.get("utm"), dict) else None
    return hashlib.sha256(json.dumps(campos, default=str, sort_keys=True).encode()).hexdigest()


# ───────────────────────── fila e envio ─────────────────────────

def _erro(exc: BaseException) -> str:
    """Motivo curto, sem cabeçalho nem token (o texto da exceção do httpx não leva o Authorization; redact por garantia)."""
    if isinstance(exc, EnvioFalhou):
        return str(exc)[:200]
    return redact(f"{type(exc).__name__}: {exc}"[:200])


async def _post(payload: dict[str, Any]) -> None:
    s = get_settings()
    headers = {"Authorization": f"Bearer {s.htc_os_hub_token}", "X-HTC": "1", "Content-Type": "application/json"}
    body = json.dumps(payload, ensure_ascii=False, default=str).encode()
    async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=_transport) as c:
        r = await c.post(f"{s.htc_os_url.strip().rstrip('/')}/api/hub/ingest", content=body, headers=headers)
    if r.status_code == 409:   # event_id já recebido pelo painel: entregue
        return
    if r.status_code >= 300:
        raise EnvioFalhou(f"HTTP {r.status_code}")


async def enfileirar(payload: dict[str, Any], *, fingerprint: str | None = None) -> bool:
    """Grava na fila. False = event_id já estava lá (idempotente)."""
    row = await db.fetchrow(
        """INSERT INTO htc_os_outbox (event_id, event_type, external_id, fingerprint, payload)
           VALUES ($1, $2, $3, $4, $5) ON CONFLICT (event_id) DO NOTHING RETURNING id""",
        payload["event_id"], payload["event"], payload.get("external_id"), fingerprint, payload)
    return row is not None


async def _reivindicar(event_id: str | None = None, limite: int = 50) -> list[dict[str, Any]]:
    """Trava (LOCK_S) os eventos a enviar: um específico (envio na hora) ou os pendentes vencidos (varredura)."""
    now = agora()
    if event_id:
        return await db.fetch(
            """UPDATE htc_os_outbox SET locked_until = $2
               WHERE event_id = $1 AND status = 'pending' AND (locked_until IS NULL OR locked_until < $3)
               RETURNING id, event_id, event_type, payload, attempts""", event_id, now + timedelta(seconds=LOCK_S), now)
    return await db.fetch(
        """UPDATE htc_os_outbox SET locked_until = $2
           WHERE id IN (SELECT id FROM htc_os_outbox
                        WHERE status = 'pending' AND next_attempt_at <= $1 AND (locked_until IS NULL OR locked_until < $1)
                        ORDER BY id LIMIT $3 FOR UPDATE SKIP LOCKED)
           RETURNING id, event_id, event_type, payload, attempts""", now, now + timedelta(seconds=LOCK_S), limite)


async def _entregar(row: dict[str, Any]) -> bool:
    """Até 3 tentativas com espera crescente. Falhou: fica pending com próxima rodada mais espaçada (ou dead no limite)."""
    tentativas = int(row.get("attempts") or 0)
    erro = ""
    for i in range(TENTATIVAS_POR_RODADA):
        if tentativas >= MAX_TENTATIVAS:
            break
        if i:
            await _dormir(ESPERA_BASE_S * 2 ** (i - 1))
        tentativas += 1
        try:
            await _post(row["payload"])
        except Exception as exc:  # noqa: BLE001 — timeout, rede, HTTP ≥ 300: registra e tenta de novo
            erro = _erro(exc)
            continue
        await db.execute(
            """UPDATE htc_os_outbox SET status = 'sent', attempts = $2, sent_at = $3, last_error = NULL, locked_until = NULL
               WHERE id = $1""", row["id"], tentativas, agora())
        log.info("htc_os_sent", event_id=row["event_id"], kind=row["event_type"], attempts=tentativas)
        return True
    morto = tentativas >= MAX_TENTATIVAS
    rodadas = max(1, math.ceil(tentativas / TENTATIVAS_POR_RODADA))
    proxima = agora() + timedelta(seconds=min(REPROCESSO_BASE_S * 2 ** (rodadas - 1), REPROCESSO_MAX_S))
    await db.execute(
        """UPDATE htc_os_outbox SET status = $2, attempts = $3, last_error = $4, next_attempt_at = $5, locked_until = NULL
           WHERE id = $1""", row["id"], "dead" if morto else "pending", tentativas, erro or None, proxima)
    log.warning("htc_os_send_failed", event_id=row["event_id"], kind=row["event_type"], attempts=tentativas, error=erro, dead=morto)
    return False


async def publicar(payload: dict[str, Any], *, fingerprint: str | None = None) -> bool:
    """Grava na fila e envia já. Nunca levanta exceção. True = entregue agora."""
    try:
        if not await enfileirar(payload, fingerprint=fingerprint):
            return False
        return any([await _entregar(r) for r in await _reivindicar(payload["event_id"])])
    except Exception as exc:  # noqa: BLE001 — banco fora: o evento se perde, o atendimento segue
        log.error("htc_os_publish_failed", event_id=payload.get("event_id"), kind=payload.get("event"), error=_erro(exc))
        return False


async def reprocessar() -> dict[str, int]:
    """Scheduler, a cada minuto: reenvia os pendentes vencidos. Desligado = não faz nada. Nunca levanta exceção."""
    out = {"sent": 0, "failed": 0}
    if not enabled():
        return out
    try:
        for r in await _reivindicar():
            ok = await _entregar(r)
            out["sent" if ok else "failed"] += 1
    except Exception as exc:  # noqa: BLE001
        log.error("htc_os_sweep_failed", error=_erro(exc))
    if any(out.values()):
        log.info("htc_os_sweep", **out)
    return out


_tarefas: set[asyncio.Task] = set()


def _em_segundo_plano(coro: Any, nome: str) -> None:
    """Dispara sem segurar quem chamou (resposta ao cliente, ferramenta do agente)."""
    try:
        task = asyncio.create_task(coro, name=nome)
    except RuntimeError:   # sem loop rodando (script síncrono): não há o que fazer aqui
        coro.close()
        return
    _tarefas.add(task)
    task.add_done_callback(_tarefas.discard)


# ───────────────────────── eventos ─────────────────────────

async def _lead(lead_id: str | None) -> dict[str, Any] | None:
    if not lead_id:
        return None
    lead = await db.fetchrow("SELECT * FROM leads WHERE id = $1", lead_id)
    return lead if lead and lead.get("channel") in CANAIS else None


async def _ultima_troca(conversation_id: str | None) -> tuple[str | None, str | None]:
    """(última mensagem do cliente, última resposta enviada) da conversa."""
    if not conversation_id:
        return None, None
    rows = await db.fetch(
        """SELECT DISTINCT ON (direction) direction, body FROM messages
           WHERE conversation_id = $1 AND body IS NOT NULL AND (direction = 'out' OR author = 'client')
           ORDER BY direction, created_at DESC""", conversation_id)
    por = {r["direction"]: r["body"] for r in rows}
    return por.get("in"), por.get("out")


async def sincronizar_lead(lead: dict[str, Any]) -> bool:
    """Evento "lead" se o perfil mudou desde o último enviado (ou se nunca foi enviado)."""
    fp = impressao(lead)
    ext = external_id(lead["channel"], lead["channel_user_id"])
    ultimo = await db.fetchrow(
        "SELECT fingerprint FROM htc_os_outbox WHERE external_id = $1 AND event_type = 'lead' ORDER BY id DESC LIMIT 1", ext)
    anterior = (ultimo or {}).get("fingerprint")
    if anterior == fp:
        return False
    # determinístico: duas trocas simultâneas com o mesmo perfil geram o mesmo event_id (um envio só)
    payload = montar_evento("lead", lead, event_id=f"lead:{ext}:{fp[:16]}:{(anterior or '0')[:8]}")
    await publicar(payload, fingerprint=fp)
    return True


async def _trocar(lead_id: str, conversation_id: str | None, message: str | None, reply: str | None) -> None:
    try:
        lead = await _lead(lead_id)
        if not lead:
            return
        await sincronizar_lead(lead)
        if message is None:
            message, _ = await _ultima_troca(conversation_id)
        await publicar(montar_evento("message", lead, message=message, reply=reply))
    except Exception as exc:  # noqa: BLE001
        log.error("htc_os_message_failed", lead_id=lead_id, error=_erro(exc))


async def _transbordar(lead_id: str | None, conversation_id: str | None, event_id: str, tipo: str,
                       handoff: dict[str, Any], summary: str | None) -> None:
    try:
        lead = await _lead(lead_id)
        if not lead:
            return
        message, reply = await _ultima_troca(conversation_id)
        await publicar(montar_evento(tipo, lead, event_id=event_id, message=message, reply=reply, summary=summary, handoff=handoff))
    except Exception as exc:  # noqa: BLE001
        log.error("htc_os_handoff_failed", lead_id=lead_id, kind=tipo, error=_erro(exc))


def ao_trocar(lead_id: str, conversation_id: str | None, message: str | None, reply: str) -> None:
    """Depois de cada resposta da Huda: "lead" (se o perfil mudou) + "message". Não bloqueia."""
    if enabled():
        _em_segundo_plano(_trocar(lead_id, conversation_id, message, reply), "htc_os:message")


def ao_transbordar(lead_id: str | None, conversation_id: str | None, *, ref: str, trigger: str, severity: str | None = None,
                   suggested_action: str | None = None, summary: str | None = None) -> None:
    """Transbordo humano aberto → evento "handoff" (event_id = ref, ex.: handoff_event:<uuid>). Não bloqueia."""
    if not enabled() or not lead_id:
        return
    h = {"trigger": trigger, "severity": severity or SEVERIDADE_TRANSBORDO.get(trigger, "medium"),
         "suggested_action": suggested_action or ACAO_TRANSBORDO.get(trigger), "question": None}
    _em_segundo_plano(_transbordar(lead_id, conversation_id, f"handoff:{ref}", "handoff", h, summary), "htc_os:handoff")


def pedir_equipe(lead_id: str, conversation_id: str | None, question: str, context: str | None) -> str | None:
    """ask_team → evento "human_request". Devolve o request_id (o painel responde com ele); None = integração desligada."""
    if not enabled():
        return None
    request_id = f"hr_{uuid.uuid4().hex}"
    h = {"trigger": "ask_team", "severity": "medium", "suggested_action": "Responder à pergunta da Huda pelo painel.",
         "question": _corta(question, 1000)}
    _em_segundo_plano(_transbordar(lead_id, conversation_id, request_id, "human_request", h, _corta(context, 1500)),
                      "htc_os:human_request")
    return request_id


# ───────────────────────── resposta da equipe (POST /webhooks/htc-os/reply) ─────────────────────────

def verificar_token(authorization: str | None) -> bool:
    """Authorization: Bearer <HTC_OS_HUB_TOKEN>, comparado em tempo constante. Sem token configurado recusa tudo."""
    token = get_settings().htc_os_hub_token
    esquema, _, valor = (authorization or "").strip().partition(" ")
    if not token or esquema.lower() != "bearer" or not valor.strip():
        return False
    return secrets.compare_digest(valor.strip().encode(), token.encode())


async def _marcar_resposta(request_id: str, status: str, message_id: str | None = None, erro: str | None = None) -> None:
    await db.execute("UPDATE htc_os_replies SET status = $2, message_id = $3, last_error = $4, updated_at = now() WHERE request_id = $1",
                     request_id, status, message_id, erro)


def _ja_feito(row: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    if row["status"] == "processing":
        return 409, {"error": "em_andamento"}
    return 200, {"ok": True, "message_id": row.get("message_id"), "duplicate": True}


async def responder(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Resposta da equipe vinda do painel. Devolve (status HTTP, corpo)."""
    from brain import channels
    from brain.channels import delivery_failures

    request_id = str(body.get("request_id") or "").strip()[:200]
    texto = str(body.get("text") or "").strip()
    modo = str(body.get("mode") or "send").strip().lower()
    alvo = ler_external_id(body.get("external_id"))
    if not alvo and body.get("phone"):
        alvo = ("whatsapp", re.sub(r"\D", "", str(body["phone"])))
    if not request_id or not texto or modo not in ("send", "brief") or not alvo or not alvo[1]:
        return 400, {"error": "corpo_invalido"}
    canal, cuid = alvo
    if canal not in CANAIS or canal not in channels.SENDERS:
        return 400, {"error": "canal_nao_suportado"}

    feito = await db.fetchrow("SELECT status, message_id FROM htc_os_replies WHERE request_id = $1", request_id)
    if feito and feito["status"] != "failed":
        return _ja_feito(feito)
    lead = await db.fetchrow("SELECT * FROM leads WHERE channel = $1 AND channel_user_id = $2", canal, cuid)
    if not lead:
        return 404, {"error": "contato_nao_encontrado"}
    lead_id = str(lead["id"])
    if await consent.motivo_bloqueio_marketing(lead_id, canal) in MOTIVOS_DESCADASTRO:
        log.info("htc_os_reply_refused", request_id=request_id, lead_id=lead_id, reason="descadastrado")
        return 409, {"error": "descadastrado"}
    if canal in CANAIS_COM_JANELA and not await consent.dentro_da_janela(lead_id, canal, JANELA_H):
        log.info("htc_os_reply_refused", request_id=request_id, lead_id=lead_id, reason="fora_da_janela_24h")
        return 409, {"error": "fora_da_janela_24h"}

    autor = _corta(str(body.get("author") or "").strip(), 200)
    claim = await db.fetchrow(
        """INSERT INTO htc_os_replies (request_id, lead_id, mode, author) VALUES ($1, $2, $3, $4)
           ON CONFLICT (request_id) DO UPDATE SET status = 'processing', mode = EXCLUDED.mode, author = EXCLUDED.author,
                                                  last_error = NULL, updated_at = now()
           WHERE htc_os_replies.status = 'failed'
           RETURNING request_id""", request_id, lead_id, modo, autor)
    if not claim:   # outra entrega do mesmo request_id chegou primeiro
        feito = await db.fetchrow("SELECT status, message_id FROM htc_os_replies WHERE request_id = $1", request_id)
        return _ja_feito(feito or {"status": "processing"})

    if modo == "brief":
        # o consultor redige no tom da Huda e envia pelo fluxo normal (orchestrator.handle_task → consultant.team_brief)
        await bus.publish(bus.TASKS, {"agent": "consultant", "task": "team_brief", "lead_id": lead_id, "text": texto[:4000]})
        await _marcar_resposta(request_id, "queued")
        log.info("htc_os_reply_briefed", request_id=request_id, lead_id=lead_id, author=autor)
        return 200, {"ok": True, "message_id": None, "queued": True}

    conv = await db.open_conversation(lead_id, canal)
    conv_id = str(conv["id"])
    ev = {"channel": canal, "channel_user_id": cuid, "text": texto, "lead_id": lead_id, "conversation_id": conv_id,
          "author": "ai:consultant", "purpose": "session_reply", "outbound_id": f"htc_os:{request_id}"}
    if canal == "whatsapp" and delivery_failures.br_paused(ev):
        await _marcar_resposta(request_id, "failed", erro="whatsapp_br_pausado")
        return 409, {"error": "whatsapp_br_pausado"}
    try:
        message_id = await channels.SENDERS[canal](ev)
    except Exception as exc:  # noqa: BLE001 — a equipe vê o erro no painel e pode reenviar o mesmo request_id
        await _marcar_resposta(request_id, "failed", erro=_erro(exc))
        log.error("htc_os_reply_send_failed", request_id=request_id, lead_id=lead_id, error=_erro(exc))
        return 502, {"error": "falha_no_envio"}
    message_id = str(message_id) if message_id else None
    await _marcar_resposta(request_id, "sent", message_id=message_id)
    try:
        await db.log_message(conv_id, "out", "ai:consultant", texto, channel_message_id=message_id)
    except Exception as exc:  # noqa: BLE001 — já saiu para o cliente: não pode virar erro (o painel reenviaria)
        log.error("htc_os_reply_log_failed", request_id=request_id, error=_erro(exc))
    log.info("htc_os_reply_sent", request_id=request_id, lead_id=lead_id, author=autor)
    ao_trocar(lead_id, conv_id, None, texto)
    return 200, {"ok": True, "message_id": message_id}
