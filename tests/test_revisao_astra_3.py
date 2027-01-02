"""Terceira leva de correções da revisão de 14/12/2026 (ferramentas, scripts, deploy e migração 017).

Os testes do fim do arquivo (marcados com `banco`) só rodam com HTC_TEST_DATABASE_URL (Postgres 16 descartável):
    HTC_TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres pytest tests/test_revisao_astra_3.py
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import stat
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from brain.core import db
from brain.tools import call_tool

ROOT = Path(__file__).resolve().parents[1]
URL = os.environ.get("HTC_TEST_DATABASE_URL")
banco = pytest.mark.skipif(not URL, reason="HTC_TEST_DATABASE_URL não definido (Postgres descartável)")


def _out(r: dict[str, Any]) -> dict[str, Any]:
    return json.loads(r["content"][0]["text"])


class _Ctx:
    def __init__(self, valor: Any = None, log: list | None = None, nome: str = "") -> None:
        self.valor, self.log, self.nome = valor, log, nome

    async def __aenter__(self) -> Any:
        if self.log is not None:
            self.log.append(f"{self.nome}:entra")
        return self.valor

    async def __aexit__(self, *exc: Any) -> bool:
        if self.log is not None:
            self.log.append(f"{self.nome}:{'desfaz' if exc[0] else 'grava'}")
        return False


class FakeCon:
    """Conexão de mentira: registra o SQL e devolve `linha` no fetchrow."""
    def __init__(self, linha: dict[str, Any] | None = None, falha_no_insert: int = 0) -> None:
        self.linha, self.sql, self.log, self.inserts, self.falha = linha, [], [], 0, falha_no_insert

    async def fetchrow(self, sql: str, *a: Any) -> Any:
        self.sql.append((sql, a))
        return self.linha

    async def execute(self, sql: str, *a: Any) -> str:
        self.sql.append((sql, a))
        if sql.lstrip().upper().startswith("INSERT"):
            self.inserts += 1
            if self.inserts == self.falha:
                raise RuntimeError("falha de banco no INSERT")
        return "OK"

    def transaction(self) -> _Ctx:
        return _Ctx(None, self.log, "tx")


class FakePool:
    def __init__(self, con: FakeCon) -> None:
        self.con = con

    def acquire(self) -> _Ctx:
        return _Ctx(self.con)


def _com_pool(monkeypatch: pytest.MonkeyPatch, con: FakeCon) -> None:
    async def pool() -> FakePool:
        return FakePool(con)
    monkeypatch.setattr(db, "pool", pool)


# ───────────────────────── 1021: vencimento sem aspas no YAML ─────────────────────────

async def test_renovacao_com_data_sem_aspas_no_yaml_mantem_o_vencimento(monkeypatch, tmp_path) -> None:
    from brain.tools import admin
    (tmp_path / "renewals_hcte.yaml").write_text(
        "items:\n  - {id: a, name: A, due: 2027-03-15}\n  - {id: b, name: B, due: '2027-04-01'}\n  - {id: c, name: C, due: a definir}\n", encoding="utf-8")
    monkeypatch.setattr(admin, "CONFIG_DIR", tmp_path)
    gravados: dict[str, Any] = {}

    async def execute(sql: str, *a: Any) -> str:
        gravados[a[0]] = a[2]
        return "OK"

    monkeypatch.setattr(admin.db, "execute", execute)
    assert _out(await call_tool(admin.sync_renewals_from_config, {})) == {"synced": 3}
    assert gravados == {"a": "2027-03-15", "b": "2027-04-01", "c": None}


# ───────────────────────── 1028: confirmação de fornecedor ─────────────────────────

async def test_confirmacao_de_fornecedor_trava_a_reserva_e_recusa_cancelada(monkeypatch) -> None:
    from brain.tools.ops import record_supplier_confirmation
    con = FakeCon({"items": [{"catalog_item_id": "A"}, {"catalog_item_id": "B"}], "supplier_confirmations": [{"catalog_item_id": "A", "confirmed": True}],
                   "status": "confirming"})
    _com_pool(monkeypatch, con)
    out = _out(await call_tool(record_supplier_confirmation, {"booking_id": "x", "catalog_item_id": "B", "confirmed": True}))
    assert out["status"] == "confirmed" and len(out["confirmations"]) == 2
    assert "FOR UPDATE" in con.sql[0][0] and con.sql[1][0].startswith("UPDATE bookings")
    assert con.log == ["tx:entra", "tx:grava"]          # leitura e gravação na mesma transação

    # viagem em andamento: o registro entra, mas o status não é rebaixado
    con = FakeCon({"items": [{"catalog_item_id": "A"}], "supplier_confirmations": [], "status": "in_trip"})
    _com_pool(monkeypatch, con)
    out = _out(await call_tool(record_supplier_confirmation, {"booking_id": "x", "catalog_item_id": "A", "confirmed": True}))
    assert out["status"] == "in_trip" and len(out["confirmations"]) == 1

    for parado in ("cancelled", "completed"):
        con = FakeCon({"items": [{"catalog_item_id": "A"}], "supplier_confirmations": [], "status": parado})
        _com_pool(monkeypatch, con)
        out = _out(await call_tool(record_supplier_confirmation, {"booking_id": "x", "catalog_item_id": "A", "confirmed": True}))
        assert "error" in out and len(con.sql) == 1, (parado, out)   # só o SELECT: nada gravado


# ───────────────────────── 1029: link de pagamento ─────────────────────────

async def test_link_de_pagamento_recusa_reserva_cancelada(monkeypatch) -> None:
    from brain.tools import payments

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any]:
        return {"id": "b1", "ref": "HC-1", "market_code": "BR", "total_usd": 1000, "paid_usd": 0, "status": "cancelled", "display_name": "x"}

    async def nunca(*a: Any, **k: Any) -> str:
        raise AssertionError("não pode chamar o gateway para reserva cancelada")

    monkeypatch.setattr(payments.db, "fetchrow", fetchrow)
    monkeypatch.setattr(payments, "_stripe_payment_link", nunca)
    monkeypatch.setattr(payments, "_tap_charge_link", nunca)
    assert "cancelada" in _out(await call_tool(payments.create_payment_link, {"booking_id": "b1"}))["error"]


# ───────────────────────── 1030: gateway do reembolso ─────────────────────────

async def _reembolso(monkeypatch, cobranca: dict[str, Any] | None) -> tuple[dict[str, Any], list[tuple[str, tuple]]]:
    from brain.tools import payments
    gravado: list[tuple[str, tuple]] = []

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        if "FROM bookings" in sql:
            return {"ref": "HC-1", "market_code": "SA", "paid_usd": 600}
        if "kind = 'charge'" in sql:
            return cobranca
        return {"ja": 0, "pend": 0}

    async def execute(sql: str, *a: Any) -> str:
        gravado.append((sql, a))
        return "OK"

    monkeypatch.setattr(payments.db, "fetchrow", fetchrow)
    monkeypatch.setattr(payments.db, "execute", execute)
    return _out(await call_tool(payments.request_refund, {"booking_id": "b1", "amount_usd": 200, "reason": "x"})), gravado


async def test_reembolso_stripe_continua_igual(monkeypatch) -> None:
    """Caso normal: cobrança Stripe (ou nenhuma cobrança registrada) → reembolso Stripe 'requested' e reserva 'partial_refund'."""
    for cobranca in ({"gateway": "stripe"}, None):
        out, gravado = await _reembolso(monkeypatch, cobranca)
        assert out == {"status": "requested", "amount_usd": 200.0}
        assert len(gravado) == 2
        sql, a = gravado[0]
        assert "INSERT INTO payments" in sql and "'refund','requested'" in sql and "'USD'" in sql
        assert a == ("b1", 200.0, "stripe")
        assert gravado[1] == ("UPDATE bookings SET payment_status = 'partial_refund' WHERE id = $1", ("b1",))


async def test_reembolso_de_reserva_paga_pela_tap_sai_pela_tap(monkeypatch) -> None:
    out, gravado = await _reembolso(monkeypatch, {"gateway": "tap"})
    assert out["status"] == "requested" and gravado[0][1] == ("b1", 200.0, "tap")


# ───────────────────────── 1032: aceite simultâneo ─────────────────────────

async def test_aceite_que_perde_a_corrida_no_insert_devolve_a_reserva_do_outro(monkeypatch) -> None:
    """B lê a cotação já 'accepted' por A, ainda sem reserva; o INSERT de B não entra (índice único) e B devolve a de A."""
    from brain.tools import quotes
    estado = {"buscas": 0}
    executados: list[str] = []

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any] | None:
        if "FROM quotes" in sql:
            return {"id": "q1", "status": "accepted", "lead_id": "l1", "market_code": "BR", "total_usd": 9000, "valid_until": date.today(),
                    "items": [{"qty": 1, "unit_net_usd": 60, "date": "2027-03-10"}]}
        if "INSERT INTO bookings" in sql:
            assert "ON CONFLICT DO NOTHING" in sql
            return None
        estado["buscas"] += 1
        return None if estado["buscas"] == 1 else {"id": "b-de-A", "ref": "DXB-2026-AAAAAA"}

    async def execute(sql: str, *a: Any) -> str:
        executados.append(sql)
        return "OK"

    monkeypatch.setattr(quotes.db, "fetchrow", fetchrow)
    monkeypatch.setattr(quotes.db, "execute", execute)
    out = _out(await call_tool(quotes.accept_quote, {"quote_id": "q1"}))
    assert out == {"booking_id": "b-de-A", "ref": "DXB-2026-AAAAAA", "requires_ceo_review": False, "reused": True}
    assert executados == []     # quem perdeu não repete a decisão da CEO nem mexe no lead


def test_migracao_017_nao_falha_com_duplicatas_e_e_idempotente() -> None:
    sql = (ROOT / "db" / "migrations" / "017_booking_unica_por_cotacao.sql").read_text(encoding="utf-8")
    assert "CREATE UNIQUE INDEX IF NOT EXISTS bookings_quote_id_uniq ON bookings (quote_id) WHERE quote_id IS NOT NULL" in sql
    assert "DO $$" in sql and "RAISE NOTICE" in sql and "HAVING count(*) > 1" in sql
    assert "RAISE EXCEPTION" not in sql


# ───────────────────────── 1033: quantidade e desconto da cotação ─────────────────────────

async def _cotar(monkeypatch, itens: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    from brain.tools import quotes

    async def fetch(sql: str, *a: Any) -> list[dict[str, Any]]:
        return [{"id": "i1", "sku": "i1", "name": "Safari", "sell_price_usd": 100, "net_price_usd": 60, "seasonality": {}, "price_basis": "per_person"}]

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any]:
        return {"id": "q1"}

    async def execute(sql: str, *a: Any) -> str:
        return "OK"

    async def fx(cur: str) -> float:
        return 1.0

    monkeypatch.setattr(quotes.db, "fetch", fetch)
    monkeypatch.setattr(quotes.db, "fetchrow", fetchrow)
    monkeypatch.setattr(quotes.db, "execute", execute)
    monkeypatch.setattr(quotes, "fx", fx)
    return _out(await call_tool(quotes.build_quote, {"lead_id": "l1", "market_code": "BR", "items": itens, **extra}))


async def test_cotacao_recusa_quantidade_zero_fracionada_ou_negativa(monkeypatch) -> None:
    for ruim in (0, -1, 2.9, "dois", True, "0"):
        assert "error" in await _cotar(monkeypatch, [{"catalog_item_id": "i1", "qty": ruim}]), ruim
    assert (await _cotar(monkeypatch, [{"catalog_item_id": "i1"}]))["subtotal_usd"] == 100          # ausente = 1
    assert (await _cotar(monkeypatch, [{"catalog_item_id": "i1", "qty": None}]))["subtotal_usd"] == 100
    for bom in (3, 3.0, "3"):
        assert (await _cotar(monkeypatch, [{"catalog_item_id": "i1", "qty": bom}]))["subtotal_usd"] == 300, bom


async def test_cotacao_recusa_desconto_fora_de_0_a_100(monkeypatch) -> None:
    for ruim in (-20, 100.5, float("nan")):
        assert "error" in await _cotar(monkeypatch, [{"catalog_item_id": "i1"}], discount_pct=ruim), ruim
    out = await _cotar(monkeypatch, [{"catalog_item_id": "i1"}], discount_pct=5)
    assert out["status"] == "sent" and out["total_usd"] == 95


# ───────────────────────── 1035: peça social e Compliance ─────────────────────────

class _Jev:
    def score(self, k: str, d: float = 0.0) -> float:
        return 0.95

    def noul(self, k: str, d: float = 0.0) -> float:
        return 0.0 if k == "risky" else 1.0


async def _planejar(monkeypatch, corpo: str, exige: bool | None) -> str:
    from brain.tools import social

    async def decide(*a: Any, **k: Any) -> _Jev:
        return _Jev()

    async def fetchrow(sql: str, *a: Any) -> dict[str, Any]:
        return {"id": "c1", "status": a[9], "jev_quality": a[13]}

    monkeypatch.setattr(social.jev, "decide", decide)
    monkeypatch.setattr(social.db, "fetchrow", fetchrow)
    if exige is not None:
        monkeypatch.setattr(social, "agency_config", lambda: {"autonomy": {"content_publish_requires_compliance": exige}})
    return _out(await call_tool(social.plan_post, {"market_code": "BR", "platform": "facebook", "body": corpo}))["status"]


async def test_peca_social_nao_pula_o_compliance_quando_a_agencia_exige(monkeypatch) -> None:
    assert await _planejar(monkeypatch, "Dubai em março. Fale no WhatsApp.", None) == "compliance_review"   # config/agency.yaml real
    assert await _planejar(monkeypatch, "Dubai em março. Fale no WhatsApp.", True) == "compliance_review"
    assert await _planejar(monkeypatch, "Dubai em março. Fale no WhatsApp.", False) == "scheduled"
    # mesmo sem exigência: o Jev só leu os 3.000 primeiros caracteres, então texto maior não é agendado direto
    assert await _planejar(monkeypatch, "a" * 3001, False) == "compliance_review"


# ───────────────────────── 1036 / 1037: deploy ─────────────────────────

def _bash() -> str:
    b = shutil.which("bash")
    if not b:
        pytest.skip("bash indisponível")
    return b


def test_bootstrap_so_aceita_endereco_ip_na_descoberta() -> None:
    texto = (ROOT / "deploy" / "aws" / "bootstrap_mac.sh").read_text(encoding="utf-8")
    assert "curl -4 -s ifconfig.me" not in texto and "https://ifconfig.me" in texto and "-fsS --max-time" in texto
    funcoes = texto[texto.index("ip4_ok() {"):texto.index("MYIP=$(curl")]
    casos = {"203.0.113.10": "4", "256.1.1.1": "-", "<html>502 Bad Gateway</html>": "-", "": "-", "1.2.3.4/0": "-",
             "2001:db8::1": "6", "::1": "6", "203.0.113.10\" # x": "-"}
    script = funcoes + '\nif ip4_ok "$1"; then echo 4; elif ip6_ok "$1"; then echo 6; else echo -; fi\n'
    for valor, esperado in casos.items():
        r = subprocess.run([_bash(), "-c", script, "x", valor], capture_output=True, text=True)
        assert r.stdout.strip() == esperado, (valor, r.stdout, r.stderr)


def test_cloud_init_nao_deixa_a_chave_do_tailscale_legivel(tmp_path) -> None:
    texto = (ROOT / "deploy" / "aws" / "cloud-init.yaml").read_text(encoding="utf-8")
    bloco = texto[texto.index("- path: /usr/local/bin/brain-bootstrap.sh"):]
    assert 'permissions: "0700"' in bloco.splitlines()[1]
    linha = next(l.strip() for l in bloco.splitlines() if l.strip().startswith("sed -i") and "authkey" in l)
    assert bloco.index("tailscale up --authkey") < bloco.index(linha)
    if not shutil.which("sed"):
        return
    expr = linha.split('"')[1]      # a expressão do sed, como vai para a VM
    r = subprocess.run(["sed", expr], input="tailscale up --authkey='tskey-auth-SEGREDO' --ssh --hostname=hcte-brain\n", capture_output=True, text=True)
    assert "SEGREDO" not in r.stdout and "--ssh --hostname=hcte-brain" in r.stdout


# ───────────────────────── 1038: backup não executa o .env ─────────────────────────

def test_backup_le_o_env_sem_executar(tmp_path) -> None:
    bash = _bash()
    if not shutil.which("openssl"):
        pytest.skip("openssl indisponível")
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "backup.sh", tmp_path / "scripts" / "backup.sh")
    (tmp_path / ".env").write_text(
        "POSTGRES_USER=brain   # usuário\nPOSTGRES_DB=\"brain db\"\nDASHBOARD_PASSWORD=minha senha $(touch executou) $NAOEXISTE\n"
        "OUTRA=`touch executou`\nFIELD_ENCRYPTION_KEY=chave-de-teste=\n", encoding="utf-8")
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "docker").write_text('#!/bin/sh\necho "$@" >> "$FAKE_LOG"\necho dump\n', encoding="utf-8")
    (fake / "docker").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}", "FAKE_LOG": str(tmp_path / "docker.log")}
    r = subprocess.run([bash, str(tmp_path / "scripts" / "backup.sh")], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "executou").exists()
    chamadas = (tmp_path / "docker.log").read_text().splitlines()
    assert chamadas[0] == "compose exec -T postgres pg_dump -U brain -d brain db --no-owner" and "-d chatwoot" in chamadas[1]
    gerado = sorted((tmp_path / "backups").glob("*.enc"))
    assert len(gerado) == 2
    # o arquivo abre com a chave lida do .env (inclusive o "=" do fim)
    d = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-in", str(gerado[0]), "-pass", "pass:chave-de-teste="], capture_output=True)
    assert d.returncode == 0 and d.stdout


def test_backup_sem_chave_no_env_para_com_erro(tmp_path) -> None:
    bash = _bash()
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "backup.sh", tmp_path / "scripts" / "backup.sh")
    (tmp_path / ".env").write_text("POSTGRES_USER=brain\nFIELD_ENCRYPTION_KEY=   # preencher\n", encoding="utf-8")
    r = subprocess.run([bash, str(tmp_path / "scripts" / "backup.sh")], capture_output=True, text=True)
    assert r.returncode == 1 and "FIELD_ENCRYPTION_KEY vazia" in r.stderr


# ───────────────────────── 1039: preço da tabela fecha em centavos ─────────────────────────

def _funcoes_do_script(nome: str, *funcoes: str) -> dict[str, Any]:
    """Carrega só as funções pedidas de um script que executa trabalho no nível do módulo."""
    arvore = ast.parse((ROOT / "scripts" / nome).read_text(encoding="utf-8"))
    corpo = [n for n in arvore.body if isinstance(n, (ast.Import, ast.ImportFrom)) or (isinstance(n, ast.FunctionDef) and n.name in funcoes)]
    ns: dict[str, Any] = {}
    exec(compile(ast.Module(body=corpo, type_ignores=[]), nome, "exec"), ns)  # noqa: S102
    return ns


def test_catalogo_markup_arredondado_recompoe_o_preco_da_tabela() -> None:
    ns = _funcoes_do_script("catalogo_pricelist.py", "_venda", "net_markup")
    net_markup, venda = ns["net_markup"], ns["_venda"]
    assert float(venda(*net_markup(1000.0, 300.0))) == 1000.0      # antes: 999,99
    for preco in (1000.0, 99.0, 1234.56, 15750.0, 49.9, 7.0, 333.33, 2999.0):
        for custo in (3.0, 7.0, 31.0, 300.0, 333.33, 911.17, 2500.0, None):
            net, mk = net_markup(preco, custo)
            assert float(venda(net, mk)) == round(preco, 2), (preco, custo, net, mk)
            assert 0 < net <= preco and 0 <= mk < 999
    assert net_markup(100.0, None) == (100.0, 0) and net_markup(100.0, 150.0) == (100.0, 0)
    assert net_markup(1000.0, 500.0) == (500.0, 100.0)


# ───────────────────────── 1040: replay da DLQ além de 10 mil ─────────────────────────

class _RedisDlq:
    def __init__(self, n: int) -> None:
        self.itens = {f"{i:013d}-0": {"json": json.dumps({"source_stream": "inbound", "attempts": 5, "reason": "x", "payload": {"n": i}})} for i in range(1, n + 1)}
        self.leituras = 0

    async def xrange(self, nome: str, min: str = "-", max: str = "+", count: int | None = None) -> list[tuple[str, dict]]:
        self.leituras += 1
        excl = min.startswith("(")
        lo = min.lstrip("(")
        ids = sorted(i for i in self.itens if (min == "-" or (i > lo if excl else i >= lo)) and (max == "+" or i <= max))
        return [(i, self.itens[i]) for i in ids[:count]]

    async def xrevrange(self, nome: str, count: int | None = None) -> list[tuple[str, dict]]:
        return [(i, self.itens[i]) for i in sorted(self.itens, reverse=True)[:count]]


async def test_dlq_replay_all_percorre_tudo_e_replay_por_id_acha_entrada_distante(monkeypatch, capsys) -> None:
    from scripts import dlq
    r = _RedisDlq(12_000)
    feitos: list[str] = []

    async def dlq_replay(dlq_id: str, event: dict, stream: str, audit: dict) -> bool:
        feitos.append(dlq_id)
        return r.itens.pop(dlq_id, None) is not None

    monkeypatch.setattr(dlq.bus, "client", lambda: r)
    monkeypatch.setattr(dlq.bus, "dlq_replay", dlq_replay)
    ultima = f"{12_000:013d}-0"
    assert await dlq.replay([ultima, "9999999999999-0"], False) == 1      # fora das 10 mil mais antigas
    assert "9999999999999-0: não está na DLQ" in capsys.readouterr().out
    assert await dlq.replay([], True) == 11_999 and not r.itens
    assert len(feitos) == len(set(feitos)) == 12_000
    assert await dlq.replay([], True) == 0


# ───────────────────────── 1041: backfill sem uma consulta por lead ─────────────────────────

async def test_backfill_busca_as_mensagens_de_todas_as_conversas_numa_consulta(monkeypatch) -> None:
    from scripts import htc_os_backfill as bf
    t = datetime(2026, 12, 1, 10, 0)
    leads = [{"id": f"l{i}", "conversation_id": f"c{i}" if i < 3 else None, "last_activity": t + timedelta(minutes=i)} for i in range(4)]
    msgs = [{"conversation_id": "c0", "id": 1, "direction": "in", "body": "oi", "created_at": t},
            {"conversation_id": "c0", "id": 2, "direction": "out", "body": "olá", "created_at": t + timedelta(minutes=1)},
            {"conversation_id": "c1", "id": 3, "direction": "in", "body": "preço?", "created_at": t}]
    consultas: list[tuple[str, tuple]] = []

    async def fetch(sql: str, *a: Any) -> list[dict[str, Any]]:
        consultas.append((sql, a))
        return leads if "FROM leads" in sql else msgs

    monkeypatch.setattr(bf.db, "fetch", fetch)
    out = await bf.candidatos(30)
    assert len(consultas) == 2 and consultas[1][1] == (["c0", "c1", "c2"],)
    por = {c["lead"]["id"]: c for c in out}
    assert por["l0"]["in"]["id"] == 1 and por["l0"]["out"]["id"] == 2 and por["l0"]["sem_resposta"] is False
    assert por["l1"]["sem_resposta"] is True and por["l1"]["out"] is None
    assert por["l2"]["in"] is None and por["l3"]["in"] is None and por["l3"]["sem_resposta"] is False


# ───────────────────────── 1042 / 1043: ingestão de conhecimento ─────────────────────────

async def _ingerir(monkeypatch, pasta: Path, con: FakeCon) -> None:
    from scripts import ingest_knowledge as ing

    async def embed(texto: str) -> list[float]:
        raise RuntimeError("sem chave de embeddings")

    async def nunca(*a: Any, **k: Any) -> str:
        raise AssertionError("gravação fora da transação")

    _com_pool(monkeypatch, con)
    monkeypatch.setattr(ing, "embed", embed)
    monkeypatch.setattr(ing.db, "execute", nunca)
    await ing.main(str(pasta), close_pool=False)


SECAO = "Texto com bem mais de quarenta caracteres para virar um chunk de conhecimento."


async def test_ingestao_recusa_segredo_mesmo_com_a_palavra_credencial(monkeypatch, tmp_path, capsys) -> None:
    (tmp_path / "fornecedor.md").write_text(f"# Credenciais do fornecedor\n\n## Acesso\n{SECAO}\nsenha: abc123\n", encoding="utf-8")
    con = FakeCon()
    await _ingerir(monkeypatch, tmp_path, con)
    assert con.sql == [] and "RECUSADO" in capsys.readouterr().out


async def test_ingestao_arquivo_sem_secao_util_nao_apaga_o_conteudo_anterior(monkeypatch, tmp_path, capsys) -> None:
    (tmp_path / "curto.md").write_text("## A\ncurto\n\n## B\ntambém curto\n", encoding="utf-8")
    con = FakeCon()
    await _ingerir(monkeypatch, tmp_path, con)
    saida = capsys.readouterr().out
    assert con.sql == [] and "PULADO" in saida and "ok " not in saida


async def test_ingestao_troca_o_topico_numa_transacao(monkeypatch, tmp_path) -> None:
    (tmp_path / "guia.md").write_text(f"## Um\n{SECAO}\n\n## Dois\n{SECAO}\n\n## Três\n{SECAO}\n", encoding="utf-8")
    con = FakeCon()
    await _ingerir(monkeypatch, tmp_path, con)
    assert [s.split()[0] for s, _ in con.sql] == ["DELETE", "INSERT", "INSERT", "INSERT"] and con.log == ["tx:entra", "tx:grava"]
    # falha no 2º INSERT: a transação é desfeita (o DELETE não vale) e o erro aparece
    con = FakeCon(falha_no_insert=2)
    with pytest.raises(RuntimeError):
        await _ingerir(monkeypatch, tmp_path, con)
    assert con.log == ["tx:entra", "tx:desfaz"]


# ───────────────────────── 1044 / 1045: init_env.sh ─────────────────────────

def _init_env(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    bash = _bash()
    if not (shutil.which("openssl") and shutil.which("python3")):
        pytest.skip("openssl/python3 indisponível")
    (tmp_path / "scripts").mkdir(exist_ok=True)
    shutil.copy(ROOT / "scripts" / "init_env.sh", tmp_path / "scripts" / "init_env.sh")
    exemplo = tmp_path / ".env.example"
    exemplo.write_text("DOMAIN=exemplo.com   # domínio\nPOSTGRES_PASSWORD=troque\nFIELD_ENCRYPTION_KEY=gere\nSTRIPE_SECRET_KEY=\nCEO_EMAIL=\n", encoding="utf-8")
    exemplo.chmod(0o644)
    return subprocess.run([bash, str(tmp_path / "scripts" / "init_env.sh"), *args], input="\n" * 5, capture_output=True, text=True)


def _env(tmp_path: Path) -> dict[str, str]:
    return dict(l.split("=", 1) for l in (tmp_path / ".env").read_text(encoding="utf-8").splitlines() if "=" in l and not l.startswith("#"))


def test_init_env_cria_o_env_fechado_e_nao_sobrescreve_na_segunda_vez(tmp_path) -> None:
    r = _init_env(tmp_path)
    assert r.returncode == 0, r.stderr
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".env.novo.*"))
    primeiro = _env(tmp_path)
    assert len(primeiro["POSTGRES_PASSWORD"]) == 48 and primeiro["FIELD_ENCRYPTION_KEY"] != "gere"
    # preenchido à mão depois
    with (tmp_path / ".env").open("a", encoding="utf-8") as f:
        f.write("WA_TOKEN=preenchido-a-mao\n")

    r = _init_env(tmp_path)                                   # segunda execução, como nas instruções de deploy
    assert r.returncode == 1 and "--reiniciar" in r.stderr
    assert _env(tmp_path) == {**primeiro, "WA_TOKEN": "preenchido-a-mao"}
    assert not list(tmp_path.glob(".env.bak.*"))

    r = _init_env(tmp_path, "--reiniciar")                    # pedido explícito: comportamento antigo, com cópia fechada
    assert r.returncode == 0, r.stderr
    novo = _env(tmp_path)
    assert novo["POSTGRES_PASSWORD"] != primeiro["POSTGRES_PASSWORD"] and "WA_TOKEN" not in novo
    copias = list(tmp_path.glob(".env.bak.*"))
    assert len(copias) == 1 and "WA_TOKEN=preenchido-a-mao" in copias[0].read_text(encoding="utf-8")
    assert stat.S_IMODE(copias[0].stat().st_mode) == 0o600 and stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600


def test_init_env_interrompido_nao_deixa_env_pela_metade(tmp_path) -> None:
    bash = _bash()
    if not (shutil.which("openssl") and shutil.which("python3")):
        pytest.skip("openssl/python3 indisponível")
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "init_env.sh", tmp_path / "scripts" / "init_env.sh")
    (tmp_path / ".env.example").write_text("POSTGRES_PASSWORD=troque\n", encoding="utf-8")
    # entrada termina antes das perguntas acabarem: o read falha e o script sai no meio (como um Ctrl+C)
    r = subprocess.run([bash, str(tmp_path / "scripts" / "init_env.sh")], input="", capture_output=True, text=True)
    assert r.returncode != 0
    assert not (tmp_path / ".env").exists() and not list(tmp_path.glob(".env.novo.*"))


# ───────────────────────── 1046: seed de demonstração ─────────────────────────

def test_seed_demo_so_sorteia_lead_de_demonstracao_para_reserva_ficticia() -> None:
    texto = (ROOT / "scripts" / "seed_demo.py").read_text(encoding="utf-8")
    sorteio = next(l for l in texto.splitlines() if "ORDER BY random()" in l)
    assert "channel_user_id LIKE 'demo-%'" in sorteio
    assert 'f"demo-{m}-{d}-{random.random()}"' in texto      # o prefixo que o próprio seed grava


# ───────────────────────── com banco (rodar com HTC_TEST_DATABASE_URL) ─────────────────────────

@pytest.fixture
async def pg() -> AsyncIterator[Any]:
    import asyncpg
    con = await asyncpg.connect(URL)
    await con.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    for f in sorted((ROOT / "db" / "migrations").glob("*.sql")):
        await con.execute(f.read_text())
    yield con
    await db.close()
    await con.close()


M017 = ROOT / "db" / "migrations" / "017_booking_unica_por_cotacao.sql"
ITENS = json.dumps([{"catalog_item_id": "A", "qty": 2, "date": "2027-03-10", "unit_sell_usd": 100, "unit_net_usd": 60}])


async def _cotacao(con: Any, user: str = "5599") -> tuple[Any, str]:
    lead = await con.fetchval("INSERT INTO leads (channel, channel_user_id) VALUES ('whatsapp', $1) RETURNING id", user)
    qid = await con.fetchval("INSERT INTO quotes (lead_id, items, subtotal_usd, total_usd, status, valid_until) VALUES ($1, $2::jsonb, 200, 200, 'sent', current_date + 7) RETURNING id", lead, ITENS)
    return lead, str(qid)


async def _indice(con: Any) -> bool:
    return bool(await con.fetchval("SELECT 1 FROM pg_indexes WHERE indexname = 'bookings_quote_id_uniq'"))


@banco
async def test_db_migracao_017_cria_o_indice_e_com_duplicatas_so_avisa(pg: Any) -> None:
    assert await _indice(pg)
    await pg.execute(M017.read_text())                                  # rodar de novo não falha
    await pg.execute("DROP INDEX bookings_quote_id_uniq")
    lead, qid = await _cotacao(pg)
    for ref in ("DXB-1", "DXB-2"):
        await pg.execute("INSERT INTO bookings (ref, lead_id, quote_id, items, total_usd) VALUES ($1, $2, $3::uuid, '[]', 200)", ref, lead, qid)
    await pg.execute(M017.read_text())                                  # banco com duplicatas: não falha e não cria
    assert not await _indice(pg)
    await pg.execute("DELETE FROM bookings WHERE ref = 'DXB-2'")
    await pg.execute(M017.read_text())
    assert await _indice(pg)
    with pytest.raises(Exception):
        await pg.execute("INSERT INTO bookings (ref, lead_id, quote_id, items, total_usd) VALUES ('DXB-3', $1, $2::uuid, '[]', 200)", lead, qid)
    await pg.execute("INSERT INTO bookings (ref, lead_id, items, total_usd) VALUES ('DXB-4', $1, '[]', 200), ('DXB-5', $1, '[]', 200)", lead)   # sem cotação: livre


@banco
@pytest.mark.parametrize("com_indice", [True, False])
async def test_db_aceite_funciona_com_e_sem_o_indice(pg: Any, com_indice: bool) -> None:
    import asyncio

    from brain.tools.quotes import accept_quote
    if not com_indice:
        await pg.execute("DROP INDEX bookings_quote_id_uniq")
    _, qid = await _cotacao(pg)
    a, b = [_out(r) for r in await asyncio.gather(call_tool(accept_quote, {"quote_id": qid}), call_tool(accept_quote, {"quote_id": qid}))]
    refs = {x["ref"] for x in (a, b) if "ref" in x}
    assert len(refs) == 1, (a, b)
    c = _out(await call_tool(accept_quote, {"quote_id": qid}))
    assert c["ref"] in refs and c.get("reused") is True
    if com_indice:
        assert await pg.fetchval("SELECT count(*) FROM bookings WHERE quote_id = $1::uuid", qid) == 1


@banco
async def test_db_confirmacoes_simultaneas_nao_se_apagam_e_cancelada_nao_reabre(pg: Any) -> None:
    import asyncio

    from brain.tools.ops import record_supplier_confirmation
    lead = await pg.fetchval("INSERT INTO leads (channel, channel_user_id) VALUES ('whatsapp', '5577') RETURNING id")
    itens = json.dumps([{"catalog_item_id": x} for x in "ABCD"])
    bid = str(await pg.fetchval("INSERT INTO bookings (ref, lead_id, items, total_usd) VALUES ('DXB-9', $1, $2::jsonb, 100) RETURNING id", lead, itens))
    await asyncio.gather(*(call_tool(record_supplier_confirmation, {"booking_id": bid, "catalog_item_id": x, "confirmed": True}) for x in "ABCD"))
    linha = await pg.fetchrow("SELECT status, supplier_confirmations FROM bookings WHERE id = $1::uuid", bid)
    assert linha["status"] == "confirmed" and len(json.loads(linha["supplier_confirmations"])) == 4
    await pg.execute("UPDATE bookings SET status = 'cancelled' WHERE id = $1::uuid", bid)
    assert "error" in _out(await call_tool(record_supplier_confirmation, {"booking_id": bid, "catalog_item_id": "A", "confirmed": False}))
    assert await pg.fetchval("SELECT status FROM bookings WHERE id = $1::uuid", bid) == "cancelled"


@banco
async def test_db_reembolso_usa_o_gateway_da_cobranca_e_stripe_segue_igual(pg: Any) -> None:
    from brain.tools.payments import request_refund
    lead = await pg.fetchval("INSERT INTO leads (channel, channel_user_id) VALUES ('whatsapp', '5588') RETURNING id")
    ids = {}
    for ref, gw in (("HC-S", "stripe"), ("HC-T", "tap"), ("HC-N", None)):
        ids[ref] = str(await pg.fetchval("INSERT INTO bookings (ref, lead_id, items, total_usd, paid_usd, payment_status) VALUES ($1, $2, '[]', 1000, 600, 'deposit') RETURNING id", ref, lead))
        if gw:
            await pg.execute("INSERT INTO payments (booking_id, gateway, amount_usd, currency, kind, status) VALUES ($1::uuid, $2, 600, 'USD', 'charge', 'link_sent')", ids[ref], gw)
        assert _out(await call_tool(request_refund, {"booking_id": ids[ref], "amount_usd": 200, "reason": "x"})) == {"status": "requested", "amount_usd": 200.0}
    r = {x["ref"]: x for x in await pg.fetch("SELECT b.ref, b.payment_status, p.gateway, p.status, p.currency, p.amount_usd FROM bookings b JOIN payments p ON p.booking_id = b.id AND p.kind = 'refund'")}
    assert (r["HC-S"]["gateway"], r["HC-T"]["gateway"], r["HC-N"]["gateway"]) == ("stripe", "tap", "stripe")
    for x in r.values():
        assert (x["payment_status"], x["status"], x["currency"], float(x["amount_usd"])) == ("partial_refund", "requested", "USD", 200.0)
