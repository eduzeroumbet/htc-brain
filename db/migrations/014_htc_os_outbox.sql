-- 014 — Integração com o HTC OS (painel da High Class): fila persistente de eventos enviados ao painel e respostas da equipe.
-- htc_os_outbox  — um evento por event_id (idempotência no envio): lead | message | handoff | human_request.
--                  pending → sent; falhou → continua pending com next_attempt_at crescente (o scheduler reprocessa a cada minuto);
--                  esgotou as tentativas → dead (fica para consulta; reenviar = voltar status para pending).
--                  fingerprint: perfil do lead no último evento "lead" (só reenvia quando o perfil muda).
-- htc_os_replies — resposta da equipe vinda do painel (POST /webhooks/htc-os/reply), idempotente por request_id.
-- Idempotente. Reverter (make migrate roda todo *.sql desta pasta, por isso o down fica aqui comentado):
--   DROP TABLE IF EXISTS htc_os_replies;
--   DROP TABLE IF EXISTS htc_os_outbox;
CREATE TABLE IF NOT EXISTS htc_os_outbox (
  id               bigserial PRIMARY KEY,
  event_id         text NOT NULL UNIQUE,
  event_type       text NOT NULL CHECK (event_type IN ('lead', 'message', 'handoff', 'human_request')),
  external_id      text,                               -- whatsapp:<wa_id>
  fingerprint      text,                               -- só em "lead"
  payload          jsonb NOT NULL,
  status           text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'dead')),
  attempts         integer NOT NULL DEFAULT 0,
  last_error       text,                               -- tipo do erro ou HTTP status; nunca cabeçalho nem token
  next_attempt_at  timestamptz NOT NULL DEFAULT now(),
  locked_until     timestamptz,                        -- um envio por vez por evento (envio na hora × varredura)
  created_at       timestamptz NOT NULL DEFAULT now(),
  sent_at          timestamptz
);
CREATE INDEX IF NOT EXISTS htc_os_outbox_pending_idx ON htc_os_outbox (next_attempt_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS htc_os_outbox_lead_idx ON htc_os_outbox (external_id, created_at DESC) WHERE event_type = 'lead';

CREATE TABLE IF NOT EXISTS htc_os_replies (
  request_id       text PRIMARY KEY,
  lead_id          uuid REFERENCES leads(id) ON DELETE SET NULL,
  mode             text NOT NULL CHECK (mode IN ('send', 'brief')),
  author           text,
  status           text NOT NULL DEFAULT 'processing' CHECK (status IN ('processing', 'sent', 'queued', 'failed')),
  message_id       text,
  last_error       text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
