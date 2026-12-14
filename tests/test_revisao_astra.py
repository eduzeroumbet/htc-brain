"""Defeitos apontados na revisão de 14/12/2026 (GPT-6.3 Astra) e confirmados no código."""
from __future__ import annotations

from brain.core.payment_webhook import stripe_credit
from brain.tools.knowledge import _public_url


def _ev(tipo: str, **obj) -> dict:
    return {"id": "evt_1", "type": tipo, "data": {"object": {"metadata": {"booking_ref": "HC-1"}, **obj}}}


def test_stripe_sessao_paga_em_dolar_credita():
    ref, valor, chave, motivo = stripe_credit(_ev("checkout.session.completed", amount_total=50000, currency="usd", payment_status="paid", payment_intent="pi_9"))
    assert (ref, valor, chave, motivo) == ("HC-1", 500.0, "pi:pi_9", None)


def test_stripe_sessao_nao_liquidada_nao_credita():
    ref, valor, _, motivo = stripe_credit(_ev("checkout.session.completed", amount_total=50000, currency="usd", payment_status="unpaid", payment_intent="pi_9"))
    assert ref is None and valor == 500.0 and motivo == "sessao_nao_paga:unpaid"
    # a liquidação assíncrona credita depois
    assert stripe_credit(_ev("checkout.session.async_payment_succeeded", amount_total=50000, currency="usd", payment_status="paid", payment_intent="pi_9"))[0] == "HC-1"


def test_stripe_outra_moeda_nao_vira_dolar():
    ref, _, _, motivo = stripe_credit(_ev("checkout.session.completed", amount_total=100000, currency="aed", payment_status="paid"))
    assert ref is None and motivo == "moeda:aed"


def test_stripe_sessao_e_cobranca_do_mesmo_pagamento_tem_a_mesma_chave():
    a = stripe_credit(_ev("checkout.session.completed", amount_total=50000, currency="usd", payment_status="paid", payment_intent="pi_9"))
    b = stripe_credit(_ev("charge.succeeded", amount=50000, currency="usd", paid=True, payment_intent={"id": "pi_9"}))
    assert a[2] == b[2] == "pi:pi_9"


def test_stripe_evento_sem_reserva_ou_de_outro_tipo():
    assert stripe_credit({"id": "e", "type": "customer.created", "data": {"object": {"metadata": {"booking_ref": "HC-1"}}}}) == (None, 0.0, None, None)
    assert stripe_credit({"id": "e", "type": "charge.succeeded", "data": {"object": {"amount": 100}}})[0] is None


def test_fetch_url_recusa_rede_interna():
    for url in ("http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:6379/", "http://localhost/", "http://10.0.0.5/x",
                "http://[::1]/", "file:///etc/passwd", "ftp://example.com/", "http:///semhost"):
        assert _public_url(url), url
    assert _public_url("https://93.184.216.34/") is None   # IP público literal (sem depender de DNS no teste)


async def test_whatsapp_botao_de_template_vira_o_texto_do_botao(monkeypatch):
    """Clique em "Stop promotions" chegava como "[button]" e o detector de descadastro não reconhecia."""
    from brain.channels import whatsapp
    from brain.core import consent
    publicados = []

    async def publish(stream, event):
        publicados.append(event)

    monkeypatch.setattr(whatsapp.bus, "publish", publish)
    payload = {"entry": [{"changes": [{"value": {"contacts": [{"wa_id": "5511", "profile": {"name": "Maria"}}],
               "messages": [{"from": "5511", "id": "wamid.1", "type": "button", "button": {"text": "Stop promotions", "payload": "STOP"}}]}}]}]}
    await whatsapp.handle_webhook(payload)
    assert publicados and publicados[0]["text"] == "Stop promotions"
    assert consent.detectar_descadastro(publicados[0]["text"])
