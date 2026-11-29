"""leads.ad_referral (015) contra um Postgres 16 descartável: a primeira origem de anúncio fica, as seguintes não sobrescrevem.

    docker run --rm -d --name htc-test-pg -e POSTGRES_PASSWORD=test -p 55432:5432 pgvector/pgvector:pg16
    HTC_TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres pytest tests/test_lead_ad_referral_db.py

O banco é zerado (DROP SCHEMA public) e recebe db/migrations/*.sql em ordem — por isso só roda com a variável definida.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import AsyncIterator

import asyncpg
import pytest

from brain.core import db

URL = os.environ.get("HTC_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="HTC_TEST_DATABASE_URL não definido (Postgres descartável)")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
async def pg() -> AsyncIterator[asyncpg.Connection]:
    con = await asyncpg.connect(URL)
    await con.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    for f in sorted((ROOT / "db" / "migrations").glob("*.sql")):
        await con.execute(f.read_text())
    await con.execute((ROOT / "db" / "migrations" / "015_lead_ad_referral.sql").read_text())   # idempotente
    yield con
    await db.close()
    await con.close()


async def test_primeira_origem_fica(pg: asyncpg.Connection) -> None:
    await db.upsert_lead("whatsapp", "971500000001", display_name="Ana")
    await db.gravar_referral_anuncio("whatsapp", "971500000001", {"source_type": "ad", "ad_id": "AD1"})
    await db.gravar_referral_anuncio("whatsapp", "971500000001", {"source_type": "ad", "ad_id": "AD2"})
    await db.gravar_referral_anuncio("instagram", "7001", {"source_type": "ad", "ad_id": "IG1"})   # lead novo
    rows = await db.fetch("SELECT channel, display_name, ad_referral FROM leads ORDER BY channel")
    assert rows == [{"channel": "instagram", "display_name": None, "ad_referral": {"source_type": "ad", "ad_id": "IG1"}},
                    {"channel": "whatsapp", "display_name": "Ana", "ad_referral": {"source_type": "ad", "ad_id": "AD1"}}]
