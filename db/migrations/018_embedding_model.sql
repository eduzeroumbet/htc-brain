-- 018 — Modelo que gerou o embedding de cada trecho da base de conhecimento.
-- A busca vetorial (brain/tools/knowledge.py) só compara trechos do modelo atual (BAAI/bge-m3 local ou voyage-3); trechos
-- sem embedding ou de outro modelo entram pela busca por palavras até `make reembed-knowledge` recalcular.
-- Idempotente. Reverter (make migrate roda todo *.sql desta pasta, por isso o down fica aqui comentado):
--   ALTER TABLE knowledge_chunks DROP COLUMN IF EXISTS embedding_model;
ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS embedding_model text;
