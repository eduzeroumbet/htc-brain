"""Correções da revisão de 14/12/2026 que dependem do banco. Só rodam com HTC_TEST_DATABASE_URL (Postgres 16 descartável):
    HTC_TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres pytest tests/test_revisao_astra_db.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, AsyncIterator

import asyncpg
import pytest

from brain.core import db
from brain.tools import call_tool

URL = os.environ.get("HTC_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="HTC_TEST_DATABASE_URL não definido (Postgres descartável)")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
async def pg() -> AsyncIterator[asyncpg.Connection]:
    con = await asyncpg.connect(URL)
    await con.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    for f in sorted((ROOT / "db" / "migrations").glob("*.sql")):
        await con.execute(f.read_text())
    yield con
    await db.close()
    await con.close()


def _out(r: dict[str, Any]) -> dict[str, Any]:
    return json.loads(r["content"][0]["text"])


async def _booking(con: asyncpg.Connection, ref: str = "HC-1", total: float = 1000, paid: float = 0, **extra: Any) -> str:
    lead = await con.fetchval("INSERT INTO leads (channel, channel_user_id) VALUES ('whatsapp', $1) RETURNING id", f"55{ref}")
    cols = {"ref": ref, "lead_id": lead, "items": "[]", "total_usd": total, "paid_usd": paid, **extra}
    k = list(cols)
    return str(await con.fetchval(f"INSERT INTO bookings ({', '.join(k)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(k)))}) RETURNING id", *cols.values()))


async def test_baixa_de_fatura_com_a_mesma_referencia_nao_entra_duas_vezes(pg: asyncpg.Connection) -> None:
    from brain.tools.billing import record_payment_received
    rid = str(await pg.fetchval("INSERT INTO receivables (invoice_no, amount_usd, due_at) VALUES ('HC-2026-1', 1000, current_date) RETURNING id"))
    a = _out(await call_tool(record_payment_received, {"receivable_id": rid, "amount_usd": 300, "reference": "comprovante-77"}))
    b = _out(await call_tool(record_payment_received, {"receivable_id": rid, "amount_usd": 300, "reference": "comprovante-77"}))
    assert a["paid_usd"] == 300 and a["status"] == "partially_paid"
    assert b.get("duplicate") is True and b["paid_usd"] == 300
    assert float(await pg.fetchval("SELECT paid_usd FROM receivables WHERE id = $1::uuid", rid)) == 300
    assert float(await pg.fetchval("SELECT inflow_usd FROM cashflow_daily WHERE day = current_date")) == 300
    # outra referência (ou sem referência, como o webhook) soma normalmente e fecha a fatura
    c = _out(await call_tool(record_payment_received, {"receivable_id": rid, "amount_usd": 700, "reference": "comprovante-78"}))
    assert c["status"] == "paid" and c["paid_usd"] == 1000
    for ruim in (0, -5):
        assert "error" in _out(await call_tool(record_payment_received, {"receivable_id": rid, "amount_usd": ruim}))


async def test_reembolso_desconta_o_que_ja_foi_pedido(pg: asyncpg.Connection) -> None:
    from brain.tools.payments import request_refund
    bid = await _booking(pg, paid=600)
    assert _out(await call_tool(request_refund, {"booking_id": bid, "amount_usd": 400, "reason": "a"}))["status"] in ("requested", "pending_ceo")
    segundo = _out(await call_tool(request_refund, {"booking_id": bid, "amount_usd": 400, "reason": "b"}))
    assert "error" in segundo, segundo
    assert "error" in _out(await call_tool(request_refund, {"booking_id": bid, "amount_usd": 0, "reason": "c"}))
    assert "error" in _out(await call_tool(request_refund, {"booking_id": bid, "amount_usd": -50, "reason": "d"}))
    assert _out(await call_tool(request_refund, {"booking_id": bid, "amount_usd": 200, "reason": "e"}))["status"] in ("requested", "pending_ceo")


async def test_regenerar_extrato_de_comissao_nao_duplica_a_conta_a_pagar(pg: asyncpg.Connection) -> None:
    from brain.tools.partners import commission_statement
    pid = str(await pg.fetchval("INSERT INTO partner_agencies (name, country) VALUES ('Agência Teste', 'BR') RETURNING id"))
    await _booking(pg, ref="HC-9", total=2000, paid=2000, partner_id=pid, commission_usd=200, status="completed", payment_status="paid",
                   travel_start=__import__("datetime").date(2026, 11, 3), travel_end=__import__("datetime").date(2026, 11, 8))
    a = _out(await call_tool(commission_statement, {"partner_id": pid, "period": "2026-11"}))
    assert a["total_commission_usd"] == 200, a
    await pg.execute("UPDATE bookings SET commission_usd = 250 WHERE ref = 'HC-9'")
    b = _out(await call_tool(commission_statement, {"partner_id": pid, "period": "2026-11"}))
    assert b["total_commission_usd"] == 250
    contas = await pg.fetch("SELECT amount_usd FROM payables WHERE description LIKE 'Comissão Agência Teste%'")
    assert [float(c["amount_usd"]) for c in contas] == [250.0]


async def test_stripe_o_mesmo_pagamento_credita_uma_vez_e_sessao_nao_paga_nao_credita(pg: asyncpg.Connection) -> None:
    from brain.main import apply_stripe_event
    await _booking(pg, ref="HC-5", total=1000)
    ev = lambda i, tipo, **obj: {"id": i, "type": tipo, "data": {"object": {"metadata": {"booking_ref": "HC-5"}, "currency": "usd", **obj}}}
    pago = lambda: pg.fetchval("SELECT paid_usd FROM bookings WHERE ref = 'HC-5'")
    assert (await apply_stripe_event(ev("evt_0", "checkout.session.completed", amount_total=50000, payment_status="unpaid", payment_intent="pi_1")))[1] is None
    assert float(await pago()) == 0
    novo, bid, valor = await apply_stripe_event(ev("evt_1", "checkout.session.completed", amount_total=50000, payment_status="paid", payment_intent="pi_1"))
    assert novo and bid and valor == 500
    assert (await apply_stripe_event(ev("evt_2", "charge.succeeded", amount=50000, paid=True, payment_intent="pi_1")))[1] is None   # mesmo pagamento
    assert (await apply_stripe_event(ev("evt_1", "checkout.session.completed", amount_total=50000, payment_status="paid", payment_intent="pi_1")))[0] is False  # reentrega
    assert (await apply_stripe_event(ev("evt_3", "checkout.session.completed", amount_total=100000, payment_status="paid", payment_intent="pi_2", currency="aed")))[1] is None
    assert float(await pago()) == 500
    assert await pg.fetchval("SELECT payment_status FROM bookings WHERE ref = 'HC-5'") == "deposit"


async def test_pedido_de_exclusao_do_titular_e_cumprido_e_nao_roda_duas_vezes(pg: asyncpg.Connection) -> None:
    from brain.tools.legal import fulfil_data_request
    lid = await pg.fetchval("INSERT INTO leads (channel, channel_user_id, display_name, phone, consent_marketing, opt_in_whatsapp) VALUES ('whatsapp', '5511', 'Maria', '+5511', true, true) RETURNING id")
    rid = str(await pg.fetchval("INSERT INTO data_requests (lead_id, requester, kind, due_at) VALUES ($1, '5511', 'erasure', now() + interval '15 days') RETURNING id", lid))
    out = _out(await call_tool(fulfil_data_request, {"request_id": rid}))
    assert out.get("anonymised") is True, out
    lead = await pg.fetchrow("SELECT display_name, phone, consent_marketing, opt_in_whatsapp FROM leads WHERE id = $1", lid)
    assert dict(lead) == {"display_name": "apagado", "phone": None, "consent_marketing": False, "opt_in_whatsapp": False}
    assert await pg.fetchval("SELECT count(*) FROM consent_log WHERE lead_id = $1 AND status = 'active'", lid) == 0
    assert await pg.fetchval("SELECT status FROM data_requests WHERE id = $1::uuid", rid) == "completed"
    assert "error" in _out(await call_tool(fulfil_data_request, {"request_id": rid}))   # já concluído
    # pedido sem ação automática não fecha sozinho; com a nota de quem tratou, fecha
    r2 = str(await pg.fetchval("INSERT INTO data_requests (lead_id, requester, kind, due_at) VALUES ($1, '5511', 'portability', now() + interval '15 days') RETURNING id", lid))
    assert "error" in _out(await call_tool(fulfil_data_request, {"request_id": r2}))
    assert await pg.fetchval("SELECT status FROM data_requests WHERE id = $1::uuid", r2) != "completed"
    assert "error" not in _out(await call_tool(fulfil_data_request, {"request_id": r2, "note": "arquivo enviado por e-mail"}))


async def test_conta_paga_marcada_de_novo_nao_dobra_a_saida_do_caixa(pg: asyncpg.Connection) -> None:
    from brain.tools.billing import mark_payable_paid
    pid = str(await pg.fetchval("INSERT INTO payables (category, amount_usd, due_at) VALUES ('supplier', 800, current_date) RETURNING id"))
    await call_tool(mark_payable_paid, {"payable_id": pid})
    assert _out(await call_tool(mark_payable_paid, {"payable_id": pid})).get("already_paid") is True
    assert float(await pg.fetchval("SELECT outflow_usd FROM cashflow_daily WHERE day = current_date")) == 800


async def test_aceite_repetido_da_cotacao_devolve_a_mesma_reserva_e_vencida_nao_aceita(pg: asyncpg.Connection) -> None:
    from brain.tools.quotes import accept_quote
    lead = await pg.fetchval("INSERT INTO leads (channel, channel_user_id) VALUES ('whatsapp', '5522') RETURNING id")
    itens = json.dumps([{"catalog_item_id": None, "qty": 2, "date": "2027-03-10", "unit_sell_usd": 100, "unit_net_usd": 60}])
    nova = lambda dias: pg.fetchval("INSERT INTO quotes (lead_id, items, subtotal_usd, total_usd, status, valid_until) VALUES ($1, $2::jsonb, 200, 200, 'sent', current_date + $3::int) RETURNING id", lead, itens, dias)
    qid = str(await nova(7))
    a = _out(await call_tool(accept_quote, {"quote_id": qid}))
    b = _out(await call_tool(accept_quote, {"quote_id": qid}))
    assert a["ref"] == b["ref"] and b.get("reused") is True, (a, b)
    assert await pg.fetchval("SELECT count(*) FROM bookings WHERE quote_id = $1::uuid", qid) == 1
    assert "error" in _out(await call_tool(accept_quote, {"quote_id": str(await nova(-1))}))


async def test_link_de_pagamento_nao_passa_do_saldo_devedor(pg: asyncpg.Connection) -> None:
    from brain.tools.payments import create_payment_link
    await pg.execute("INSERT INTO markets (code, name, language, currency, timezone) VALUES ('BR', 'Brasil', 'pt', 'BRL', 'America/Sao_Paulo') ON CONFLICT DO NOTHING")
    quitada = await _booking(pg, ref="HC-7", total=2000, paid=2000, market_code="BR")
    assert "quitada" in _out(await call_tool(create_payment_link, {"booking_id": quitada}))["error"]
    parcial = await _booking(pg, ref="HC-8", total=2000, paid=1500, market_code="BR")
    assert "saldo devedor" in _out(await call_tool(create_payment_link, {"booking_id": parcial, "amount_usd": 2000}))["error"]
    assert "saldo devedor" in _out(await call_tool(create_payment_link, {"booking_id": parcial, "amount_usd": -10}))["error"]


async def test_limite_de_horas_do_motorista_conta_o_servico_novo_e_a_virada_do_dia(pg: asyncpg.Connection) -> None:
    from brain.tools.fleet import create_assignment
    await pg.execute("INSERT INTO drivers (id, name, max_hours_per_day) VALUES ('drv_teste', 'Teste', 8) ON CONFLICT (id) DO UPDATE SET max_hours_per_day = 8")
    base = {"driver_id": "drv_teste", "service_date": "2027-03-10", "kind": "tour"}
    assert "error" not in _out(await call_tool(create_assignment, {**base, "start_time": "08:00", "end_time": "15:00"}))    # 7 h
    assert "error" in _out(await call_tool(create_assignment, {**base, "start_time": "16:00", "end_time": "20:00"}))        # +4 h passa de 8
    assert "error" not in _out(await call_tool(create_assignment, {**base, "start_time": "16:00", "end_time": "17:00"}))    # +1 h fecha em 8
    # outro dia: serviço que atravessa a meia-noite conta 4 h (antes somava -20 h e liberava qualquer coisa depois)
    noite = {**base, "service_date": "2027-03-11"}
    assert "error" not in _out(await call_tool(create_assignment, {**noite, "start_time": "22:00", "end_time": "02:00"}))
    assert "error" in _out(await call_tool(create_assignment, {**noite, "start_time": "08:00", "end_time": "13:00"}))       # 4 + 5 > 8
