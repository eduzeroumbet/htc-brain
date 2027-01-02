-- 021 — Code/sku do item emitido (brain/tools/resolution.py request_issuance). Item que vem só do catálogo do HTC OS tem
-- identificador não-uuid (ex.: HTL00102) e não cabe em issuances.catalog_item_id (uuid com FK para catalog_items): a
-- emissão grava catalog_item_id NULL (ou o uuid local do mesmo sku, se existir) e o code nesta coluna.
-- Só acrescenta. Idempotente. Reverter (make migrate roda todo *.sql desta pasta, por isso o down fica aqui comentado):
--   ALTER TABLE issuances DROP COLUMN IF EXISTS sku;
ALTER TABLE issuances ADD COLUMN IF NOT EXISTS sku text;
