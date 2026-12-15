# 💰 Willu - Finanças Pessoais

Aplicação web de finanças pessoais com foco em **projeção de saldo futuro** e **conciliação inteligente de extratos bancários**.

## ✨ Funcionalidades

- 📊 **Dashboard consolidado** — Todas as contas por padrão, com filtro multisseleção (por conta pai/subconta); cards de saldo atual, **saldo livre** (saldo − faturas em aberto), previsão do fim do mês e dias negativos; gráfico/lista de projeção diária
- 🏦 **Contas pai e subcontas** — Cada conta (ex: Nubank) agrupa **conta corrente** e **cartão de crédito**
- 💳 **Cartão de crédito** — Importação via Pluggy (compras, pendentes e parcelas futuras), painel com gasto no ciclo, pagamentos antecipados, restante a pagar e uso do limite
- 🏷️ **Gastos por categoria** — Ranking com barras e % (data da compra, corrente + cartão, sem pagamentos de fatura); clique filtra a lista de transações do dashboard
- 📅 **Calendário Financeiro** — Visão mensal com alertas para dias negativos ou de alto impacto
- 🔮 **Projeção Inteligente** — Transações fixas repetem mensalmente, recorrentes projetam parcelas restantes, variáveis usam média mensal histórica
- 🎛️ **Gerenciar projeções** — Ocultar séries automáticas, incluir projeções manuais (única, mensal ou anual), ajustar valores e revisar **sugestões da IA** (aprovar/reprovar com motivo; a IA lembra das decisões)
- ➕ **Entrada Rápida** — FAB (Floating Action Button) para cadastro ágil de transações
- 📂 **Importação de Extratos** — Suporte para arquivos `.ofx` e `.csv` com detecção de duplicatas
- 🧠 **Conciliação Inteligente** — Motor de matching: Dicionário → Fuzzy → Palavras-chave
- 🔄 **Aprendizado Contínuo** — Cada confirmação alimenta o dicionário para automatizar futuras importações
- 🤖 **Classificação por IA local (Ollama)** — Linhas sem match recebem sugestão de categoria do modelo de decisão `d1-omni:600m`, sempre revisável
- 💬 **Chat financeiro** — Página `/chat` para conversar com o modelo local sobre suas finanças
- 🌙 **Dark Mode** — Toggle com persistência em `localStorage` e detecção automática da preferência do sistema
- 🏷️ **Classificação por Natureza** — Fixa, Recorrente, Variável e Esporádica (com comportamento diferente na projeção)
- 📦 **Parcelas** — Suporte a transações parceladas com controle de parcela atual e total

## 🛠 Stack Tecnológica

| Componente | Tecnologia |
|-----------|-----------|
| Backend | Python 3.11 · FastAPI |
| Banco de Dados | PostgreSQL 16 |
| ORM | SQLAlchemy 2.0 (async) |
| Migrations | Alembic |
| Frontend | Jinja2 · HTMX · Tailwind CSS (CDN) |
| Gráficos | Chart.js |
| Testes | pytest · pytest-asyncio · httpx |
| Conciliação | thefuzz (fuzzy matching) · ofxparse |

## 🚀 Instalação e Setup

### Opção A — Docker (recomendado) 🐳

Pré-requisitos: Docker e Docker Compose.

```bash
cd willu
docker compose up --build -d
```

> **WSL sem Docker Desktop:** se o daemon não estiver ativo é possível que receba a seguinte mensagem de erro:
> ```bash
> Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?
> ```
> Caso isso ocorra, inicie-o manualmente:
> ```bash
> sudo dockerd --iptables=false &
> ```

Isso sobe automaticamente:
- **PostgreSQL 16** com banco `willu_financas` pronto
- **App FastAPI** com seed de categorias e uvicorn

Acesse: **http://localhost:8000**

Para verificar status:
```bash
docker compose ps
docker compose logs app --tail 30
```

Para parar:
```bash
docker compose down
```

Para parar e apagar dados do banco:
```bash
docker compose down -v
```

---

### Opção B — Local (dev)

Pré-requisitos: Python 3.11+ e PostgreSQL 14+.

#### 1. Instalar dependências

