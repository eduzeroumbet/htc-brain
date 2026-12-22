-- Reversão da 019. Rodar manualmente (psql -v ON_ERROR_STOP=1 -f ...); fica fora de db/migrations para o `make migrate` não executá-la.
-- Falha (FK) se algum lead, cotação, reserva ou KPI já usar 'INTL': reatribua esses registros a outro mercado antes de reverter.
-- Reverter sem tirar config/markets/INTL.yaml e o INTL do roteador quebra o atendimento de clientes fora da lista.
BEGIN;
DELETE FROM markets WHERE code = 'INTL';
COMMIT;
