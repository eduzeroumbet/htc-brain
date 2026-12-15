-- 017 — Uma reserva por cotação: índice único parcial em bookings(quote_id).
-- accept_quote já devolve a reserva existente em aceite repetido; restava a janela entre dois aceites simultâneos, em que
-- os dois inseriam. Com o índice, o segundo INSERT (ON CONFLICT DO NOTHING) não entra e a ferramenta devolve a primeira.
-- Roda em banco com dados: se já houver cotação com mais de uma reserva, NÃO cria o índice nem falha — só avisa. Depois
-- de resolver as duplicatas (consulta abaixo), rode a migração de novo. Idempotente.
--   SELECT quote_id, count(*), array_agg(ref ORDER BY created_at) FROM bookings WHERE quote_id IS NOT NULL GROUP BY 1 HAVING count(*) > 1;
DO $$
DECLARE
  n integer;
BEGIN
  SELECT count(*) INTO n FROM (SELECT 1 FROM bookings WHERE quote_id IS NOT NULL GROUP BY quote_id HAVING count(*) > 1) d;
  IF n > 0 THEN
    RAISE NOTICE '017: % cotação(ões) com mais de uma reserva; índice único bookings_quote_id_uniq NÃO criado. Resolva as duplicatas e rode de novo.', n;
  ELSE
    CREATE UNIQUE INDEX IF NOT EXISTS bookings_quote_id_uniq ON bookings (quote_id) WHERE quote_id IS NOT NULL;
  END IF;
END $$;
