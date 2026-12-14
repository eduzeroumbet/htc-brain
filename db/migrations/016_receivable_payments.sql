-- 016 — Baixa de fatura registrada por recebimento, para o mesmo comprovante não entrar duas vezes.
-- (receivable_id, reference) é único: a segunda baixa com a mesma referência é reconhecida como repetição.
CREATE TABLE IF NOT EXISTS receivable_payments (
  id             uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
  receivable_id  uuid NOT NULL REFERENCES receivables(id) ON DELETE CASCADE,
  amount_usd     numeric(10,2) NOT NULL CHECK (amount_usd > 0),
  reference      text,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS receivable_payments_ref_idx ON receivable_payments(receivable_id, reference) WHERE reference IS NOT NULL;
