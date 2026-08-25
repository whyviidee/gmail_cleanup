# Gmail Cleanup — CHIMOCO Edition v3

O canivete suíço do Gmail. Organiza, prioriza, responde e limpa a caixa de entrada.
Sender Rules + Subject Patterns + IA (fallback) + Learning Mode.

---

## Requisitos

- Python 3.11+
- Conta Google (Gmail)
- Chave OpenAI (para as funcionalidades de IA)

### Instalar dependências

```bash
pip install google-auth google-auth-oauthlib google-auth-httplib2 google-api-python-client openai
```

---

## Primeiro uso

```bash
python gmail_cleanup.py
```

No menu, escolhe **S — Setup & Onboarding** e segue as instruções:
1. Cola a tua chave OpenAI
2. Faz login no Gmail (abre o browser)
3. Pronto — todos os comandos ficam disponíveis

---

## Comandos disponíveis

| Comando | O que faz |
|---------|-----------|
| `1` | Organizar emails em categorias coloridas |
| `2` | Classificar prioridade (Needs Reply / Action / FYI) |
| `3` | Gerar rascunhos de resposta automática |
| `4` | Encontrar newsletters para cancelar subscrição |
| `5` | Resumo semanal de newsletters (Digest) |
| `6` | Marcar contactos VIP com estrela automática |
| `7` | Arquivar emails informativos antigos (+3 meses) |
| `8` | Detectar e limpar emails duplicados |
| `9` | Verificar emails suspeitos (Phishing / Scam) |
| `10` | Relatório mensal do email |
| `G` | Gig Tracker — agrupar emails de trabalho por cliente |
| `C` | Limpar labels antigos que não usamos |
| `R` | Reset labels (limpar tags para reanalisar) |
| `A` | Combo: Organizar → Prioridade → Respostas |
| `U` | Undo — reverter acções anteriores |
| `S` | Setup & Onboarding |
| `Q` | Sair |

---

## Como funciona (v3)

Pipeline de 4 fases para cada email:

1. **Sender Rules** (`sender_rules.json`) — regras fixas por domínio/email. Bypass total à IA. 150+ domínios mapeados.
2. **Subject Patterns** (`subject_patterns.json`) — regex no subject para prioridade automática (pagamentos falhados, OTPs, resets, etc.).
3. **IA** (OpenAI gpt-4o-mini) — fallback inteligente para emails sem regra. 8 workers paralelos.
4. **Learning Mode** — quando a IA classifica, guarda o domínio no `sender_rules.json` para próxima vez não precisar de IA.

### Extras automáticos

- **Auto-archive temporal** — códigos de verificação >24h, alertas login >3d → arquivo automático
- **Gambling blacklist** — casinos/apostas detectados → spam directo
- **Prioridade inline** — regras determinísticas aplicam categoria + prioridade numa só passagem

### Categorias

| Label | Descrição |
|-------|-----------|
| 📰 Newsletters | Newsletters e digests |
| 🛒 Promos & Ofertas | Promos, descontos, marketing |
| 💼 Trabalho | Emails profissionais |
| 🏦 Finanças & Bancos | Bancos, pagamentos, facturas |
| 🔔 Notificações & Alertas | Alertas de sistema, segurança |
| 👤 Pessoal | Emails pessoais |
| 🛠️ Dev & Tech | Ferramentas dev, APIs, hosting |
| 📋 Contas & Serviços | Contas online, subscrições |
| ✈️ Viagens & Booking | Voos, hotéis, reservas |

### Prioridades

| Label | Significado |
|-------|-------------|
| ⚡ Needs Reply | Precisa de resposta |
| 📌 Needs Action | Precisa de acção (pagamento, etc.) |
| ℹ️ FYI Only | Só informativo |

---

## Ficheiros do projecto

| Ficheiro | Descrição |
|----------|-----------|
| `gmail_cleanup.py` | Script principal (~2600 linhas) |
| `updategmail.py` | Processar emails novos rapidamente |
| `sender_rules.json` | Regras por domínio/email — 150+ regras (partilhável como template) |
| `subject_patterns.json` | Regras por padrão de subject — 10 patterns (partilhável) |
| `credentials.json` | Credenciais da app Google Cloud (partilhável) |
| `token.json` | **PESSOAL** — token de acesso ao teu Gmail |
| `user_config.json` | **PESSOAL** — perfil do utilizador |
| `action_log.json` | **PESSOAL** — histórico de acções |
| `APAGARDADOSPESSOAIS.py` | Script para preparar para partilha |

---

## Performance (benchmarks reais)

Testado com ~3500 emails:
- **~2850 classificados por regras** (0 chamadas IA, 0 erros)
- **~500 classificados por IA** (gpt-4o-mini, ~$0.03)
- **~36 spam** enviados para lixo automaticamente
- **~800+ arquivados** (promos, newsletters velhas, surveys)
- **Tempo médio por batch de 500:** ~30s (regras) / ~3min (com IA)

---

## ⚠️ Antes de partilhar com outra pessoa

**Corre este comando primeiro:**

```bash
python APAGARDADOSPESSOAIS.py
```

Isto apaga automaticamente os ficheiros com dados pessoais (`token.json`, `action_log.json`, `user_config.json`).

Depois podes copiar/zipar a pasta à vontade — não ficam dados teus.

### A outra pessoa depois só precisa de:
1. Instalar as dependências (ver acima)
2. Correr `python gmail_cleanup.py`
3. Fazer Setup (comando **S**) com as credenciais dela

Cada utilizador tem a sua própria base de dados e o seu próprio acesso Gmail. Nada é partilhado.

---

## Credenciais Google (credentials.json)

O `credentials.json` vem do Google Cloud Console e representa a *aplicação* (não o utilizador). Podes partilhá-lo — não dá acesso ao teu Gmail, só identifica a app.

Se a outra pessoa quiser usar as suas próprias credenciais Google:
1. Vai a [console.cloud.google.com](https://console.cloud.google.com)
2. Cria um projecto
3. Activa a Gmail API
4. Cria credenciais OAuth 2.0 (Desktop app)
5. Faz download do JSON e renomeia para `credentials.json`
