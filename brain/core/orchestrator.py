"""Orquestrador: consome os streams e chama o agente certo.

inbound  → triagem (Jev → roteador) → gatilho humano? handoff : consultor do mercado (24/7, sem fila humana)
           transbordo (humano, proposta, pagamento, reclamação, DSAR) → handoff_events + alerta à equipe (brain/core/handoff.py)
tasks    → agente.método (cron/eventos)
outbound → adaptador do canal
alerts   → WhatsApp do CEO
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import structlog

from brain.channels import dispatch, email as email_ch, whatsapp_send
from brain.core import bus, consent, db, descadastro, guardrails, handoff, registry, retry
from brain.settings import active_markets, ceo_whatsapp_valido, escalation_config, get_settings

log = structlog.get_logger(__name__)
GROUP = "brain"


async def _severe_complaint_confirmed(lead_id: str) -> bool:
    rows = await db.fetch(
        """SELECT m.sentiment FROM messages m JOIN conversations c ON c.id = m.conversation_id
           WHERE c.lead_id = $1 AND m.direction = 'in' ORDER BY m.created_at DESC LIMIT 2""", lead_id)
    return len(rows) == 2 and all((r["sentiment"] or 0) <= -0.6 for r in rows)


_INTENT = {descadastro.LISTA: "unsubscribe", descadastro.AMBIGUO: "unsubscribe_ambiguous", descadastro.CLARO: "unsubscribe_out_of_list"}


async def _handle_consent(event: dict[str, Any], lead: dict[str, Any] | None) -> bool:
    """Descadastro e pedido de exclusão de dados no WhatsApp, antes de qualquer agente (docs/decisoes/descadastro-fora-da-lista.md).

    lista   → revoga e confirma.          ambiguo → suspende e pergunta uma vez; "sim" revoga, "não" retoma.
    claro   → suspende, avisa e abre tarefa humana (não revoga sozinho).   DSAR → abre o pedido com prazo.
    True = tratado aqui (registrou e, se cabia, respondeu com mensagem transacional no idioma do lead); o consultor não responde.
    """
    if event["channel"] != "whatsapp":
        return False
    text = event.get("text", "")
    canal = event["channel"]
    c = descadastro.classificar(text)
    lang_dsar = None if c else consent.detectar_dsar(text)
    resposta = None
    if not (c or lang_dsar):
        # resposta à pergunta do caso ambíguo: só consulta o banco se a mensagem parece "sim"/"não"
        resposta = descadastro.interpretar_resposta(text) if lead else None
        if not (resposta and await consent.confirmacao_pendente(str(lead["id"]), canal)):  # type: ignore[index]
            return False
    if lead is None:  # primeira mensagem já é o descadastro/pedido: o lead precisa existir para o registro
        lead = await db.upsert_lead(canal, event["channel_user_id"], display_name=event.get("display_name"), phone=event.get("phone"))
    lead_id = str(lead["id"])
    conv = await db.open_conversation(lead_id, canal)
    conv_id = str(conv["id"])
    idioma_msg = c.idioma if c else lang_dsar
    lang = consent.idioma_confirmacao(lead.get("language"), idioma_msg, "dsar" if lang_dsar else "descadastro")
    reply: str | None = None

    if resposta == "sim":
        await consent.revogar_marketing(lead_id, canal, texto=text, idioma=lang, origem="whatsapp_confirmacao",
                                        classe=descadastro.AMBIGUO, resposta=text)
        reply, intent = consent.texto_confirmacao("descadastro", lang), "unsubscribe_confirmed"
    elif resposta == "nao":
        await consent.retomar_marketing(lead_id, canal, resposta=text)
        reply, intent = consent.texto_confirmacao("mantido", lang), "unsubscribe_declined"
    elif lang_dsar:
        req = await consent.abrir_dsar(lead_id, canal, event["channel_user_id"], text,
                                       jurisdiction="LGPD" if lead.get("market_code") == "BR" else None)
        reply, intent = consent.texto_confirmacao("dsar", lang, prazo=f"{req['due_at']:%d/%m/%Y}"), "dsar_erasure"
    elif c and c.classe == descadastro.LISTA:
        await consent.revogar_marketing(lead_id, canal, texto=text, idioma=lang, classe=c.classe)
        reply, intent = consent.texto_confirmacao("descadastro", lang), _INTENT[c.classe]
    elif c:
        intent = _INTENT[c.classe]
        s = await consent.suspender_marketing(lead_id, canal, texto=text, idioma=lang, classe=c.classe)
        if s["status"] == "revoked":  # já descadastrado: só reconfirma, como no termo da lista
            reply = consent.texto_confirmacao("descadastro", lang)
        else:
            if c.classe == descadastro.CLARO:
                await consent.abrir_revisao_humana(
                    lead_id, canal, conversation_id=conv_id,
                    resumo=f"Pedido de descadastro fora da lista ({c.idioma}, '{c.motivo}'): {text[:300]!r}. Marketing suspenso; não revogado.")
            if s["nova"]:  # uma mensagem por suspensão: repetir o pedido não repete a pergunta nem o aviso
                reply = consent.texto_confirmacao("pergunta" if c.classe == descadastro.AMBIGUO else "pausa", lang)
        log.info("unsubscribe_classified", lead_id=lead_id, detection_class=c.classe, language=c.idioma, rule=c.motivo,
                 new_suspension=s["nova"], status=s["status"])

    await db.log_message(conv_id, "in", "client", text, channel_message_id=event.get("message_id"), language=lang, intent=intent)
    if reply:
        await db.log_message(conv_id, "out", "system", reply)
        await bus.publish(bus.OUTBOUND, {"channel": canal, "channel_user_id": event["channel_user_id"], "text": reply,
                                         "lead_id": lead_id, "conversation_id": conv_id, "author": "system",
                                         "purpose": "transactional", "reply_to": event.get("message_id")})
    if lang_dsar:  # a exclusão é executada por humano: transbordo DSAR (a confirmação ao cliente já saiu acima)
        await _abrir_transbordos(conv_id, lead_id, [{"trigger": "dsar", "subtype": "erasure", "detected_by": "keyword",
                                                     "language": lang_dsar, "details": {"intent": "dsar_erasure"}}])
    return True


async def _abrir_transbordos(conversation_id: str, lead_id: str, deteccoes: list[dict[str, Any]]) -> list[str]:
    """Registra os transbordos (deduplicados por conversa e gatilho) e alerta a equipe em segundo plano.
    Devolve os gatilhos novos que pedem aviso ao cliente. Falha aqui só vira log: o atendimento segue."""
    novos = []
    for d in deteccoes:
        try:
            ev = await handoff.registrar(conversation_id, lead_id, d)
        except Exception as exc:  # noqa: BLE001
            log.error("handoff_register_failed", trigger=d["trigger"], error=f"{type(exc).__name__}: {exc}"[:300])
            continue
        if ev["novo"]:
            handoff.alertar_em_segundo_plano(ev["id"])
            if handoff.avisa_cliente(d["trigger"]):
                novos.append(d["trigger"])
    return novos


# "Crie seu roteiro" (webchat mode=builder): preço e proposta não viram transbordo (a equipe manda os valores depois que o
# cliente envia o roteiro pela página); pedido de humano, reclamação, DSAR e emergência continuam valendo
BUILDER_SEM_TRANSBORDO = {"proposal", "payment"}
BUILDER_SEM_GATILHO = {"payment_threshold"}


def _modo_builder(event: dict[str, Any]) -> bool:
    return event.get("channel") == "webchat" and event.get("mode") == "builder"


async def _transbordo(event: dict[str, Any], lead: dict[str, Any] | None, triage: dict[str, Any]) -> list[str]:
    """Pedido de humano, proposta, pagamento, reclamação ou DSAR na mensagem → evento em handoff_events + alerta à equipe."""
    deteccoes = handoff.detectar(event.get("text"), triage)
    if _modo_builder(event):
        deteccoes = [d for d in deteccoes if d.get("trigger") not in BUILDER_SEM_TRANSBORDO]
    if not deteccoes:
        return []
    try:
        if lead is None:  # primeira mensagem: o evento precisa de lead e conversa (o consultor reaproveita os dois)
            lead = await db.upsert_lead(event["channel"], event["channel_user_id"], display_name=event.get("display_name"),
                                        phone=event.get("phone"), email=event.get("email"))
        conv = await db.open_conversation(str(lead["id"]), event["channel"])
    except Exception as exc:  # noqa: BLE001
        log.error("handoff_conversation_failed", error=f"{type(exc).__name__}: {exc}"[:300])
        return []
    return await _abrir_transbordos(str(conv["id"]), str(lead["id"]), deteccoes)


async def _gravar_referral(event: dict[str, Any]) -> None:
    """Primeira mensagem vinda de anúncio (Click to WhatsApp, referral do IG/Messenger) → leads.ad_referral, sem sobrescrever.
    Falha aqui só vira log: o atendimento segue."""
    try:
        await db.gravar_referral_anuncio(event["channel"], event["channel_user_id"], event["referral"])
        log.info("lead_ad_referral", channel=event["channel"], ad_id=event["referral"].get("ad_id"))
    except Exception as exc:  # noqa: BLE001
        log.error("lead_ad_referral_failed", error=f"{type(exc).__name__}: {exc}"[:300])


async def handle_inbound(event: dict[str, Any]) -> None:
    router = registry.get("escalation_router")
    consultant = registry.get("consultant")
    lead = await db.fetchrow("SELECT * FROM leads WHERE channel = $1 AND channel_user_id = $2", event["channel"], event["channel_user_id"])
    if event.get("referral") and not (lead or {}).get("ad_referral"):
        await _gravar_referral(event)
    if await _handle_consent(event, lead):
        return
    triage = await router.triage(event, lead)  # type: ignore[attr-defined]

    triggers = [t for t in triage["triggers"] if not t.endswith(":candidate")]
    if _modo_builder(event):
        triggers = [t for t in triggers if t not in BUILDER_SEM_GATILHO]
    if "severe_complaint:candidate" in triage["triggers"] and lead and await _severe_complaint_confirmed(str(lead["id"])):
        triggers.append("severe_complaint")
    if "vip_arrival:candidate" in triage["triggers"] and "vip_arrival" in {t["id"] for t in escalation_config()["triggers"]}:
        triggers.append("vip_arrival")
    if "business_decision:candidate" in triage["triggers"] or triage.get("intent") == "mice":
        # MICE / grupo grande: o consultor acolhe e o MICE & Eventos (HCB1) monta o RFP e a proposta
        # aviso do sistema vai em campo próprio, nunca concatenado ao texto do cliente (defesa contra injeção de prompt)
        event = {**event, "system_notes": [*event.get("system_notes", []), "Pedido de grupo/evento. Acolha, confirme pax, datas e empresa, diga que a equipe de eventos (HCB1) envia proposta preliminar em 24 h. Não cote aqui."]}
        if lead:
            await bus.publish(bus.TASKS, {"agent": "mice_events", "task": "handle_rfp", "lead_id": str(lead["id"]), "note": event.get("text", "")[:1500]})
    # B2B: agência de viagens pedindo parceria → Prospecção, não o consultor
    if triage.get("intent") == "partner_agency" and not triggers:
        await bus.publish(bus.TASKS, {"agent": "prospector", "task": "inbound_partner", "event": event})

    # o consultor responde SEMPRE (mesmo com handoff, manda a mensagem-ponte do gatilho e abre o caso pela ferramenta)
    if triggers:
        cfg = {t["id"]: t for t in escalation_config()["triggers"]}
        first = sorted(triggers, key=lambda t: ["critical", "high", "medium"].index(cfg[t]["severity"]))[0]
        event = {**event, "system_notes": [*event.get("system_notes", []), f"Gatilho de escalonamento '{first}' detectado. "
                 f"Responda com a mensagem-ponte definida ({cfg[first]['ai_reply_before_handoff'].strip()}) e chame "
                 f"escalate_to_human(trigger_id='{first}') com resumo e ação sugerida."]}
    avisar = await _transbordo(event, lead, triage)
    if avisar and not triggers:  # com gatilho de escalonamento a mensagem-ponte acima já cobre o aviso
        event = {**event, "system_notes": [*event.get("system_notes", []), handoff.nota_cliente(avisar[0], triage.get("language"))]}
    await consultant.handle_inbound(event, triage)  # type: ignore[attr-defined]


# ids que uma tarefa pode trazer no payload → tabela onde o prefixo curto é resolvido
IDS_DA_TAREFA = {"lead_id": "leads", "partner_id": "partner_agencies"}
TODOS_OS_MERCADOS = {"ALL", "TODOS", "*"}


def _obrigatorios(fn: Any) -> list[str]:
    """Parâmetros sem valor padrão do método da tarefa (sem self)."""
    import inspect
    return [n for n, p in inspect.signature(fn).parameters.items()
            if p.default is inspect.Parameter.empty and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]


def _todos_os_mercados(valor: Any, obrigatorio: bool) -> bool:
    """"ALL" (e sinônimos) sempre; vazio/None só quando o método exige mercado (quem aceita None já trata como global)."""
    if valor is None or not str(valor).strip():
        return obrigatorio
    return str(valor).strip().upper() in TODOS_OS_MERCADOS


async def handle_task(task: dict[str, Any]) -> None:
    agent_name, method = task["agent"], task["task"]
    if agent_name == "_channels":
        if method == "poll_email":
            await email_ch.poll()
        return
    if agent_name == "prospector" and method == "inbound_partner":
        ev = task["event"]
        prospector = registry.get("prospector")
        text = (await prospector.run(f"Mensagem recebida via {ev['channel']} de uma agência de viagens interessada em parceria:\n"  # type: ignore[attr-defined]
                                     f"{guardrails.untrusted('mensagem_cliente', ev.get('text', ''))}\n{guardrails.DATA_RULE}\n\n"
                                     "Cadastre com upsert_partner_agency (o que der para inferir), responda no idioma dela em ≤ 100 palavras com a proposta de valor "
                                     "(DMC licenciada em Dubai desde 2010, frota própria, comissão a combinar) e peça o e-mail/site; registre com log_outreach.", trigger="event")).text
        if text.strip():
            await bus.publish(bus.OUTBOUND, {"channel": ev["channel"], "channel_user_id": ev["channel_user_id"], "text": text.strip(), "author": "ai:prospector"})
        return
    agent = registry.get(agent_name)
    fn = getattr(agent, method, None)
    if fn is None:
        log.error("task_unknown", agent=agent_name, task=method)
        return
    kwargs: dict[str, Any] = {}
    params = fn.__code__.co_varnames[: fn.__code__.co_argcount]
    obrigatorios = _obrigatorios(fn)
    if "market_code" in params and _todos_os_mercados(task.get("market_code"), "market_code" in obrigatorios):
        # "ALL"/vazio (ex.: CEO delegou content_studio.daily_batch com market ALL): uma tarefa por mercado ativo,
        # como o scheduler já faz (_fan_out). Antes: ValueError "mercado desconhecido: ALL" e DLQ.
        mercados = active_markets()
        for code in mercados:
            await bus.publish(bus.TASKS, {**task, "market_code": code})
        log.info("task_fan_out", agent=agent_name, task=method, requested=task.get("market_code"), markets=mercados)
        return
    if task.get("market_code") and "market_code" in params:
        kwargs["market_code"] = task["market_code"]
    if task.get("note") and "note" in params:
        kwargs["note"] = task["note"]
    if "note" in obrigatorios:   # ex.: consultant.followup(lead_id, note): nota vazia é válida
        kwargs.setdefault("note", "")
    for key, tabela in IDS_DA_TAREFA.items():
        if task.get(key) and key in params:
            # id vindo de texto (alerta mostra "lead 6f36b386"): prefixo → UUID completo; sem par único → descarta
            full = await db.resolver_uuid(tabela, task[key])
            if not full:
                log.warning("task_dropped", agent=agent_name, task=method, reason=f"{key}_invalido",
                            value=str(task[key])[:40], delegated_by=task.get("delegated_by"))
                return
            kwargs[key] = full
    if task.get("text") and "text" in params:
        kwargs["text"] = task["text"]
    faltando = [p for p in obrigatorios if p not in kwargs]
    if faltando:
        # ex.: consultant.followup sem lead_id → antes KeyError 'lead_id' e DLQ; é tarefa mal montada, não falha passageira
        log.warning("task_dropped", agent=agent_name, task=method, reason="faltam_campos", missing=faltando,
                    delegated_by=task.get("delegated_by"))
        return
    if task.get("delegated_by"):
        log.info("task_delegated", agent=agent_name, task=method, by=task["delegated_by"], tier_hint=task.get("tier_hint"))
    out = await fn(**kwargs)
    log.info("task_done", agent=agent_name, task=method, market=task.get("market_code"), chars=len(str(out or "")))
    # tarefas encadeadas
    if agent_name == "content_studio" and method == "daily_batch":
        await bus.publish(bus.TASKS, {"agent": "compliance", "task": "review_pending", "market_code": task.get("market_code")})
    if agent_name == "paid_media" and method == "optimize":
        await bus.publish(bus.TASKS, {"agent": "compliance", "task": "review_pending"})
    if agent_name == "ceo" and method == "ceo_briefing":
        await bus.publish(bus.TASKS, {"agent": "ceo", "task": "approve_within_rules"})
    if agent_name == "strategist" and method == "weekly_strategy":
        await bus.publish(bus.TASKS, {"agent": "paid_media", "task": "optimize"})


CEO_WA_LOG_EVERY_S = 3600
_ceo_wa_logged_at: float | None = None


async def handle_alert(alert: dict[str, Any]) -> None:
    global _ceo_wa_logged_at
    s = get_settings()
    if not s.ceo_whatsapp:
        log.warning("alert_no_ceo_number", text=alert.get("text", "")[:200])
        return
    if not ceo_whatsapp_valido(s.ceo_whatsapp):
        # placeholder (+9715XXXXXXXX) ou número malformado: a Graph API devolve 131009 e o alerta iria para a DLQ.
        # Não tenta o WhatsApp; o alerta fica no stream alerts e segue pelos demais caminhos (transbordo → HTC OS/dashboard).
        agora_s = time.monotonic()
        if _ceo_wa_logged_at is None or agora_s - _ceo_wa_logged_at >= CEO_WA_LOG_EVERY_S:
            _ceo_wa_logged_at = agora_s
            log.warning("ceo_whatsapp_invalido", sufixo=s.ceo_whatsapp.strip()[-3:], kind=alert.get("kind"),
                        severity=alert.get("severity"))
        return
    prefix = {"critical": "🚨 ", "high": "⚠️ ", "medium": "• ", "low": ""}.get(alert.get("severity", "low"), "")
    await whatsapp_send({"channel_user_id": s.ceo_whatsapp.lstrip("+"), "text": f"{prefix}{alert.get('text', '')}"[:4000], "kind": "ceo_alert"})


def _policy(stream: str) -> retry.RetryPolicy:
    """Envio (outbound/alerts) retenta com backoff; inbound/tasks não retentam (evita resposta e custo de LLM em dobro),
    mas a falha vai para a DLQ em vez de sumir."""
    s = get_settings()
    attempts = s.queue_max_attempts if stream in (bus.OUTBOUND, bus.ALERTS) else 1
    return retry.RetryPolicy(max_attempts=max(1, attempts), base_delay_s=s.queue_retry_base_delay_s,
                             max_delay_s=s.queue_retry_max_delay_s, jitter_ratio=s.queue_retry_jitter_ratio)


SEND_STREAMS = (bus.OUTBOUND, bus.ALERTS)


async def process_message(stream: str, handler, msg_id: str, event: dict[str, Any], policy: retry.RetryPolicy, *,
                          sink: Any = bus, consumer: str = "", rng=None, clock=None) -> str:
    """Um evento do stream. Devolve o desfecho: sent | retry | dlq | duplicate | pending.

    Ack só depois de sucesso, ou de a falha estar gravada de forma durável (retry agendado ou DLQ); nunca em finally.
    Envio (outbound/alerts): a chave delivery_id segue o evento nos retries; envio já feito não sai de novo.
    """
    key, outcome = None, ""
    if stream in SEND_STREAMS:
        event = retry.with_delivery_id(event, msg_id)
        key = retry.delivery_id(event)
        if await sink.already_delivered(key):   # mesma entrega de novo (worker caiu entre o envio e o ack): só ack
            log.info("delivery_duplicate_skipped", stream=stream, msg_id=msg_id)
            outcome = "duplicate"
    if not outcome:
        try:
            await handler(event)
            outcome = "sent"
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 — nada derruba o worker; a falha vira retry agendado ou DLQ
            try:
                d = await retry.route_failure(sink, stream, msg_id, event, exc, policy, rng=rng, clock=clock)
                log.error("handler_failed", stream=stream, consumer=consumer, action=d.action, attempts=d.attempts,
                          delay_s=round(d.delay_s, 1), error=d.reason[:400])
                outcome = d.action
            except Exception as route_exc:  # noqa: BLE001 — sem registro durável não há ack: a entrega fica pendente
                log.error("failure_routing_failed", stream=stream, msg_id=msg_id, error=f"{type(route_exc).__name__}"[:200])
                return "pending"
        if outcome == "sent" and key:
            try:
                await sink.mark_delivered(key)
            except Exception:  # noqa: BLE001 — o envio já saiu: segue para o ack mesmo assim
                log.error("delivery_mark_failed", stream=stream, msg_id=msg_id)
    try:
        await sink.ack(stream, GROUP, msg_id)
    except Exception:  # noqa: BLE001
        log.error("ack_failed", stream=stream, msg_id=msg_id)
    return outcome


async def _loop(stream: str, handler, consumer: str) -> None:
    policy = _policy(stream)
    async for msg_id, event in bus.consume(stream, GROUP, consumer):
        await process_message(stream, handler, msg_id, event, policy, consumer=consumer)


async def _retry_pump() -> None:
    """Devolve aos streams as reentregas cujo backoff venceu."""
    while True:
        for stream in (bus.OUTBOUND, bus.ALERTS, bus.INBOUND, bus.TASKS):
            n = await bus.pump_retries(stream)
            if n:
                log.info("retry_requeued", stream=stream, n=n)
        await asyncio.sleep(1)


async def _supervise_pump() -> None:
    while True:
        try:
            await _retry_pump()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001
            log.error("worker_died", stream="retry", consumer="retry-pump", error=f"{type(exc).__name__}: {exc}"[:400])
            await asyncio.sleep(5)


async def _supervise(stream: str, handler, consumer: str) -> None:
    """Mantém o worker vivo: se o loop morrer (Redis caiu, bug), registra e sobe de novo em 5 s."""
    while True:
        try:
            await _loop(stream, handler, consumer)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001
            log.error("worker_died", stream=stream, consumer=consumer, error=f"{type(exc).__name__}: {exc}"[:400])
            await asyncio.sleep(5)


async def run_workers() -> list[asyncio.Task]:
    """Sobe os consumidores supervisionados. Vários consumidores de inbound para responder em paralelo."""
    n_inbound = max(1, get_settings().inbound_workers)
    specs = [*((bus.INBOUND, handle_inbound, f"inbound-{i}") for i in range(n_inbound)),
             *((bus.TASKS, handle_task, f"tasks-{i}") for i in range(2)),
             (bus.OUTBOUND, dispatch, "outbound-0"), (bus.ALERTS, handle_alert, "alerts-0")]
    tasks = [asyncio.create_task(_supervise(*spec), name=f"worker:{spec[2]}") for spec in specs]
    tasks.append(asyncio.create_task(_supervise_pump(), name="worker:retry-pump"))
    log.info("workers_started", n=len(tasks))
    return tasks
