#!/usr/bin/env bash
# Dump criptografado do banco (brain + chatwoot) para ./backups e, se configurado, para o MinIO/S3.
set -euo pipefail
cd "$(dirname "$0")/.."
# O .env não é executado como shell (antes: "source .env"): senha com espaço abortava o backup e $(...) seria executado.
# Lê só as três chaves usadas aqui, como texto; aceita valor entre aspas e comentário depois do valor.
envv() {
  local l
  l=$(grep -E "^[[:space:]]*(export[[:space:]]+)?$1=" .env | tail -n 1 || true)
  l="${l#*=}"
  case "$l" in
    \"*) l="${l#\"}"; l="${l%%\"*}" ;;
    \'*) l="${l#\'}"; l="${l%%\'*}" ;;
    *) l=$(printf '%s' "$l" | sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//') ;;
  esac
  printf '%s' "$l"
}
[ -f .env ] || { echo "backup: .env não encontrado" >&2; exit 1; }
POSTGRES_DB=$(envv POSTGRES_DB); POSTGRES_DB=${POSTGRES_DB:-brain}          # mesmos padrões do docker-compose.yml
POSTGRES_USER=$(envv POSTGRES_USER); POSTGRES_USER=${POSTGRES_USER:-brain}
FIELD_ENCRYPTION_KEY=$(envv FIELD_ENCRYPTION_KEY)
mkdir -p backups
STAMP=$(date +%Y%m%d-%H%M)
# O dump vai direto do pg_dump para o openssl, sem passar pelo disco em claro: antes, se um passo falhava, o .sql.gz sem
# criptografia ficava em backups/ e o "aws s3 sync" do cron seguinte mandava esse arquivo para o S3. A chave vai por variável
# de ambiente (com "pass:" ela aparecia na lista de processos). Saída parcial de uma falha é apagada.
export FIELD_ENCRYPTION_KEY
[ -n "${FIELD_ENCRYPTION_KEY:-}" ] || { echo "backup: FIELD_ENCRYPTION_KEY vazia no .env" >&2; exit 1; }
umask 077
find backups -name '*.sql.gz' -delete   # sobras em claro de execuções antigas que falharam
for DB in "$POSTGRES_DB" chatwoot; do
  OUT="backups/$DB-$STAMP.sql.gz.enc"
  trap 'rm -f "$OUT"' ERR
  docker compose exec -T postgres pg_dump -U "$POSTGRES_USER" -d "$DB" --no-owner | gzip \
    | openssl enc -aes-256-cbc -pbkdf2 -salt -out "$OUT" -pass env:FIELD_ENCRYPTION_KEY
  trap - ERR
done
find backups -name '*.enc' -mtime +14 -delete
echo "backup ok: backups/*-$STAMP.sql.gz.enc"
