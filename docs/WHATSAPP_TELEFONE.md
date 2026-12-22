# WhatsApp da Huda no telefone (Evolution API)

A WhatsApp Cloud API da Meta não entrega para alguns países (erro 130497, confirmado para o Brasil). Por isso a Huda
pode atender por um número de WhatsApp conectado num celular, como um aparelho conectado (WhatsApp Web multi-device),
usando a Evolution API (Baileys). A Cloud API continua no código e volta com uma troca de variável.

## Como funciona

- O serviço `evolution` do `docker-compose.yml` mantém a sessão do WhatsApp Web. Ele não tem porta aberta no host: só o
  cérebro fala com ele, em `http://evolution:8080`. Os dados da sessão ficam no volume `evolution_instances` e no
  database `evolution` do postgres do compose.
- Mensagem recebida: a Evolution chama `POST /webhooks/evolution?token=...` no cérebro. O canal
  `brain/channels/whatsapp_phone.py` converte para o mesmo evento do canal da Cloud API (canal `whatsapp`), então a Huda
  responde pelo mesmo caminho, com a mesma persona e as mesmas regras. Grupos, status, canais e mensagens enviadas pelo
  próprio celular são ignorados. Áudio é transcrito como hoje. Mensagem vinda de anúncio (Click to WhatsApp) guarda a
  origem do anúncio no lead.
- Resposta: o despachante do WhatsApp (`brain/channels/__init__.py`, `whatsapp_send`) manda pela Evolution quando
  `WA_TRANSPORT=phone` e pela Cloud API quando `WA_TRANSPORT=cloud`. Isso vale também para os alertas da equipe e do CEO.
  Antes de responder, a Huda aparece como "digitando" por um instante.
- Responde pelo canal de origem: cada mensagem recebida pelo telefone grava no Redis a marca `wa_phone:via:<número>`
  (valor `phone`, 30 dias, renovada a cada mensagem) e o evento inbound leva `"transport": "phone"`. Com a marca, a
  resposta para esse número sai pelo telefone mesmo com `WA_TRANSPORT=cloud`, e a trava do Brasil não se aplica a ela
  (`whatsapp_phone.route_phone`). Se o cliente escrever depois pelo número oficial (Cloud API), a marca é apagada e ele
  volta a receber pela Cloud API. Redis fora do ar: vale só o transporte global. O transporte global e o padrão não mudam.
- A trava do Brasil (`WA_BR_DELIVERY_ENABLED`, `WA_BR_BLOCK_SCOPE`, erro 130497) é da Cloud API. Com o telefone ela
  não se aplica: números +55 recebem normalmente.
- Template da Cloud API não existe no telefone: se a mensagem tiver texto, sai o texto; se não tiver, nada sai e fica
  registrado no log.
- Se a conexão cair, o cérebro envia um alerta (severidade alta) e a tela do dashboard mostra o estado.

## Variáveis (.env)

| Variável | Para que serve |
| --- | --- |
| `WA_TRANSPORT` | `cloud` (padrão, Cloud API) ou `phone` (telefone pela Evolution) |
| `EVOLUTION_URL` | endereço da Evolution na rede do compose (padrão `http://evolution:8080`) |
| `EVOLUTION_API_KEY` | chave da Evolution (header `apikey`); a mesma vai para o serviço `evolution`. Gere com `openssl rand -hex 32` |
| `EVOLUTION_INSTANCE` | nome da instância (padrão `huda`) |
| `EVOLUTION_WEBHOOK_TOKEN` | token que a Evolution manda no webhook. Vazio = a rota recusa tudo. Gere com `openssl rand -hex 32` |
| `HUDA_PHONE_NUMBER` | número público da Huda no telefone, com DDI (só exibição) |

## Ligar pela primeira vez

1. Preencha no `.env`: `EVOLUTION_API_KEY`, `EVOLUTION_WEBHOOK_TOKEN`, `HUDA_PHONE_NUMBER` e `WA_TRANSPORT=phone`.
2. Crie o database da Evolution (uma vez; pode repetir sem problema): `make evolution-db`.
3. Suba a Evolution e recrie o cérebro: `docker compose up -d evolution` e depois `make restart`.
4. Na partida, o cérebro cria a instância `huda` (se ainda não existir) e aponta o webhook dela para
   `http://brain:8000/webhooks/evolution`. Se a Evolution ainda estiver subindo, ele tenta de novo algumas vezes.
   Veja `wa_phone_setup_ok` em `make logs`.

## Conectar o telefone pela tela do dashboard

Abra `https://<seu domínio>/dashboard/whatsapp-telefone` (mesmo login do dashboard; também há o link
"WhatsApp no telefone" no menu). A tela mostra o estado da conexão, o número conectado e o QR Code, e atualiza sozinha
a cada 20 segundos.

- Por QR Code: no celular, WhatsApp > Aparelhos conectados > Conectar aparelho, e aponte a câmera para o QR da tela.
- Por código: informe o número do celular com DDI e clique em "Gerar código". No celular, WhatsApp > Aparelhos
  conectados > Conectar aparelho > Conectar com número de telefone, e digite o código de 8 caracteres.
- "Reiniciar conexão" reconecta a sessão sem apagar nada. A tela não tem botão de apagar instância nem de logout.

## Pelo HTC OS (painel da High Class)

O HTC OS chama as rotas de máquina com `Authorization: Bearer <HTC_OS_HUB_TOKEN>` (o mesmo token de
`/webhooks/htc-os/reply`; sem token configurado o Bearer não vale). O login do dashboard continua valendo nelas, e
nenhuma outra rota do dashboard aceita o Bearer.

- `GET /api/whatsapp-telefone/status`: estado, QR, `transport` efetivo e `transport_source` (`painel` ou `ambiente`).
  Com transporte `phone` e a instância ausente na Evolution, cria a instância e aponta o webhook (idempotente).
- `POST /api/whatsapp-telefone/pairing-code` `{"number": "5511…"}` e `POST /api/whatsapp-telefone/restart`.
- `POST /api/whatsapp-telefone/transport` `{"transport": "phone"|"cloud"}`: grava a escolha no Redis
  (`wa_phone:transport`, sem expiração), que vence `WA_TRANSPORT` sem reiniciar o cérebro. `phone` só com a instância
  conectada (estado `open`); senão 409 `{"error": "telefone_desconectado"}`. Se a conexão cair com `phone` escolhido no
  painel, o transporte continua `phone` (não troca sozinho) e sai o alerta alto de desconexão.

## Voltar para a Cloud API

Se o transporte foi escolhido pelo HTC OS, volte por lá (`{"transport": "cloud"}`): a escolha do painel vence o `.env`.
Se veio do ambiente:

1. No `.env`, troque para `WA_TRANSPORT=cloud`.
2. Recrie o cérebro: `make restart` (o `docker compose restart` não relê o `.env`).

A partir daí as respostas saem pela Cloud API e a trava do Brasil volta a valer. O serviço `evolution` pode continuar
de pé; ele não envia nada sozinho.

## Cuidados

- Use um número dedicado para a Huda, com o WhatsApp Business instalado no celular. Não use número pessoal.
- Mantenha o celular ligado, carregado e conectado à internet. Se ele ficar muitos dias sem internet, o WhatsApp
  desconecta os aparelhos conectados e é preciso ler o QR Code de novo.
- Não desconecte o aparelho "High Class" na lista de Aparelhos conectados do celular.
- WhatsApp no telefone não é a API oficial da Meta: evite disparos em massa para não ter o número bloqueado.
