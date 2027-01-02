"""Cotações: monta, aplica desconto dentro da autonomia, gera PDF, registra."""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Any

import httpx

from brain.core import db
from brain.settings import agency_config, get_settings, market
from brain.integrations import htc_os
from brain.tools import catalog, create_sdk_mcp_server, err, ok, tool

SERVER = "quotes"

FX_FALLBACK = {"USD": 1.0, "AED": 3.6725, "BRL": 5.4, "INR": 84.0, "SAR": 3.75, "GBP": 0.78, "EUR": 0.92, "RUB": 95.0}


async def fx(currency: str) -> float:
    """Taxa USD→moeda. Tenta uma API pública; cai no fallback estático."""
    if currency == "USD":
        return 1.0
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get("https://open.er-api.com/v6/latest/USD")
            return float(r.json()["rates"][currency])
    except Exception:  # noqa: BLE001
        return FX_FALLBACK.get(currency, 1.0)


PDF_CLAIM_STALE_S = 600   # reivindicação de PDF parada há 10 min (worker morreu no meio) pode ser assumida

# um único PDF por cotação (migração 013): quem insere gera; reivindicação vencida e sem URL pode ser assumida
PDF_CLAIM_SQL = """
INSERT INTO quote_pdfs (quote_id, claimed_by) VALUES ($1, $2)
ON CONFLICT (quote_id) DO UPDATE SET claimed_by = EXCLUDED.claimed_by, claimed_at = now()
 WHERE quote_pdfs.url IS NULL AND quote_pdfs.claimed_at < now() - make_interval(secs => $3)
RETURNING quote_id"""


async def _quote_for_request(proposal_request_id: str) -> dict[str, Any]:
    """Cotação já criada para a solicitação do balcão (idempotência: não cria outra)."""
    q = await db.fetchrow("""SELECT id, status, total_usd, total_local, local_currency, valid_until FROM quotes
                             WHERE proposal_request_id = $1""", proposal_request_id)
    return ok({"quote_id": str(q["id"]), "status": q["status"], "total_usd": q["total_usd"], "total_local": q["total_local"],  # type: ignore[index]
               "currency": q["local_currency"], "valid_until": str(q["valid_until"]), "reused": True,  # type: ignore[index]
               "note": "Já existe cotação para esta solicitação; use este quote_id."})


def _e_uuid(valor: Any) -> bool:
    try:
        uuid.UUID(str(valor))
    except (TypeError, ValueError, AttributeError):
        return False
    return True


def _sem_preco(ref: Any) -> dict[str, Any]:
    return err(f"item {ref} sem preço no catálogo: passe a proposta para a equipe")


def _preco_htc_os(item: dict[str, Any], variante: Any) -> tuple[Any, Any, str | None] | None:
    """(preço de venda USD, price_basis, rótulo da variação) do item já passado por catalog._do_htc_os.
    Com variant_sku usa o preço dessa variação (None = variação não existe); sem ela, o preço do item."""
    if variante:
        v = next((v for v in item.get("variants") or [] if str(v.get("sku")) == str(variante)), None)
        if v is None:
            return None
        return v.get("sell_price_usd"), v.get("price_basis") or item.get("price_basis"), v.get("label")
    return item.get("sell_price_usd"), item.get("price_basis"), None


def _preco_valido(valor: Any) -> float | None:
    try:
        p = float(valor)
    except (TypeError, ValueError):
        return None
    return p if p > 0 and p == p else None


