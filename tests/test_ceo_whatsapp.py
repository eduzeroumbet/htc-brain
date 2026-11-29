"""Número do CEO para alertas: placeholder ou malformado não vai à Graph API (brain/core/orchestrator.py)."""
from __future__ import annotations

import pytest

from brain.core.orchestrator import ceo_whatsapp_valido


@pytest.mark.parametrize("numero, valido", [
    ("+9715XXXXXXXX", False),
    ("+971561355998", True),
    ("", False),
    (None, False),
])
def test_ceo_whatsapp_valido(numero: str | None, valido: bool) -> None:
    assert ceo_whatsapp_valido(numero) is valido
