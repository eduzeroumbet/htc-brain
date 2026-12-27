-- Reversão da 020. Rodar manualmente (psql -v ON_ERROR_STOP=1 -f ...); fica fora de db/migrations para o `make migrate` não executá-la.
-- Apaga a ficha estruturada de todos os leads (idades das crianças, datas, último total enviado).
BEGIN;
ALTER TABLE leads DROP COLUMN IF EXISTS trip_sheet;
COMMIT;
