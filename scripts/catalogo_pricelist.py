"""Gera o catálogo da Huda (catalog_items do brain) a partir da Price List 2026 da HTC (repos/htc-os/pricelist/tsv-referencia).
Preço de venda = coluna "PRICE CF - USD" (cliente final). Custo = primeira coluna USD do fornecedor, quando houver;
sem custo, net = CF e markup 0. Saída: catalogo_pricelist.sql (upsert por sku; não apaga nada)."""
import csv, json, re, sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

BASE = Path(sys.argv[1] if len(sys.argv) > 1 else "../../repos/htc-os/pricelist/tsv-referencia")
CODE = re.compile(r"^[A-Z]{2,6}\d{3,6}$")
SHEETS = {  # arquivo: (kind, price_basis, rótulo)
    "03_3_AIRPORT_SERVICE.tsv": ("transfer", "flat", "Serviço de aeroporto"),
    "09_9_TOURS_ONLY_DRIVER.tsv": ("transfer", "per_vehicle", "Carro com motorista à disposição"),
    "10_10_TOURS_with_GUIDE.tsv": ("experience", "per_vehicle", "Tour privado com guia"),
    "11_11_TOURS_with_STAFF.tsv": ("experience", "per_vehicle", "Tour privado com staff"),
    "14_14_ATTRACTION.tsv": ("experience", "per_person", "Ingresso de atração"),
    "15_15_EXPERIENCES.tsv": ("experience", "per_person", "Experiência"),
    "16_16_DESERT_SAFARI.tsv": ("experience", "per_person", "Safári no deserto"),
    "17_17_DRIVER_PORTUG_SPEAKER.tsv": ("transfer", "per_vehicle", "Traslado com motorista que fala português"),
}


def num(v):
    v = (v or "").replace(",", "").replace("$", "").strip()
    try:
        return float(v)
    except ValueError:
        return None


def local(nome, secao):
    t = f"{nome} {secao}".upper()
    for chave, lugar in (("ABU DHABI", "Abu Dhabi"), ("AUH", "Abu Dhabi"), ("RAK", "Ras Al Khaimah"), ("RAS AL", "Ras Al Khaimah"),
                         ("FUJAIRAH", "Fujairah"), ("SHARJAH", "Sharjah"), ("HATTA", "Hatta")):
        if chave in t:
            return lugar
    return "Dubai"


def q(s):
    return "'" + str(s).replace("'", "''") + "'"


def _venda(net, mk):
    """Preço que o banco gera: round(net × (1 + markup/100), 2) em numeric (001_init.sql)."""
    return (Decimal(str(net)) * (1 + Decimal(str(mk)) / 100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def net_markup(preco, custo):
    """(net, markup) cuja recomposição no banco dá exatamente o preço CF. Com o markup arredondado a 2 casas a conta podia
    fechar 1 ou 2 centavos fora (custo 300, CF 1.000 → 999,99): ajusta o net em centavos e, se não fechar, net = CF e markup 0."""
    if not (custo and 0 < custo < preco and (preco / custo - 1) * 100 < 999):
        return preco, 0
    mk = round((preco / custo - 1) * 100, 2)
    if not mk:
        return preco, 0
    alvo, base = Decimal(str(preco)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), round(preco / (1 + mk / 100), 2)
    for d in (0, 0.01, -0.01, 0.02, -0.02):
        net = round(base + d, 2)
        if _venda(net, mk) == alvo:
            return net, mk
    return preco, 0


itens, sql = [], ["BEGIN;"]
for arq, (kind, basis, rotulo) in SHEETS.items():
    linhas = list(csv.reader(open(BASE / arq, encoding="utf-8"), delimiter="\t"))
    h0, h1 = linhas[0], linhas[1]
    cf = next(i for i, c in enumerate(h0) if "PRICE CF" in c.upper())
    sup = next((i for i, c in enumerate(h1) if c.strip().upper() == "SUPPLIER"), None)
    secao = ""
    for l in linhas[2:]:
        l = l + [""] * 40
        cod = l[0].strip()
        if not cod and l[1].strip():
            secao = l[1].strip()
            continue
        if not CODE.match(cod):
            continue
        preco = num(l[cf])
        if not preco or preco <= 0:
            continue
        custo = num(l[sup + 1]) if sup is not None else None
        net, mk = net_markup(preco, custo)  # garante sell_price = CF (centavos)
        nome = re.sub(r"\s*\(?\s*Double check.*$", "", re.sub(r"\s+", " ", l[1]), flags=re.I).strip()
        desc = re.sub(r"\s+", " ", " ".join(x for x in (l[2], l[3] if "DURATION" in h1[3].upper() else "") if x)).strip()
        texto = f"{rotulo}. {secao}. {desc}".strip()
        itens.append((cod, nome, preco))
        sql.append(
            "INSERT INTO catalog_items (sku, kind, name, description, location, net_price_usd, markup_pct, price_basis, availability_note, active) VALUES ("
            f"{q(cod)}, {q(kind)}, {q(nome)}, {q(json.dumps({'pt': texto, 'en': texto}, ensure_ascii=False))}::jsonb, {q(local(nome, secao))}, "
            f"{net}, {mk}, {q(basis)}, {q('Price List HTC 2026, preço cliente final (CF) em USD; confirmar disponibilidade com a equipe')}, true) "
            "ON CONFLICT (sku) DO UPDATE SET kind=EXCLUDED.kind, name=EXCLUDED.name, description=EXCLUDED.description, location=EXCLUDED.location, "
            "net_price_usd=EXCLUDED.net_price_usd, markup_pct=EXCLUDED.markup_pct, price_basis=EXCLUDED.price_basis, "
            "availability_note=EXCLUDED.availability_note, active=true, updated_at=now();")
sql.append("COMMIT;")
Path("catalogo_pricelist.sql").write_text("\n".join(sql), encoding="utf-8")
print(len(itens), "itens")
for i in itens[:5] + [x for x in itens if "ABU" in x[1].upper()][:6]:
    print(i)
