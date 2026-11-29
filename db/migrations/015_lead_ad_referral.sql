-- 015 — Origem de anúncio (Meta) do lead: referral da primeira mensagem que veio de anúncio.
-- WhatsApp Cloud API (Click to WhatsApp): messages[].referral → {source_type: "ad", source_id, source_url, headline, ctwa_clid}.
-- Instagram/Messenger: messaging[].referral (ou message.referral) → {source_type: "ad", ad_id, ref, type, headline}.
-- Gravado uma vez (db.gravar_referral_anuncio: COALESCE); mensagens seguintes não sobrescrevem. Vai ao HTC OS em "referral".
-- Idempotente. Reverter (make migrate roda todo *.sql desta pasta, por isso o down fica aqui comentado):
--   ALTER TABLE leads DROP COLUMN IF EXISTS ad_referral;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS ad_referral jsonb;