async def _itens_do_catalogo(refs: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """catalog_item_id → {"local": linha do catalog_items} ou {"htc_os": item de catalog._do_htc_os}.
    Aceita o uuid do catalog_items ou o code/sku devolvido pelo search_catalog. uuid → catalog_items ativo por id.
    code/sku → primeiro o HTC OS (fonte única de catálogo e preço; mesma integração do get_item); só com o HTC OS desligado
    ou sem o item cai no catalog_items ativo por sku (defasado). Inexistente → (…, err()); nunca estoura SQL."""
    unicos = list(dict.fromkeys(refs))
    itens: dict[str, dict[str, Any]] = {}
    if htc_os.enabled():
        for ref in unicos:
            if not _e_uuid(ref):
                remoto = await htc_os.catalogo_item(ref)
                if remoto:
                    itens[ref] = {"htc_os": catalog._do_htc_os(remoto, "pt")}
    uuids = [r for r in unicos if _e_uuid(r)]
    skus = [r for r in unicos if not _e_uuid(r) and r not in itens]
    rows = await db.fetch(
        """SELECT id, sku, name, sell_price_usd, net_price_usd, seasonality, price_basis FROM catalog_items
           WHERE active AND (id = ANY($1::uuid[]) OR sku = ANY($2::text[]))""", uuids, skus) if uuids or skus else []
    by_id = {str(r["id"]): r for r in rows}
    by_sku = {str(r["sku"]): r for r in rows if r.get("sku")}
    for ref in unicos:
        if ref in itens:
            continue
        r = by_id.get(ref) if _e_uuid(ref) else by_sku.get(ref)
        if r is None:
            return {}, err(f"item {ref} não existe no catálogo: use o id ou o code/sku devolvido pelo search_catalog; nunca invente preço")
        itens[ref] = {"local": r}
    return itens, None


def _fora_de_temporada(item: dict[str, Any], dia: Any) -> bool:
    if not dia:
        return False
    de, ate = item.get("season_from"), item.get("season_to")
    return bool((de and str(dia) < str(de)) or (ate and str(dia) > str(ate)))


@tool("build_quote", "Cria uma cotação a partir de itens do catálogo. items = [{catalog_item_id, qty, date, variant_sku}]: catalog_item_id aceita o id ou o code/sku devolvido pelo search_catalog/get_item (ex.: HTL00102); variant_sku (opcional) = sku da variação escolhida, obrigatório quando o item só tem preço nas variants. Item sem preço no catálogo não é cotado. discount_pct até o limite autônomo; acima disso a cotação fica 'draft' aguardando aprovação. No balcão, passe proposal_request_id: uma única cotação por solicitação (se já existir, devolve a mesma). Retorna totais em USD e na moeda do mercado, margem e id.", {"lead_id": str, "market_code": str, "title": str, "items": list, "discount_pct": float, "proposal_request_id": str})
async def build_quote(args: dict[str, Any]) -> dict[str, Any]:
    items_in = args.get("items") or []
    if not items_in:
        return err("cotação sem itens")
    prid = args.get("proposal_request_id") or None
    if prid and await db.fetchrow("SELECT 1 FROM quotes WHERE proposal_request_id = $1", prid):
        return await _quote_for_request(prid)
    refs = [str((i or {}).get("catalog_item_id") or "").strip() if isinstance(i, dict) else "" for i in items_in]
    if not all(refs):
        return err("item sem catalog_item_id: use o id ou o code/sku devolvido pelo search_catalog")
    by_ref, erro = await _itens_do_catalogo(refs)
    if erro:
        return erro

    lines, subtotal, net_total, net_conhecido = [], 0.0, 0.0, True
    for ref, it in zip(refs, items_in):
        # quantidade negativa abatia do subtotal sem passar pelo controle de desconto; 0 virava 1 e 2.9 virava 2 sem aviso.
        # Só o campo ausente vale 1.
        qty = it.get("qty")
        qty = 1 if qty is None else int(qty) if isinstance(qty, str) and qty.strip().isdigit() else qty
        if isinstance(qty, float) and qty.is_integer():
            qty = int(qty)
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
            return err("quantidade inválida: use um número inteiro, 1 ou mais, em cada item")
        achado = by_ref[ref]
        if "local" in achado:
            r = achado["local"]
            if _preco_valido(r["sell_price_usd"]) is None:
                return _sem_preco(ref)
            mult = 1.0
            for rng, m in (r["seasonality"] or {}).items():
                a, b = rng.split("/")
                if it.get("date") and a <= it["date"] <= b:
                    mult = float(m)
            unit_sell = round(float(r["sell_price_usd"]) * mult, 2)
            unit_net = round(float(r["net_price_usd"]) * mult, 2)
            net_total += unit_net * qty
            lines.append({"catalog_item_id": str(r["id"]), "sku": r.get("sku"), "name": r["name"], "qty": qty, "date": it.get("date"),
                          "unit_sell_usd": unit_sell, "unit_net_usd": unit_net, "price_basis": r["price_basis"]})
        else:
            # item só no HTC OS: preço de venda em USD já com markup (como no search_catalog/get_item); custo não vem → net nulo
            item = achado["htc_os"]
            if _fora_de_temporada(item, it.get("date")):
                return err(f"item {ref} fora de temporada em {it.get('date')}: escolha outra data ou outro item")
            variante = it.get("variant_sku") or None
            achou_preco = _preco_htc_os(item, variante)
            if achou_preco is None:
                return err(f"variação {variante} não existe no item {ref}: use um sku de variants devolvido pelo search_catalog/get_item")
            preco, basis, rotulo = achou_preco
            unit = _preco_valido(preco)
            if unit is None:
                if not variante and any(_preco_valido(v.get("sell_price_usd")) for v in item.get("variants") or []):
                    return err(f"item {ref} tem preço por variação: passe variant_sku com o sku da variação escolhida")
                return _sem_preco(ref)
            unit_sell, net_conhecido = round(unit, 2), False
            lines.append({"catalog_item_id": None, "sku": item.get("sku") or ref, "variant_sku": variante,
                          "name": f"{item.get('name') or ref} — {rotulo}" if rotulo else (item.get("name") or ref),
                          "qty": qty, "date": it.get("date"), "unit_sell_usd": unit_sell, "unit_net_usd": None,
                          "price_basis": basis, "source": catalog.FONTE_HTC_OS})
        subtotal += unit_sell * qty

    disc = float(args.get("discount_pct") or 0)
    if not 0 <= disc <= 100:   # desconto negativo saía como 'sent' com total acima do subtotal
        return err("desconto inválido: use um percentual entre 0 e 100")
    autonomy = agency_config()["autonomy"]
    status, approved_by = "sent", "ai"
    if disc > float(autonomy["discount_max_pct_ceo_agent"]):
        status, approved_by = "draft", None
    elif disc > float(autonomy["discount_max_pct_autonomous"]):
        status, approved_by = "draft", None  # CEO-agente decide por regra (margem > 12%)

    total = round(subtotal * (1 - disc / 100), 2)
    # item do HTC OS não traz custo: margem desconhecida (nula), nunca estimada
    margin = round(total - net_total, 2) if net_conhecido else None
    margin_pct = (round(margin / total * 100, 2) if total else 0.0) if margin is not None else None
    mk = market(args["market_code"])
    cur = mk["currency"]
    rate = await fx(cur)
    total_local = round(total * rate, 2)
    valid_until = date.today() + timedelta(days=7)

    row = await db.fetchrow(
        """INSERT INTO quotes (lead_id, market_code, title, items, subtotal_usd, discount_pct, total_usd, total_local, local_currency,
                               margin_usd, margin_pct, valid_until, status, approved_by, proposal_request_id)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
           ON CONFLICT (proposal_request_id) WHERE proposal_request_id IS NOT NULL DO NOTHING RETURNING id""",
        args["lead_id"], args["market_code"], args.get("title") or "Sua viagem a Dubai", lines, round(subtotal, 2), disc,
        total, total_local, cur, margin, margin_pct, valid_until, status, approved_by, prid,
    )
    if row is None:  # outro worker criou a cotação desta solicitação no mesmo instante (restrição única)
        return await _quote_for_request(prid)  # type: ignore[arg-type]
    quote_id = str(row["id"])
    if status == "draft":
        await db.execute(
            """INSERT INTO decisions (kind, context, recommendation, requested_by, amount_usd, market_code)
               VALUES ('discount', $1, $2, 'ai:consultant', $3, $4)""",
            f"Cotação {quote_id} com desconto de {disc}% "
            + (f"(margem {margin_pct}%)" if margin_pct is not None else "(margem desconhecida: item do HTC OS sem custo)"),
            "Aprovar se margem >= 12% e lead com datas confirmadas", total, args["market_code"],
        )
    await db.execute("UPDATE leads SET stage = 'quoted' WHERE id = $1 AND stage IN ('new','qualifying','qualified')", args["lead_id"])
    return ok({"quote_id": quote_id, "status": status, "lines": lines, "subtotal_usd": round(subtotal, 2), "discount_pct": disc,
               "total_usd": total, "total_local": total_local, "currency": cur, "fx_rate": rate, "margin_pct": margin_pct,
               "valid_until": str(valid_until),
               "note": None if status == "sent" else "Desconto acima do limite autônomo: aguarde aprovação antes de enviar o valor."})


@tool("render_quote_pdf", "Gera o PDF da cotação (idioma do mercado, licença DET, política de cancelamento, preço total) e devolve a URL.", {"quote_id": str})
async def render_quote_pdf(args: dict[str, Any]) -> dict[str, Any]:
    q = await db.fetchrow("SELECT q.*, l.display_name FROM quotes q JOIN leads l ON l.id = q.lead_id WHERE q.id = $1", args["quote_id"])
    if not q:
        return err("cotação não encontrada")
    if q["status"] == "draft":
        return err("cotação aguardando aprovação de desconto")
    done = await db.fetchrow("SELECT url FROM quote_pdfs WHERE quote_id = $1 AND url IS NOT NULL", args["quote_id"])
    if done:
        return ok({"pdf_url": done["url"], "reused": True})
    me = uuid.uuid4().hex
    if not await db.fetchrow(PDF_CLAIM_SQL, args["quote_id"], me, float(PDF_CLAIM_STALE_S)):
        return err("o PDF desta cotação já está sendo gerado; não gere outro")
    from brain.tools.pdf import render_quote  # import tardio (weasyprint)
    try:
        url = await render_quote(q)
    except BaseException:  # falhou no meio: libera já a reivindicação para outra tentativa
        await db.execute("DELETE FROM quote_pdfs WHERE quote_id = $1 AND claimed_by = $2 AND url IS NULL", args["quote_id"], me)
        raise
    if not await db.fetchrow("UPDATE quote_pdfs SET url = $2, rendered_at = now() WHERE quote_id = $1 AND claimed_by = $3 RETURNING quote_id",
                             args["quote_id"], url, me):
        # a reivindicação venceu e outro worker assumiu: vale o registro dele (mesmo arquivo, quotes/<id>.pdf)
        other = await db.fetchrow("SELECT url FROM quote_pdfs WHERE quote_id = $1", args["quote_id"])
        return ok({"pdf_url": (other or {}).get("url") or url, "reused": True})
    await db.execute("UPDATE quotes SET pdf_url = $2, pdf_rendered_at = now() WHERE id = $1", args["quote_id"], url)
    return ok({"pdf_url": url})


@tool("accept_quote", "Marca a cotação como aceita e cria a reserva em 'confirming'. Retorna booking ref.", {"quote_id": str})
async def accept_quote(args: dict[str, Any]) -> dict[str, Any]:
    # "vencida" é decidida pelo relógio do banco: date.today() do processo pode estar em outro fuso e aceitar cotação vencida por algumas horas
    q = await db.fetchrow("SELECT *, (valid_until < current_date) AS vencida FROM quotes WHERE id = $1", args["quote_id"])
    if not q or q["status"] not in ("sent", "accepted"):
        return err("cotação inválida para aceite")
    # aceite repetido devolve a reserva que já existe (antes cada chamada criava outra reserva para a mesma cotação)
    ja = await db.fetchrow("SELECT id, ref FROM bookings WHERE quote_id = $1 ORDER BY created_at LIMIT 1", q["id"])
    if ja:
        return ok({"booking_id": str(ja["id"]), "ref": ja["ref"], "requires_ceo_review": False, "reused": True})
    if q["status"] == "sent" and q.get("valid_until") and q.get("vencida"):
        return err(f"cotação vencida em {q['valid_until']}: gere uma nova (build_quote)")
    # só um aceite passa daqui: quem perde a corrida devolve a reserva criada pelo outro
    if q["status"] == "sent" and not await db.fetchrow("UPDATE quotes SET status = 'accepted', accepted_at = now() WHERE id = $1 AND status = 'sent' RETURNING id", q["id"]):
        ja = await db.fetchrow("SELECT id, ref FROM bookings WHERE quote_id = $1 ORDER BY created_at LIMIT 1", q["id"])
        return ok({"booking_id": str(ja["id"]), "ref": ja["ref"], "requires_ceo_review": False, "reused": True}) if ja else err("cotação em aceite por outro atendimento: tente de novo")
    dates = [i["date"] for i in q["items"] if i.get("date")]
    start, end = (min(dates), max(dates)) if dates else (None, None)
    ref = f"DXB-{date.today().year}-{uuid.uuid4().hex[:6].upper()}"
    # item vindo só do HTC OS não tem custo (unit_net_usd nulo): custo e margem da reserva ficam nulos, nunca estimados
    nets = [i.get("unit_net_usd") for i in q["items"]]
    net = round(sum(float(n) * int(i["qty"]) for n, i in zip(nets, q["items"])), 2) if all(n is not None for n in nets) else None
    autonomy = agency_config()["autonomy"]
    row = await db.fetchrow(
        """INSERT INTO bookings (ref, lead_id, quote_id, market_code, travel_start, travel_end, items, total_usd, net_cost_usd, margin_usd, pii_purge_after)
           VALUES ($1,$2,$3,$4,$5::text::date,$6::text::date,$7,$8,$9,$10, ($6::text::date + $11::int))
           ON CONFLICT DO NOTHING RETURNING id, ref""",
        ref, q["lead_id"], q["id"], q["market_code"], start, end, q["items"], q["total_usd"], net,
        round(float(q["total_usd"]) - net, 2) if net is not None else None, get_settings().pii_retention_days_after_trip,
    )
    if row is None:  # outro aceite criou a reserva desta cotação no mesmo instante (índice único da migração 017)
        ja = await db.fetchrow("SELECT id, ref FROM bookings WHERE quote_id = $1 ORDER BY created_at LIMIT 1", q["id"])
        return ok({"booking_id": str(ja["id"]), "ref": ja["ref"], "requires_ceo_review": False, "reused": True}) if ja else err("não foi possível criar a reserva agora: tente de novo")
    await db.execute("UPDATE quotes SET status = 'accepted', accepted_at = now() WHERE id = $1", q["id"])
    await db.execute("UPDATE leads SET stage = 'won' WHERE id = $1", q["lead_id"])
    needs_ceo = float(q["total_usd"]) >= float(autonomy["booking_value_usd_requires_ceo"])
    if needs_ceo:
        await db.execute(
            """INSERT INTO decisions (kind, context, recommendation, requested_by, amount_usd, market_code)
               VALUES ('booking_high_value', $1, 'Revisar itens e fornecedor antes de confirmar', 'ai:consultant', $2, $3)""",
            f"Reserva {ref} acima do limite", q["total_usd"], q["market_code"],
        )
    return ok({"booking_id": str(row["id"]), "ref": row["ref"], "requires_ceo_review": needs_ceo})  # type: ignore[index]


def server():
    return create_sdk_mcp_server(SERVER, "1.0.0", [build_quote, render_quote_pdf, accept_quote])
