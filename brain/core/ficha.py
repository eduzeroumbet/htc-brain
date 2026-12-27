"""Ficha da viagem estruturada (leads.trip_sheet, migração 020): idade por criança, datas de chegada/saída → noites, último
total enviado ao cliente. Calculada pelo código, não depende do modelo reescrever a linha "Ficha:" das notes.

Teste real de 27/12/2026: a Huda pediu a idade das crianças 4 vezes, sugeriu "uma semana" com 10 noites já combinadas e
deu três totais diferentes para a mesma família. Aqui:
- `mesclar_mensagem(sheet, texto, hoje)` lê da mensagem do cliente as datas da viagem (dd/mm[/aaaa] a dd/mm[/aaaa]), datas
  de nascimento (viram idade na data da viagem: 05/05/2012 → 14 anos em 29/12/2026) e idades ("8 e 12 anos"), sem LLM;
- `aplicar(sheet, children=, arrival=, departure=)` é o que a ferramenta update_lead grava;
- `criancas(sheet, pax_children, notas_idades)` diz quem já tem idade e quem falta (a pergunta sai só por quem falta);
- `registrar_total(sheet, total, base)` guarda o último total enviado para comparar com o próximo.
Só biblioteca padrão.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any

MAX_CRIANCAS = 12
IDADE_MAX_CRIANCA = 17
NOME_MAX = 40

# ───────────────────────── leitura e escrita ─────────────────────────


def ler(lead: dict[str, Any] | None) -> dict[str, Any]:
    """leads.trip_sheet como dict (jsonb chega como dict; texto JSON também é aceito). Ausente ou inválido → {}."""
    raw = (lead or {}).get("trip_sheet")
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            return dict(v) if isinstance(v, dict) else {}
        except ValueError:
            return {}
    return {}


async def salvar(lead_id: str, sheet: dict[str, Any]) -> None:
    """Grava a ficha; com chegada e saída, travel_dates acompanha (daterange fechado) e, sem pax_children, o número de
    crianças com idade conhecida."""
    from brain.core import db
    a, b = data_iso(sheet.get("arrival")), data_iso(sheet.get("departure"))
    n_criancas = len(sheet.get("children") or []) or None
    await db.execute(
        """UPDATE leads SET trip_sheet = $2::jsonb,
                  travel_dates = CASE WHEN $3::date IS NOT NULL AND $4::date IS NOT NULL THEN daterange($3::date, $4::date, '[]')
                                      ELSE travel_dates END,
                  pax_children = COALESCE(pax_children, $5::smallint),
                  updated_at = now()
           WHERE id = $1""",
        lead_id, sheet, a, b, n_criancas)   # dict: o codec jsonb do pool (db._init_conn) serializa


# ───────────────────────── datas ─────────────────────────

# dd/mm[/aaaa] · dd.mm.aaaa e dd-mm-aaaa (com ano: "3.5 horas" não é data) · aaaa-mm-dd
_DATA_RX = re.compile(r"(?<![\d/.,-])(\d{1,2})(?:/(\d{1,2})(?:/(\d{2,4}))?|[.-](\d{1,2})[.-](\d{2,4}))(?![\d/]|[.,]\d)"
                      r"|(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")


def data_iso(valor: Any) -> date | None:
    """'2026-12-29', '29/12/2026', date → date. Inválido → None."""
    if isinstance(valor, date):
        return valor
    t = str(valor or "").strip()
    if not t:
        return None
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2}).*", t)
    try:
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", t)
        if m:
            ano = int(m.group(3))
            return date(ano + 2000 if ano < 100 else ano, int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None
    return None


def _datas_no_texto(texto: str, hoje: date) -> list[tuple[date, bool]]:
    """Datas na ordem em que aparecem: (data, tinha_ano). dd/mm sem ano → próxima ocorrência a partir de hoje."""
    out: list[tuple[date, bool]] = []
    for m in _DATA_RX.finditer(texto or ""):
        try:
            if m.group(6):
                out.append((date(int(m.group(6)), int(m.group(7)), int(m.group(8))), True))
                continue
            d = int(m.group(1))
            mes, ano = (int(m.group(2)), m.group(3)) if m.group(2) else (int(m.group(4)), m.group(5))
            if ano:
                a = int(ano)
                out.append((date(a + 2000 if a < 100 else a, mes, d), True))
            else:
                cand = date(hoje.year, mes, d)
                if cand < hoje - timedelta(days=2):
                    cand = date(hoje.year + 1, mes, d)
                out.append((cand, False))
        except ValueError:
            continue
    return out


def datas_viagem(texto: str, hoje: date) -> tuple[date, date] | None:
    """Chegada e saída numa mensagem ("chegamos 29/12 e voltamos 08/01", "de 29/12/2026 a 08/01/2027"): as duas primeiras
    datas plausíveis de viagem (de hoje até 2 anos), saída depois da chegada (dd/mm sem ano vira o ano seguinte)."""
    datas = [(d, com_ano) for d, com_ano in _datas_no_texto(texto, hoje)
             if hoje - timedelta(days=2) <= d <= hoje + timedelta(days=730)]
    if len(datas) < 2:
        return None
    (a, _), (b, b_ano) = datas[0], datas[1]
    if b <= a and not b_ano:
        try:
            b = date(b.year + 1, b.month, b.day)
        except ValueError:
            return None
    if b <= a or (b - a).days > 120:
        return None
    return a, b


def nascimentos(texto: str, hoje: date) -> list[date]:
    """Datas com ano, no passado e de quem ainda é menor (até 17 anos): datas de nascimento das crianças."""
    out = []
    for d, com_ano in _datas_no_texto(texto, hoje):
        if com_ano and d < hoje - timedelta(days=60) and idade_em(d, hoje) <= IDADE_MAX_CRIANCA:
            out.append(d)
    return out


def idade_em(nascimento: date, referencia: date) -> int:
    return referencia.year - nascimento.year - ((referencia.month, referencia.day) < (nascimento.month, nascimento.day))


def noites(sheet: dict[str, Any]) -> int | None:
    a, b = data_iso(sheet.get("arrival")), data_iso(sheet.get("departure"))
    if a and b and b > a:
        return (b - a).days
    n = sheet.get("nights")
    return int(n) if isinstance(n, int) or (isinstance(n, str) and n.isdigit()) else None


def referencia_idade(sheet: dict[str, Any], hoje: date) -> date:
    """Idade conta na data da viagem (chegada); sem chegada, hoje."""
    return data_iso(sheet.get("arrival")) or hoje


# ───────────────────────── crianças ─────────────────────────

_TERMOS_CRIANCA = re.compile(
    r"(crian[cç]a|filh[oa]s?|menin[oa]s?|beb[eê]|kids?|child(ren)?|son|daughter|boy|girl|baby|niñ[oa]s?|hij[oa]s?|"
    r"idade|idades|ages?|edad(es)?|anos|years? old|años|أطفال|طفل|дет|ребен)", re.I)
_LISTA_IDADES_RX = re.compile(
    r"(?<![\d/])((?:\d{1,2}\s*(?:,|e|and|y|&|/)\s*)*\d{1,2})\s*(?:anos|ano|years?(?:\s*old)?|yrs?|y/?o|años|año|سنوات|سنة|лет|года?)\b",
    re.I)


def idades_no_texto(texto: str) -> list[int]:
    """"8 e 12 anos", "tem 5 anos", "ages 4, 9 and 11 years" → [8, 12] … (só idades de criança: 0 a 17)."""
    out: list[int] = []
    for m in _LISTA_IDADES_RX.finditer(texto or ""):
        for n in re.findall(r"\d{1,2}", m.group(1)):
            if 0 <= int(n) <= IDADE_MAX_CRIANCA:
                out.append(int(n))
    return out


# resposta só com números ("8 e 12", "5, 9", "7") logo depois de a Huda perguntar as idades
_SO_IDADES_RX = re.compile(r"\s*\d{1,2}(?:\s*(?:,|e|and|y|&|/)\s*\d{1,2})*\s*[.!]?\s*", re.I)


def idades_soltas(texto: str) -> list[int]:
    """A mensagem inteira é uma lista de números ("8 e 12") → idades (0 a 17); senão []. Só vale como resposta à pergunta
    das idades (mesclar_mensagem com perguntou_idade)."""
    if not _SO_IDADES_RX.fullmatch(texto or ""):
        return []
    nums = [int(n) for n in re.findall(r"\d{1,2}", texto)]
    return nums if all(n <= IDADE_MAX_CRIANCA for n in nums) else []


def fala_de_criancas(texto: str) -> bool:
    return bool(_TERMOS_CRIANCA.search(texto or ""))


def _crianca(item: Any, ref: date) -> dict[str, Any] | None:
    """Entrada de criança vinda da ferramenta ou do texto → {name?, age?, birth_date?}."""
    if isinstance(item, (int, float)) and 0 <= int(item) <= IDADE_MAX_CRIANCA:
        return {"age": int(item)}
    if isinstance(item, str):
        t = item.strip()
        if t.isdigit() and int(t) <= IDADE_MAX_CRIANCA:
            return {"age": int(t)}
        nasc = data_iso(t)
        return {"birth_date": nasc.isoformat(), "age": idade_em(nasc, ref)} if nasc else ({"name": t[:NOME_MAX]} if t else None)
    if not isinstance(item, dict):
        return None
    out: dict[str, Any] = {}
    nome = str(item.get("name") or item.get("nome") or "").strip()
    if nome:
        out["name"] = nome[:NOME_MAX]
    nasc = data_iso(item.get("birth_date") or item.get("nascimento") or item.get("data_nascimento"))
    if nasc:
        out["birth_date"] = nasc.isoformat()
        out["age"] = idade_em(nasc, ref)
    else:
        idade = item.get("age", item.get("idade"))
        try:
            if idade is not None and str(idade).strip() != "" and 0 <= int(idade) <= IDADE_MAX_CRIANCA:
                out["age"] = int(idade)
        except (TypeError, ValueError):
            pass
    return out or None


def normalizar_criancas(valor: Any, ref: date) -> list[dict[str, Any]]:
    """Lista da ferramenta (dicts, números, datas) ou texto "8, 12" → lista de crianças."""
    if isinstance(valor, str):
        partes = [p for p in re.split(r"\s*(?:,|;|\be\b|\band\b|\by\b)\s*", valor) if p.strip()]
        valor = partes
    if not isinstance(valor, list):
        return []
    return [c for c in (_crianca(i, ref) for i in valor[:MAX_CRIANCAS]) if c]


def _recalcular_idades(sheet: dict[str, Any], hoje: date) -> None:
    ref = referencia_idade(sheet, hoje)
    for c in sheet.get("children") or []:
        nasc = data_iso(c.get("birth_date"))
        if nasc:
            c["age"] = idade_em(nasc, ref)


def aplicar(sheet: dict[str, Any], hoje: date, *, children: Any = None, arrival: Any = None, departure: Any = None) -> dict[str, Any]:
    """Atualização vinda da ferramenta update_lead: chegada/saída (noites na hora) e crianças (lista nova substitui a
    antiga quando traz pelo menos o mesmo número de crianças; menor, completa as que faltam idade)."""
    s = dict(sheet)
    a, b = data_iso(arrival), data_iso(departure)
    if a:
        s["arrival"] = a.isoformat()
    if b:
        s["departure"] = b.isoformat()
    n = noites(s)
    if n:
        s["nights"] = n
    if children is not None:
        novas = normalizar_criancas(children, referencia_idade(s, hoje))
        atuais = list(s.get("children") or [])
        if len(novas) >= len(atuais):
            s["children"] = novas
        else:
            s["children"] = _completar(atuais, [c.get("age") for c in novas if c.get("age") is not None])
    _recalcular_idades(s, hoje)
    return s


def _completar(atuais: list[dict[str, Any]], idades: list[int], total: int | None = None) -> list[dict[str, Any]]:
    """Idades novas que ainda não estão na ficha: preenchem quem está sem idade e, se sobrar, viram crianças novas
    (até `total`, quando se sabe quantas crianças são)."""
    criancas = [dict(c) for c in atuais]
    conhecidas = [c.get("age") for c in criancas if c.get("age") is not None]
    for idade in idades:
        if idade in conhecidas:
            conhecidas.remove(idade)        # já estava: a mesma idade repetida não vira outra criança
            continue
        vaga = next((c for c in criancas if c.get("age") is None), None)
        if vaga is not None:
            vaga["age"] = idade
        elif total is None or len(criancas) < total:
            criancas.append({"age": idade})
    return criancas[:MAX_CRIANCAS]


def mesclar_mensagem(sheet: dict[str, Any], texto: str, hoje: date, pax_children: int | None = None,
                     perguntou_idade: bool = False) -> tuple[dict[str, Any], bool]:
    """Lê a mensagem do cliente (sem LLM) e atualiza a ficha: datas da viagem, nascimentos e idades. Idades só contam se
    a mensagem fala de criança ou se a Huda acabou de perguntar as idades ("eu tenho 40 anos" não vira criança).
    Devolve (ficha, mudou)."""
    s = dict(sheet)
    antes = json.dumps(s, sort_keys=True, default=str)
    dv = datas_viagem(texto, hoje)
    if dv:
        s["arrival"], s["departure"] = dv[0].isoformat(), dv[1].isoformat()
        s["nights"] = (dv[1] - dv[0]).days
    if fala_de_criancas(texto) or perguntou_idade:
        ref = referencia_idade(s, hoje)
        nascs = nascimentos(texto, hoje)
        criancas = list(s.get("children") or [])
        for nasc in nascs:
            if any(c.get("birth_date") == nasc.isoformat() for c in criancas):
                continue
            vaga = next((c for c in criancas if c.get("age") is None and not c.get("birth_date")), None)
            nova = {"birth_date": nasc.isoformat(), "age": idade_em(nasc, ref)}
            if vaga is not None:
                vaga.update(nova)
            else:
                criancas.append(nova)
        # idade escrita ao lado de uma data de nascimento ("05/05/2012, 14 anos") não conta duas vezes
        texto_sem_datas = _DATA_RX.sub(" ", texto or "") if nascs else texto
        idades = idades_no_texto(texto_sem_datas) or (idades_soltas(texto_sem_datas) if perguntou_idade else [])
        if idades:
            criancas = _completar(criancas, idades, pax_children if pax_children and pax_children >= len(criancas) else None)
        if criancas:
            s["children"] = criancas
    _recalcular_idades(s, hoje)
    return s, json.dumps(s, sort_keys=True, default=str) != antes


def _idades_das_notas(notas_idades: str | None) -> list[int]:
    return [int(n) for n in re.findall(r"\d{1,2}", notas_idades or "") if int(n) <= IDADE_MAX_CRIANCA]


def criancas(sheet: dict[str, Any], pax_children: int | None, notas_idades: str | None = None) -> dict[str, Any]:
    """{"total": nº de crianças, "conhecidas": [descrições], "faltam": nº sem idade, "quem_falta": [descrições]}.
    Total = pax_children da ficha (ou quantas crianças a ficha tem). Sem ficha estruturada, usa "idades=" das notes."""
    lista = list(sheet.get("children") or [])
    if not lista and notas_idades:
        lista = [{"age": i} for i in _idades_das_notas(notas_idades)]
    total = max(int(pax_children or 0), len(lista))
    conhecidas, quem_falta = [], []
    for i, c in enumerate(lista, 1):
        nome = c.get("name")
        if c.get("age") is not None:
            extra = f" (nasc. {data_iso(c['birth_date']):%d/%m/%Y})" if data_iso(c.get("birth_date")) else ""
            conhecidas.append(f"{nome + ' ' if nome else ''}{c['age']} anos{extra}")
        else:
            quem_falta.append(nome or f"{i}ª criança")
    for i in range(len(lista) + 1, total + 1):
        quem_falta.append(f"{i}ª criança")
    return {"total": total, "conhecidas": conhecidas, "faltam": len(quem_falta), "quem_falta": quem_falta}


# ───────────────────────── último total enviado ─────────────────────────

def registrar_total(sheet: dict[str, Any], total_usd: float, adultos: int | None, criancas_n: int | None,
                    noites_n: int | None, quando: date) -> dict[str, Any]:
    s = dict(sheet)
    s["last_total_usd"] = round(float(total_usd), 2)
    s["last_total_basis"] = {"adults": adultos, "children": criancas_n, "nights": noites_n}
    s["last_total_at"] = quando.isoformat()
    return s
