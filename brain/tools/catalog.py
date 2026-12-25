"""Catálogo: a ÚNICA fonte de preço e disponibilidade que um agente pode citar.

search_catalog e get_item consultam primeiro o catálogo do HTC OS (fonte única, integrations/htc_os.py); HTC OS desligado,
com erro ou sem resultado → catalog_items local (reserva). Cada item leva "source": "htc_os" | "local_fallback".
Do HTC OS só passam os campos de venda (_do_htc_os, lista fechada): nunca custo, net_price nem fornecedor.
Com pax (ou adults + children), as variants de cada item vêm ordenadas pelo tamanho do grupo (_variantes_por_grupo).
trip_options lê os roteiros-modelo do HTC OS (_opcao, lista fechada de campos; limit padrão 3, máx 6;
até 2 highlights por item, sem campos nulos); profile normalizado por _perfil_modelo (casal, familia, incentivo, luxo,
outro; senão sem filtro) e, se a consulta com profile falhar, nova tentativa sem ele; sem HTC OS → {"available": false}.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from brain.core import db
from brain.integrations import htc_os
from brain.tools import create_sdk_mcp_server, ok, tool

SERVER = "catalog"
IDIOMAS_TITULO = ("pt", "en", "es", "ar")
FONTE_HTC_OS = "htc_os"
FONTE_LOCAL = "local_fallback"


def _idioma(args: dict[str, Any]) -> str:
    lang = str(args.get("language") or "").split("-")[0].strip().lower()
    return lang if lang in IDIOMAS_TITULO else "en"


# kind da Huda → type do HTC OS (aeroporto, transfer, hotel, tour, atracao, extra, restaurante, seguro, taxa).
# None = sem filtro (o HTC OS não tem esse tipo, a busca por texto e significado decide).
KIND_HTC_OS: dict[str, str | None] = {
    "hotel": "hotel", "transfer": "transfer", "insurance": "seguro", "experience": None, "package": None,
    "visa": None, "esim": None, "tour": "tour", "atracao": "atracao", "attraction": "atracao", "extra": "extra",
    "restaurante": "restaurante", "restaurant": "restaurante", "aeroporto": "aeroporto", "airport": "aeroporto",
}


def _kind_htc_os(kind: Any) -> str | None:
    k = str(kind or "").strip().lower()
    return KIND_HTC_OS.get(k) if k else None


# temporada do item no HTC OS: só entram quando vêm
CAMPOS_TEMPORADA = ("season_from", "season_to", "event_date")


def _do_htc_os(item: dict[str, Any], lang: str) -> dict[str, Any]:
    """Item do HTC OS (server/hub.js catalogForClient) na forma que o agente já recebe do catalog_items.
    Lista fechada de campos: nada de custo nem fornecedor (o HTC OS também não manda)."""
    titulos = [item.get(f"title_{lang}"), item.get("title_en"), *(item.get(f"title_{x}") for x in IDIOMAS_TITULO)]
    descs = [item.get(f"desc_{lang}"), item.get("desc_en"), item.get("desc_pt"), item.get("description")]
    variantes = [
        {"sku": v.get("code"), "label": v.get("label"), "capacity": v.get("capacity"),
         "sell_price_usd": v.get("price_usd"), "price_basis": v.get("pricing"), "duration_hours": v.get("duration_h")}
        for v in (item.get("variants") or []) if isinstance(v, dict)
    ]
    return {
        "sku": item.get("code"), "kind": item.get("type"), "name": next((t for t in titulos if t), None),
        "description": next((d for d in descs if d), None), "location": item.get("emirate"),
        "duration": item.get("duration_h", item.get("duration")),
        "capacity": item.get("capacity"), "sell_price_usd": item.get("price_usd"),
        "price_basis": item.get("pricing", item.get("unit")), "star_rating": item.get("stars"),
        "room": item.get("room_type", item.get("room")), "board": item.get("board"),
        "photo": item.get("image", item.get("photo")), "variants": variantes,
        "source": FONTE_HTC_OS,
        **{k: item[k] for k in CAMPOS_TEMPORADA if item.get(k) is not None},
    }


# ── variação pelo tamanho do grupo ──
# Teste real: casal (2) recebeu Abu Dhabi na variação "Mini Bus até 35 pessoas". Com pax conhecido (pax, ou adults +
# children), as variants vêm ordenadas: primeiro as que comportam o grupo, da menor capacidade para a maior (a 1ª leva
# recommended=true); depois as sem capacidade conhecida; depois as "para grupos" (capacidade muito acima do pax);
# por último as pequenas demais. Sem pax: variants intactas.
_RX_CAPACIDADE = (
    re.compile(r"\b(?:ate|up to|upto|max(?:imo|imum)?\.?|hasta|until)\s*(\d{1,3})\b"),
    re.compile(r"\b(\d{1,3})\s*(?:pessoas|pessoa|pax|people|persons|person|guests|passengers|personas|lugares|assentos|seats|seater)\b"),
    re.compile(r"\b(\d{1,3})\s*-\s*seater\b"),
)
# veículo sem número no nome (capacidade conservadora de passageiros)
_CAPACIDADE_VEICULO = (("sedan", 3), ("saloon", 3), ("suv", 6))


def _capacidade(variante: dict[str, Any]) -> int | None:
    """Capacidade da variação: campo capacity numérico do HTC OS; senão do rótulo/descrição ("até 35 pessoas",
    "up to 7 pax", "12 seats", "7-seater", "Sedan", "SUV"). Desconhecida → None."""
    cap = variante.get("capacity")
    if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap > 0:
        return int(cap)
    if isinstance(cap, str) and cap.strip().isdigit() and int(cap) > 0:
        return int(cap)
    texto = _sem_acento(" ".join(str(variante.get(k) or "") for k in ("label", "name", "description")))
    for rx in _RX_CAPACIDADE:
        m = rx.search(texto)
        if m and int(m.group(1)) > 0:
            return int(m.group(1))
    palavras = set(re.findall(r"\w+", texto))
    return next((n for termo, n in _CAPACIDADE_VEICULO if termo in palavras), None)


def _int_pos(valor: Any) -> int:
    try:
        n = int(valor or 0)
    except (TypeError, ValueError):
        return 0
    return max(n, 0)


def _pax(args: dict[str, Any]) -> int | None:
    """Pessoas do grupo: pax ou adults + children (da conversa ou da ficha da viagem). Desconhecido → None."""
    n = _int_pos(args.get("pax")) or (_int_pos(args.get("adults")) + _int_pos(args.get("children")))
    return n or None


def _grande_demais(cap: int, pax: int) -> bool:
    """Variação "para grupos": bem maior que o grupo (casal num Mini Bus 35; SUV de 6 para 2 ainda serve)."""
    return cap > 3 * pax and cap - pax >= 8


def _variantes_por_grupo(variantes: list[dict[str, Any]], pax: int | None) -> list[dict[str, Any]]:
    if not pax or not variantes:
        return variantes
    cabem, sem_cap, grupos, pequenas = [], [], [], []
    for v in variantes:
        cap = _capacidade(v)
        if cap is None:
            sem_cap.append(v); continue
        v = {**v, "capacity": cap, "fits_group": cap >= pax}
        if cap < pax:
            pequenas.append(v)
        elif _grande_demais(cap, pax):
            grupos.append({**v, "note": "para grupos"})
        else:
            cabem.append(v)
    cabem.sort(key=lambda v: v["capacity"])
    grupos.sort(key=lambda v: v["capacity"])
    pequenas.sort(key=lambda v: -v["capacity"])
    if cabem:
        cabem[0] = {**cabem[0], "recommended": True}
    elif not sem_cap and grupos:
        grupos[0] = {**grupos[0], "recommended": True}   # só há variação grande: a menor delas
    return cabem + sem_cap + grupos + pequenas


def _com_grupo(item: dict[str, Any], pax: int | None) -> dict[str, Any]:
    if not pax or not item.get("variants"):
        return item
    return {**item, "variants": _variantes_por_grupo(item["variants"], pax), "group_pax": pax}


async def _buscar_htc_os(args: dict[str, Any]) -> list[dict[str, Any]]:
    itens = await htc_os.catalogo_buscar(args.get("query") or "", type=_kind_htc_os(args.get("kind")),
                                         emirate=args.get("emirate") or None, limit=int(args.get("limit") or 8),
                                         date=str(args.get("travel_date") or "").strip() or None)
    lang = _idioma(args)
    pax = _pax(args)
    out = [_com_grupo(_do_htc_os(i, lang), pax) for i in itens or []]
    if args.get("max_price_usd"):
        teto = float(args["max_price_usd"])
        out = [i for i in out if i["sell_price_usd"] is not None and float(i["sell_price_usd"]) <= teto]
    return out


@tool("search_catalog", "Busca produtos ativos por tipo (hotel, transfer, tour, atracao, restaurante, aeroporto, extra, insurance; experience/package/visa/esim buscam só pelo texto), texto, emirado, adequação (family, honeymoon, luxury, budget, halal, vegetarian) e mercado. Preços já com markup em USD. language (pt/en/es/ar) = idioma do cliente para o nome do item. travel_date (YYYY-MM-DD, opcional) = data da atividade: item fora de temporada nessa data não volta. pax (ou adults + children) = pessoas do grupo, quando souber: variants vêm ordenadas pela menor que comporta o grupo (recommended=true), as grandes demais no fim com note \"para grupos\".", {"kind": str, "query": str, "emirate": str, "suitable_for": str, "market_code": str, "max_price_usd": float, "limit": int, "language": str, "travel_date": str, "pax": int, "adults": int, "children": int})
async def search_catalog(args: dict[str, Any]) -> dict[str, Any]:
    if htc_os.enabled():
        itens = await _buscar_htc_os(args)
        if itens:
            return ok(itens)
    conds, params = ["c.active"], []
    if args.get("kind"):
        params.append(args["kind"]); conds.append(f"c.kind = ${len(params)}")
    if args.get("query"):
        params.append(f"%{args['query']}%"); conds.append(f"(c.name ILIKE ${len(params)} OR c.location ILIKE ${len(params)})")
    if args.get("suitable_for"):
        params.append(args["suitable_for"]); conds.append(f"${len(params)} = ANY(c.suitable_for)")
    if args.get("market_code"):
        params.append(args["market_code"]); conds.append(f"(c.markets = '{{}}' OR ${len(params)} = ANY(c.markets))")
    if args.get("max_price_usd"):
        params.append(float(args["max_price_usd"])); conds.append(f"c.sell_price_usd <= ${len(params)}")
    params.append(int(args.get("limit") or 12))
    rows = await db.fetch(
        f"""SELECT c.id, c.sku, c.kind, c.name, c.description, c.location, c.duration_hours, c.nights, c.star_rating,
                   c.sell_price_usd, c.price_basis, c.seasonality, c.availability_note, c.suitable_for, c.cancellation_hours,
                   s.name AS supplier, s.det_license
            FROM catalog_items c LEFT JOIN suppliers s ON s.id = c.supplier_id
            WHERE {' AND '.join(conds)} ORDER BY c.kind, c.sell_price_usd LIMIT ${len(params)}""",
        *params,
    )
    return ok([{**r, "source": FONTE_LOCAL} for r in rows])


@tool("get_item", "Detalhe completo de um item do catálogo pelo id ou sku (sku = code do catálogo HTC OS). language (pt/en/es/ar) = idioma do cliente para o nome. pax (ou adults + children) = pessoas do grupo: variants ordenadas como no search_catalog.", {"id": str, "sku": str, "language": str, "pax": int, "adults": int, "children": int})
async def get_item(args: dict[str, Any]) -> dict[str, Any]:
    if htc_os.enabled() and (args.get("sku") or args.get("id")):
        item = await htc_os.catalogo_item(args.get("sku") or args.get("id"))
        if item:
            return ok(_com_grupo(_do_htc_os(item, _idioma(args)), _pax(args)))
    if args.get("id"):
        row = await db.fetchrow("SELECT * FROM catalog_items WHERE id = $1", args["id"])
    else:
        row = await db.fetchrow("SELECT * FROM catalog_items WHERE sku = $1", args.get("sku"))
    return ok({**row, "source": FONTE_LOCAL} if row else {"found": False, "source": FONTE_LOCAL})


# roteiros-modelo do HTC OS (GET /api/hub/trip-options): lista fechada de campos, o resto é descartado
CAMPOS_OPCAO = ("id", "name", "profile", "profile_en", "nights", "pax_hint", "description", "cities", "estimate_usd",
                "estimate_basis", "days")
CAMPOS_DIA = ("day", "items")
CAMPOS_ITEM_DIA = ("code", "type", "title", "emirate", "start", "end", "duration_h", "price_usd", "pricing", "highlights")
# retorno enxuto (teste real: ~230 mil tokens de entrada por resposta): poucas opções, até 2 highlights por item, sem nulos
LIMITE_OPCOES_PADRAO = 3
LIMITE_OPCOES_MAX = 6
MAX_HIGHLIGHTS = 2


def _item_dia(i: dict[str, Any]) -> dict[str, Any]:
    out = {k: i.get(k) for k in CAMPOS_ITEM_DIA if i.get(k) is not None}
    if isinstance(out.get("highlights"), list):
        out["highlights"] = out["highlights"][:MAX_HIGHLIGHTS]
    return out


def _opcao(o: dict[str, Any]) -> dict[str, Any]:
    out = {k: o.get(k) for k in CAMPOS_OPCAO if k != "days"}
    dias = []
    for d in o.get("days") or []:
        if not isinstance(d, dict):
            continue
        itens = [_item_dia(i) for i in (d.get("items") or []) if isinstance(i, dict)]
        dias.append({"day": d.get("day"), "items": itens})
    out["days"] = dias
    return out


def _limite(valor: Any) -> int:
    try:
        n = int(valor or 0)
    except (TypeError, ValueError):
        n = 0
    return min(n, LIMITE_OPCOES_MAX) if n > 0 else LIMITE_OPCOES_PADRAO


# perfis aceitos pelo HTC OS em /api/hub/trip-options (outro valor = HTTP 400); texto livre do modelo é normalizado
PERFIS_HTC_OS = ("casal", "familia", "incentivo", "luxo", "outro")
_PERFIL_TERMOS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("casal", ("casal", "lua de mel", "honeymoon", "luna de miel", "aniversario", "anniversary", "couple", "pareja",
               "زوج", "زوجين", "medovyi", "медовый", "пара")),
    ("familia", ("familia", "family", "kids", "crianca", "criancas", "children", "ninos", "hijos", "عائلة", "أطفال",
                 "семья", "дети")),
    ("incentivo", ("incentivo", "incentive", "corporate", "corporativo", "empresa", "mice", "grupo empresa")),
    ("luxo", ("luxo", "luxury", "lujo", "vip", "iconico", "iconic")),
)


def _sem_acento(texto: Any) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", str(texto or "")) if unicodedata.category(c) != "Mn").lower().strip()


def _perfil_modelo(texto: Any) -> str | None:
    """Texto livre do modelo ("honeymoon", "family", "casal aniversário") → perfil aceito pelo HTC OS ou None (sem filtro)."""
    t = _sem_acento(texto)
    if not t:
        return None
    if t in PERFIS_HTC_OS:
        return t
    palavras = set(re.findall(r"\w+", t))
    for perfil, termos in _PERFIL_TERMOS:
        termos_norm = (_sem_acento(x) for x in termos)        # أطفال e медовый também perdem o diacrítico
        if any((termo in t) if " " in termo else (termo in palavras) for termo in termos_norm):
            return perfil
    return None


@tool("trip_options", "Roteiros-modelo da High Class (Dubai e Abu Dhabi) com dia a dia, itens reais do catálogo, preço por item e estimativa total; leia antes de propor um roteiro e adapte ao cliente. profile = casal, familia, incentivo, luxo ou outro (texto livre é normalizado para um desses; sem correspondência = sem filtro). limit = nº de roteiros (padrão 3, máx 6); cada item traz no máximo 2 highlights e só os campos preenchidos.", {"profile": str, "nights": int, "language": str, "limit": int})
async def trip_options(args: dict[str, Any]) -> dict[str, Any]:
    try:
        noites = int(args.get("nights") or 0) or None
    except (TypeError, ValueError):
        noites = None
    limite = _limite(args.get("limit"))
    lang = str(args.get("language") or "").split("-")[0].strip().lower() or None
    perfil = _perfil_modelo(args.get("profile"))
    dados = await htc_os.opcoes_viagem(profile=perfil, nights=noites, lang=lang, limit=limite)
    if dados is None and perfil:                   # com perfil falhou: tenta sem filtro antes de dizer indisponível
        dados = await htc_os.opcoes_viagem(profile=None, nights=noites, lang=lang, limit=limite)
    if dados is None:
        return ok({"available": False})
    opcoes = [_opcao(o) for o in dados.get("options") or [] if isinstance(o, dict)][:limite]
    total = dados.get("total")
    return ok({"available": True, "total": total if isinstance(total, int) else len(opcoes), "options": opcoes})


@tool("seasonal_price", "Preço de venda de um item para uma data (aplica multiplicadores de temporada). Retorna USD.", {"id": str, "date": str})
async def seasonal_price(args: dict[str, Any]) -> dict[str, Any]:
    row = await db.fetchrow("SELECT sell_price_usd, seasonality FROM catalog_items WHERE id = $1", args["id"])
    if not row:
        return ok({"found": False})
    price = float(row["sell_price_usd"])
    mult = 1.0
    for rng, m in (row["seasonality"] or {}).items():
        a, b = rng.split("/")
        if a <= args["date"] <= b:
            mult = float(m)
    return ok({"date": args["date"], "price_usd": round(price * mult, 2), "multiplier": mult})


@tool("low_occupancy_hotels", "Hotéis marcados pelo agente de Fornecedores como ocupação baixa (< 60%) esta semana — candidatos a upgrade grátis.", {"limit": int})
async def low_occupancy_hotels(args: dict[str, Any]) -> dict[str, Any]:
    rows = await db.fetch(
        """SELECT id, name, star_rating, location, sell_price_usd, availability_note FROM catalog_items
           WHERE active AND kind = 'hotel' AND availability_note ILIKE '%low_occupancy%' LIMIT $1""",
        int(args.get("limit") or 10),
    )
    return ok(rows)


def server():
    return create_sdk_mcp_server(SERVER, "1.0.0", [search_catalog, get_item, trip_options, seasonal_price, low_occupancy_hotels])
