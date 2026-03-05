# Gmail Cleanup — CHIMOCO Edition

O canivete suíço do Gmail. Organiza, prioriza, responde e limpa a caixa de entrada com IA.

---

## Requisitos

- Python 3.10+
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

## Ficheiros do projecto

| Ficheiro | Descrição |
|----------|-----------|
| `gmail_cleanup.py` | Script principal |
| `credentials.json` | Credenciais da app Google Cloud (partilhável) |
| `token.json` | **PESSOAL** — token de acesso ao teu Gmail |
| `action_log.json` | **PESSOAL** — histórico de acções |
| `gigs.db` | **PESSOAL** — base de dados do Gig Tracker |
| `APAGARDADOSPESSOAIS.py` | Script para preparar para partilha |

---

## ⚠️ Antes de partilhar com outra pessoa

**Corre este comando primeiro:**

```bash
python APAGARDADOSPESSOAIS.py
```

Isto apaga automaticamente os ficheiros com dados pessoais (`token.json`, `gigs.db`, `action_log.json`).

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