```bash
cd willu
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

#### 2. Configurar banco de dados

Crie o banco no PostgreSQL:

```sql
CREATE DATABASE willu_financas;
```

Copie e edite as variáveis de ambiente:

```bash
cp .env.example .env
# Edite .env com suas credenciais do PostgreSQL
```

#### 3. Rodar migrations

```bash
alembic upgrade head
```

Ou, no modo desenvolvimento, as tabelas são criadas automaticamente no startup.

#### 4. Popular dados iniciais (categorias)

```bash
python -m scripts.seed
```

> O seed é idempotente e cria 24 categorias iniciais (Receitas + Despesas classificadas por natureza).

#### 5. Rodar a aplicação

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Acesse: **http://localhost:8000**

## Pluggy Connect

Configure `PLUGGY_CLIENT_ID` e `PLUGGY_CLIENT_SECRET` com suas credenciais reais no ambiente do servidor ou no arquivo local `.env`. Nunca inclua essas credenciais no frontend ou no controle de versão. Reinicie a aplicação após alterar as variáveis; no Docker, recrie o serviço `app` para receber os novos valores.

A página **Contas** tem o botão **Conectar banco**, que abre o Pluggy Connect e inclui instituições sandbox. Após a conexão, a conta corrente (`BANK`) e o cartão de crédito (`CREDIT`) em reais são importados como subcontas de uma mesma conta pai, nomeada pelo conector (ex: *Nubank*) e identificada pelo `itemId`. A conta corrente recebe o saldo como saldo inicial; o cartão guarda limite, limite disponível, fatura em aberto (`balance`, já abatida de pagamentos antecipados), fechamento e vencimento (`creditData`). Contas já importadas não são duplicadas; moedas estrangeiras não são importadas.

Em uma subconta Pluggy sem lançamentos existentes, **Importar transações** importa uma única vez as transações em reais disponíveis. Na conta corrente, só as liquidadas entram e o saldo inicial é recalculado para preservar o saldo bancário. No cartão, o sinal é invertido (gasto = negativo), pendentes entram marcadas como *Pendente* e parcelas futuras entram como Projetadas. Datas usam UTC; se a data local do servidor for diferente da data UTC, a importação aguarda até que coincidam. O histórico disponibilizado pode ser incompleto, e saldos anteriores à primeira transação importada não são garantidos. Uma conexão em sincronização pode exigir nova tentativa. Contas reais ainda não são suportadas.

**Pagamentos de fatura** (inclusive antecipados) são marcados como **transferência** dos dois lados: o crédito no cartão (`operationType`/descrição) e o débito na corrente (palavras-chave ou pareamento por valor ±3 dias com o pagamento no cartão da mesma conta pai). Transferências ficam fora de gastos, categorias e da IA; o toggle *Transferência entre contas próprias* no formulário da transação corrige casos não detectados.

**Sincronização automática**: após a importação inicial, a seção *Sincronização automática* da página **Contas** lê periodicamente as novas transações liquidadas (padrão: 1x/dia às 07:00 BRT; configurável por horários diários ou intervalo em horas, com botão *Sincronizar agora*). Cada transação nova é conciliada com uma Projetada da mesma conta (data ±3 dias, valor ±5%, mantendo a categoria dela) ou criada como Executada e categorizada pela IA; o saldo inicial é recalculado para bater com o saldo do banco. Cada sincronização também procura **contas e cartões novos** nos bancos já conectados (ex.: o cartão de um banco conectado antes do suporte a cartões) e faz a importação inicial deles; uma subconta cadastrada à mão no mesmo banco, do mesmo tipo e sem lançamentos, é vinculada à da Pluggy em vez de duplicada. As transações dessa importação inicial ficam para o botão *Categorizar pendentes*, que mostra uma barra de progresso (processadas de total, %, categorizadas/sem categoria e tempo restante estimado) atualizada a cada 2 s, com botão *Cancelar* (para após a transação atual, mantendo o que já foi categorizado). A Pluggy atualiza os dados do banco cerca de 1x por dia. O agendador roda dentro do processo web (`SYNC_SCHEDULER_ENABLED`); use um único worker do Uvicorn.

Para bancos existentes, execute `alembic upgrade head` antes de iniciar a versão atualizada (o `entrypoint.sh` faz isso no Docker).

O frontend pode enviar `POST /api/connect-token` com JSON `{"clientUserId": "identificador-do-usuario"}` (ou `{}` sem identificador). A resposta contém apenas `{"accessToken": "..."}`, para iniciar o Pluggy Connect. O token expira em 30 minutos; solicite um novo para cada conexão.

O aplicativo não possui autenticação própria: proteja o acesso à aplicação e a esse endpoint antes de expô-los em uma rede não confiável.

## 🤖 IA local (Ollama)

Opcional e desligada por padrão. O serviço `ollama` do `docker-compose.yml` mantém até 2 modelos carregados (limite de 3 GB de RAM): `qwen2.5:1.5b-instruct` para o chat e `d1-omni:600m` (modelo de decisão, endpoint `/v1/systemone`, requer Ollama ≥ 0.35) para categorizar transações.

```bash
# no .env: OLLAMA_ENABLED=true
docker compose up -d
```

O próprio serviço `ollama` baixa os modelos (`OLLAMA_MODEL` e `OLLAMA_CLASSIF_MODEL`) na subida; o download fica salvo no volume `ollama` (só baixa de novo se o modelo mudar).

- **Categorização**: antes de chamar a IA, o app consulta o **histórico manual** — se você já categorizou o mesmo estabelecimento sempre da mesma forma, reaproveita (`🤖 100%`, sem IA). Caso contrário, o d1-omni escolhe entre as categorias do tipo (nomes repetidos com naturezas diferentes viram **uma única opção**) ou "nenhuma", recebendo pistas do estabelecimento (`Ifd*` = iFood, Uber, QuintoAndar, IOF…), meio (corrente/cartão), parcelamento, categoria da Pluggy e até 5 exemplos parecidos que você categorizou. A natureza é resolvida depois: compra parcelada (`x/y`) → variante Recorrente; senão pelo histórico ou por uma pergunta extra ao modelo. Abaixo de `OLLAMA_CLASSIF_MIN_CONF` (0.6) a transação fica sem categoria. Categorias aplicadas automaticamente exibem `🤖 NN%`. Na página Contas, *Categorizar pendentes* processa transações sem categoria e *♻️ Reclassificar IA* refaz as categorias aplicadas pela IA (as manuais nunca mudam).
- **Importação**: só linhas sem match (`❓ Nova`) são enviadas ao modelo; o resultado aparece como `🤖 IA` e precisa ser confirmado. Se o Ollama falhar/estourar o timeout, a importação segue normalmente sem categoria.
- **Chat** (`/chat`): o app calcula um resumo (saldos, resumo mensal, categorias, projeções) e o envia como contexto; o modelo não faz as contas. Respostas em CPU levam alguns segundos.

## 🧪 Testes

```bash
pytest tests/ -v
```

**332 testes passando:**

| Arquivo | Testes | Escopo |
|---------|--------|--------|
| `test_api.py` | 72 | Integração HTTP — contas pai/subcontas, categorias, transações (toggle transferência), dashboard, importação, Pluggy |
| `test_projecao.py` | 48 | Projeção de saldo — fixas, recorrentes, variáveis (média), esporádicas, caixa consolidado com faturas |
| `test_schemas.py` | 28 | Validação Pydantic — campos obrigatórios, defaults, rejeição de inválidos |
| `test_importacao.py` | 21 | Parser CSV/OFX — encoding, delimitadores, formatos de data, detecção |
| `test_conciliacao.py` | 18 | Motor conciliação — dicionário, fuzzy, palavras-chave, prioridades |
| `test_models.py` | 18 | Models — `valor_efetivo`, `repr`, enums (incluindo Esporádica) |
| `test_ollama.py` | 49 | Classificador d1-omni (`/v1/systemone`), memória manual, pistas, natureza e chat (Ollama mockado) |
| `test_sincronizacao.py` | 45 | Agendador, sync Pluggy incremental (corrente e cartão, descoberta de contas novas), categorização por IA (com progresso, cancelamento e reclassificação), rotas do painel |
| `test_fatura.py` | 16 | Ciclos de fatura, projeção de faturas no vencimento (pagamentos e projetadas), resumo do cartão |
| `test_transferencias.py` | 6 | Detecção e pareamento de pagamentos de fatura |
| `test_dashboard.py` | 11 | Seleção de contas, saldo livre, ranking de categorias, lista paginada, partials multi-conta |
| `test_sugestoes_projecao.py` | 29 | Sugestões da IA: candidatos, filtro de memória, curadoria do modelo, fallback sem Ollama, tools do chat |

> Testes unitários usam funções `_sync` (sem banco). Testes de integração usam SQLite in-memory via fixtures do `conftest.py`.

## 📁 Estrutura do Projeto

```
willu/
├── app/
│   ├── main.py                  # Entrypoint FastAPI, lifespan cria tabelas
│   ├── config.py                # Settings via pydantic-settings + .env
│   ├── database.py              # Engine async + sessionmaker + Base + get_db
│   ├── models/
│   │   ├── conta.py             # GrupoConta (pai) + Conta (subconta: corrente/cartão)
│   │   ├── categoria.py         # Categoria (id, nome, tipo, natureza) + enums
│   │   ├── transacao.py         # Transacao (ciclo Projetada→Executada) + parcelas
│   │   └── dicionario_conciliacao.py  # Aprendizado de conciliação
│   ├── schemas/                 # Schemas Pydantic (Create, Update, Read)
│   ├── routers/
│   │   ├── dashboard.py         # GET / (dashboard), /api/projecao, /api/calendario, /api/dashboard/transacoes
│   │   ├── projecoes.py         # /api/projecoes: painel, ocultar, projeções manuais, sugestões da IA e memória
│   │   ├── contas.py            # CRUD /contas/ (subcontas) + /contas/grupos (contas pai)
│   │   ├── categorias.py        # CRUD /categorias/ + /categorias/options
│   │   ├── transacoes.py        # CRUD /transacoes/ + modal form
│   │   ├── importacao.py        # /importacao/ + upload + confirmar + confirmar-todas
│   │   └── chat.py              # /chat/ + /chat/enviar (background + polling)
│   ├── services/
│   │   ├── projecao.py          # Projeção inteligente (fixas, recorrentes, variáveis por média), multi-conta, ajustes do usuário
│   │   ├── sugestoes_projecao.py # Sugestões da IA: candidatos do histórico, memória de decisões, curadoria do modelo
│   │   ├── fatura.py            # Ciclos de fatura, faturas no vencimento, resumo do cartão
│   │   ├── transferencias.py    # Pagamentos de fatura como transferência
│   │   ├── dashboard.py         # Filtro de contas, gastos por categoria/natureza, lista paginada
│   │   ├── contas.py            # Contas pai/subcontas
│   │   ├── conciliacao.py       # Motor 3 camadas (dicionário → fuzzy → palavras-chave)
│   │   ├── importacao.py        # Parser OFX/CSV + detecção de formato
│   │   ├── ollama.py            # Cliente Ollama (semáforo 1 inferência por vez)
│   │   ├── classificador_llm.py # 4º fallback da conciliação via LLM
│   │   └── chat_financeiro.py   # Contexto financeiro + mensagens do chat
│   └── templates/
│       ├── base.html            # Layout: navbar, FAB, modal, dark mode toggle
│       ├── dashboard.html       # Cards resumo + gráfico + calendário + seletor de dias
│       ├── transacoes.html      # Filtros por botões (mês + conta) + lista HTMX
│       ├── categorias.html      # Form inline + tabela
│       ├── contas.html          # Form inline + grid cards
│       ├── importacao.html      # Upload + box explicativo
│       └── partials/            # Fragmentos HTML para HTMX swap
├── tests/
│   ├── conftest.py              # Fixtures: SQLite in-memory + AsyncClient
│   ├── test_api.py              # 40 testes integração HTTP
│   ├── test_schemas.py          # 22 testes validação Pydantic
│   ├── test_models.py           # 17 testes models
│   ├── test_projecao.py         # 45 testes projeção
│   ├── test_conciliacao.py      # 19 testes conciliação
│   └── test_importacao.py       # 21 testes importação
├── alembic/                     # Migrations
├── scripts/
│   └── seed.py                  # 24 categorias iniciais (idempotente)
├── .github/
│   └── copilot-instructions.md  # Convenções de desenvolvimento
├── Dockerfile                   # Multi-stage build (python:3.11-slim)
├── docker-compose.yml           # App + PostgreSQL 16
├── entrypoint.sh                # Wait-for-db + seed + uvicorn
├── requirements.txt
├── alembic.ini
└── .env.example
```

## 📋 Modelo de Dados

- **Contas pai** (`grupos_conta`) — Agrupam subcontas de uma instituição (`nome`, `pluggy_item_id`)
- **Contas** (subcontas) — `tipo` (`Conta corrente`/`Cartão de crédito`), `saldo_inicial` (corrente) e dados do cartão (`limite`, `dia_fechamento`, `dia_vencimento`, `fatura_aberta`…)
- **Categorias** — Classificação com tipo (`Receita`/`Despesa`) e natureza (`Fixa`/`Recorrente`/`Variável`/`Esporádica`)
- **Transações** — Registros financeiros com ciclo de vida (`Projetada` → `Executada`), parcelas opcionais (`parcela_atual`, `total_parcelas`), `descricao_banco`, `transferencia` e `pluggy_pendente`
- **Dicionário de Conciliação** — Mapeia descrições bancárias para categorias (aprendizado automático)

## 🔄 Ciclo de Vida das Transações

1. **Projetada** → Transação futura baseada em regras (afeta linha pontilhada do gráfico)
2. **Executada** → Transação real confirmada via extrato (valor exato do banco)

## 🔮 Projeção Inteligente

O sistema gera transações virtuais futuras com base na natureza da categoria:

| Natureza | Comportamento na Projeção |
|----------|--------------------------|
| **Fixa** | Repete mensalmente no mesmo dia, indefinidamente |
| **Recorrente** | Projeta parcelas restantes com base em `parcela_atual` / `total_parcelas` |
| **Variável** | Projeta no dia 15 de cada mês futuro usando a **média mensal histórica** da categoria |
| **Esporádica** | **Não projeta** — gastos imprevisíveis/únicos |

O horizonte de projeção é configurável no dashboard (30, 60, 90, 180 dias ou 1 ano).

Ajustes automáticos: transferências entre contas próprias não geram projeção; Fixas da mesma categoria que se alternam (a descrição mudou) viram uma série só; Fixas sem lançamento real no mês atual nem nos 2 anteriores ficam pausadas; médias usam o nome da categoria.

### Gerenciar projeções

No card **Projeção de Saldo**, o menu **⋯** de cada item da lista e o painel **Gerenciar projeções** permitem:

- **Não projetar mais** uma série automática (fixa, parcelada ou média) — reversível pelo aviso "Desfazer" ou pela chave liga/desliga do painel.
- **Ajustar valor**: cria uma projeção manual no lugar da automática (excluir a manual devolve a automática).
- **+ Nova projeção**: entrada ou saída única, mensal ou anual (sem fim, até uma data ou N vezes), com prévia das datas. Em cartão, entra na fatura.
- **✨ Sugestões da IA** (botão no painel ou pedindo no chat): o app encontra no histórico o que a projeção não cobre (gastos anuais, assinaturas em categoria não projetada, parcelas sem série) e o modelo escolhe e explica até 5. Pendentes **não entram no saldo** — aparecem como prévia (linha tracejada no gráfico). Aprovar cria uma projeção manual; reprovar aceita um motivo ("Não se repete" e "Cancelei" bloqueiam de vez; os demais só voltam se o valor mudar mais de 20% ou após 6 meses). A **Memória da IA** lista as decisões e permite esquecer uma.

### Cartão de crédito: caixa × competência

- **Caixa (saldo/projeção)** — só contas correntes têm saldo. Compras no cartão não mexem no caixa: a fatura em aberto sai na data de vencimento atual; parcelas futuras e projeções (fixas/variáveis) lançadas no cartão saem no vencimento da fatura do ciclo em que caem (compra no dia do fechamento vai para a fatura seguinte). Cartão manual: soma das transações de cada ciclo.
- **Competência (gastos)** — compras do cartão e da corrente contam na data da compra, por categoria, sem transferências.

## 🧠 Motor de Conciliação

Ao importar um extrato, cada linha passa por 3 etapas:

1. **Dicionário Histórico** — Match exato com descrições já mapeadas (100% automático)
2. **Fuzzy Matching** — Busca transações projetadas por data (±3 dias) e valor (±5%)
3. **Palavras-chave** — Compara descrição com nomes de categorias via similaridade de texto

Cada confirmação alimenta o dicionário para automatizar importações futuras! 🎯

## 🏗 Decisões de Arquitetura

- **HTML over the wire** — Jinja2 + HTMX em vez de SPA. Partials retornam fragmentos HTML.
- **CDN para CSS/JS** — Tailwind e Chart.js via CDN, sem build step.
- **Funções `_sync`** — Cada serviço expõe versão síncrona para testes unitários sem banco.
- **Despesas como valores negativos** — Armazenadas como negativos no banco; o form converte automaticamente.
- **Hot-reload com Docker** — Volume `./app:/app/app` + `--reload` reflete mudanças sem rebuild.
- **Entrypoint com wait-for-db** — Socket Python aguarda PostgreSQL antes de seed e uvicorn.
