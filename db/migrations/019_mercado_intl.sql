-- 019 — Mercado reserva INTL: cliente de idioma/país fora da lista (es, fr, it, zh, ja, ko…) é atendido em USD, nunca em GBP.
-- O roteador (brain/agents/escalation_router.py) devolve market_code 'INTL' e leads.market_code referencia markets(code).
-- Config do consultor em config/markets/INTL.yaml. active = false: markets.active não é lido pelo atendimento; o que liga
-- marketing/conteúdo/prospecção é o `active` do YAML (active_markets), também false — INTL fica fora de mídia paga.
-- Idempotente. Reversão em db/migrations_down/019_mercado_intl.sql.
INSERT INTO markets (code, name, language, currency, timezone, active, wave) VALUES
  ('INTL', 'Internacional (fora dos mercados-alvo)', 'en', 'USD', 'Asia/Dubai', false, 2)
ON CONFLICT (code) DO NOTHING;
