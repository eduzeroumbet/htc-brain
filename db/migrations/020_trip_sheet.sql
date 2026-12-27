-- 020 — Ficha da viagem estruturada (brain/core/ficha.py): idade por criança, chegada/saída → noites e o último total
-- enviado ao cliente, calculados pelo código (teste real de 27/12/2026: a Huda pediu a idade das crianças 4 vezes e deu três
-- totais diferentes). Sem a coluna o atendimento segue (ficha.ler devolve {} e a gravação só registra no log).
-- Idempotente. Reversão em db/migrations_down/020_trip_sheet.sql.
ALTER TABLE leads ADD COLUMN IF NOT EXISTS trip_sheet jsonb;
