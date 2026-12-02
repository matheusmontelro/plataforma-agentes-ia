# 9. WhatsApp: WAHA ou API oficial (Meta)

A plataforma fala com o WhatsApp por dois providers. Os dois coexistem no mesmo
código: quem opera escolhe, **por empresa**, qual deles envia e recebe.

| Provider | Como funciona | Precisa de | Use quando |
| --- | --- | --- | --- |
| `WAHA` | gateway auto-hospedado que conecta um número por QR Code | serviço WAHA rodando, sessão pareada | quiser independência da Meta, testar rápido ou usar número comum |
| `meta_cloud` | WhatsApp Cloud API oficial, envio pela Graph API | app na Meta, número verificado, WABA e webhook HTTPS | quiser operação oficial, com templates aprovados e SLA |

Os dois podem ficar ligados ao mesmo tempo, em empresas diferentes. Uma empresa
usa um provider por vez.

## Escolha na interface

1. Entre com um usuário administrador.
2. Abra **Conectar WhatsApp**.
3. Escolha a aba do provider:
   - **WAHA**: gere o QR Code e pareie o número.
   - **API oficial**: preencha as credenciais da Meta e valide a conexão.
4. A tela **Templates** (`/whatsapp/templates`) só aparece para o provider oficial.

A escolha fica gravada em `whatsapp_cloud_integrations` (provider oficial) e nas
colunas `waha_enabled`/`waha_session_name` de `companies` (WAHA). O envio passa
sempre por `backend/integrations/whatsapp_provider.py`, que resolve o provider
da empresa antes de chamar o serviço remoto.

## Variáveis de ambiente

As variáveis do WAHA já estão em [`04-configuracao.md`](04-configuracao.md).
Para o provider oficial, preencha no `backend/.env`:

| Variável | Obrigatória | Uso |
| --- | --- | --- |
| `META_WHATSAPP_APP_ID` | sim | identificador do app na Meta |
| `META_WHATSAPP_APP_SECRET` | sim | valida a assinatura `X-Hub-Signature-256` do webhook |
| `META_WHATSAPP_CONFIGURATION_ID` | sim | identificador da configuração usada no fluxo de conexão |
| `META_WHATSAPP_WEBHOOK_VERIFY_TOKEN` | sim | token de verificação do webhook; você inventa e repete na Meta |
| `META_WHATSAPP_CALLBACK_URL` | sim | URL pública do webhook, terminando em `/webhook/meta/whatsapp` |
| `META_WHATSAPP_CREDENTIALS_KEY` | sim | chave Fernet que cifra o token de acesso no banco |
| `META_WHATSAPP_GRAPH_API_VERSION` | não | versão da Graph API; padrão `v25.0` |
| `META_WHATSAPP_MEDIA_DIR` | não | diretório privado das mídias recebidas |

Gere a chave Fernet (e guarde fora do Git):

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

O token da Meta nunca é gravado em texto claro: ele vai para
`whatsapp_cloud_integrations.access_token_encrypted`, cifrado com essa chave.
Trocar a chave depois invalida as conexões já salvas — será preciso reconectar.

## Webhook na Meta

1. Publique o backend com HTTPS válido. O Facebook exige TLS para o callback.
2. No painel do app, aponte o callback para
   `https://seu-dominio/webhook/meta/whatsapp`.
3. Informe o mesmo valor de `META_WHATSAPP_WEBHOOK_VERIFY_TOKEN`.
4. Assine os campos de mensagem (`messages`) da conta do WhatsApp Business.

O endpoint `GET /webhook/meta/whatsapp` responde à verificação da Meta e o `POST`
valida a assinatura do corpo antes de processar. Requisições sem assinatura
válida são recusadas.

## Janela de 24 horas e templates

A Meta só aceita mensagem livre nas 24 horas seguintes à última mensagem do
cliente. Fora disso, o envio precisa ser um **template aprovado**.

- A janela é controlada em `meta_whatsapp_customer_windows`.
- Templates são criados e mantidos em **Templates** (`/whatsapp/templates`).
- O envio de template usa `send_template` do provider; texto livre continua em
  `send_text`.

Se a automação tentar enviar texto livre fora da janela, a Meta retorna erro e a
mensagem não sai. Cadastre o template antes de configurar o fluxo.

## O que não vem junto

O repositório não inclui app da Meta, número verificado, token de acesso,
templates aprovados, sessão WAHA pareada, mídias de clientes nem `.env`. Tudo
isso é criado e protegido na sua infraestrutura.

## Problemas comuns

| Sintoma | Causa provável | Correção |
| --- | --- | --- |
| webhook responde 403 na verificação | `META_WHATSAPP_WEBHOOK_VERIFY_TOKEN` diferente do painel | iguale os valores e republique |
| `Credenciais da Cloud API incompletas` | faltou variável obrigatória no `.env` | preencha as seis obrigatórias e reinicie |
| erro de chave inválida ao conectar | `META_WHATSAPP_CREDENTIALS_KEY` ausente ou não é Fernet | gere uma chave nova e reconecte |
| envio recusado fora da janela | texto livre após 24h | envie um template aprovado |
| mídia recebida não abre | `META_WHATSAPP_MEDIA_DIR` fora de `APP_DATA_DIR` | aponte para um diretório gravável dentro da raiz de dados |
| WAHA deixou de enviar | outra empresa assumiu o mesmo número | um número pertence a uma empresa por vez |
