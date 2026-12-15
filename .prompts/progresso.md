# 📋 Willu — Registro de Progresso

> Última atualização: gerenciar projeções (ocultar, manuais, ajustar valor) + sugestões da IA com memória
> Propósito: Servir de contexto para LLMs nas próximas iterações de desenvolvimento.

## Atualização: Gerenciar projeções + sugestões da IA com memória

- **Correções na origem** (`services/projecao.py`, agora organizado em `series_sync` → `datas_serie_sync` → `_gerar_virtuais`):
  - Transferências (`transferencia=True`) não geram projeção também na conta corrente (antes só no cartão).
  - Fixas da mesma conta+categoria a até 5 dias são **mescladas** quando a antiga parou antes da nova começar, a nova já se repetiu (2+ meses) e a antiga não lançou no mês atual (só a mais recente projeta) — resolve o aluguel triplicado quando a descrição muda sem engolir uma Fixa ativa. Ocultar vale pela chave da série exibida.
  - Fixa sem lançamento real no mês atual nem nos 2 anteriores fica **pausada** (`MESES_PARA_PAUSAR_FIXA`).
  - Média variável usa o **nome da categoria** (`categoria_nome` em `_transacao_para_dict`).
  - Cada virtual carrega `serie = {chave, tipo, rotulo}`; chaves: `fixa:<cat>:<desc normalizada>`, `recorrente:<cat>:<desc>`, `media:<cat>`.
- **Novos models** (`models/projecao.py`, migração `a1c3e5f7b9d2`): `ProjecaoOculta` (conta+chave), `ProjecaoManual` (única/mensal/anual; repetições ou data final; `substitui_chave` do "Ajustar valor"; `sugestao_id`), `SugestaoProjecao` (é a **memória** da IA: status Pendente/Aprovada/Reprovada, motivo, comentário, `esquecida`). FKs de conta com `ON DELETE CASCADE`.
- `calcular_projecao(..., incluir_sugestoes=False)` aplica ocultas e manuais em todas as telas; com `incluir_sugestoes` (dashboard e lista) as sugestões pendentes entram só em `saldo_com_sugestoes`/`mov_sugestoes` — saldo oficial, cards e dias negativos não mudam. Manual/sugestão em cartão entra na fatura (sugestão vira a diferença na fatura).
- **Router `routers/projecoes.py`** (`/api/projecoes`): painel, ocultar/reativar, CRUD de manual (form novo/editar/ajustar valor), pedir sugestões (job em background + polling), aprovar, reprovar (motivo + comentário), desfazer, esquecer/lembrar decisão. Ações respondem com `HX-Trigger` `projecaoAtualizada` + `willuToast` (com "Desfazer") e fazem **commit antes de responder** (o navegador recarrega a projeção logo em seguida).
- **Sugestões** (`services/sugestoes_projecao.py`): candidatos determinísticos (anuais, mensais em categoria não projetada/sem categoria, parcelas sem série; categorias Fixa/Recorrente/Variável ficam de fora por já serem projetadas). → filtro de memória ("Não se repete"/"Cancelei" bloqueiam de vez; demais motivos só voltam com valor ±20% ou após 180 dias) → curadoria do Ollama (`chat_stream(..., formato="json")`, até 5, título/justificativa; números sempre do backend). Sem Ollama: candidatos com texto padrão + aviso. Aprovar cria a manual com a descrição do histórico (não o título da IA) para casar com os lançamentos reais; parcelas atrasadas encurtam as repetições.
- **Chat**: tools `sugerir_projecoes` (cria pendentes, sem LLM interno; o chat já reserva o modelo) e `consultar_decisoes_projecao`; prompt orienta incluir o link `[Revisar sugestões](../?painel=projecoes)` (dashboard abre o painel com `?painel=projecoes`).
- **UI**: lista de projeção reescrita em blocos por dia com selos (automática/manual/✨ Sugestão da IA/💳 fatura), menu "⋯" (Ajustar valor / Não projetar mais; Editar / Excluir), ✓/✕ inline nas sugestões; painel "Gerenciar projeções" (gaveta/folha inferior) com sugestões, ajustes automáticos aplicados, busca, chaves liga/desliga, manuais e Memória da IA; modal de projeção com Entrada/Saída, repetição e prévia das datas; gráfico com linha "✨ Saldo com sugestões"; toast global com "Desfazer" em `base.html`. Atualização sem reload: cards/gráfico/badge via fetch da página (`data-atualizavel`), lista, calendário (mantém o mês) e painel via HTMX.
- Testes: 461 passando (+53: `test_projecao.py` +19, `test_api.py` +5, novo `test_sugestoes_projecao.py` com 29). Migração validada em PostgreSQL 16 (upgrade/downgrade/upgrade; schema igual aos models).
- Débitos: sugestão semestral não é detectada (sem frequência semestral); sugestões de cartão no mesmo ciclo aparecem agregadas na lista (aprovar/reprovar pelo painel); jobs de sugestão em memória (perdidos no restart, como os do chat).

## Atualização: Renderização rica das respostas do chat

- `chat.html` renderiza a resposta do modelo como Markdown (marked + DOMPurify): títulos, listas, tabelas (com rolagem horizontal), código, links (abrem em nova aba).
- Blocos ` ```chart ` (JSON do Chart.js) viram gráficos; ` ```mermaid ` viram diagramas (securityLevel `strict`); `$$…$$`, `\[…\]` e `\(…\)` viram fórmulas KaTeX (`$` simples não, por causa de `R$`). Gráficos/diagramas só são renderizados ao fim da resposta; JSON/diagrama inválido mantém o código e mostra aviso.
- Bibliotecas carregadas via CDN dentro do bloco do template (o `<head>` não é processado na navegação com `hx-boost`).
- Prompt de sistema orienta o modelo a usar Markdown, tabelas, ` ```chart ` e ` ```mermaid `.
- Testes: 408 passando (+1 em `test_ollama`).

## Atualização: Chat financeiro com tools (function calling)

- O chat deixou de receber um resumo fixo de 3 meses. O prompt de sistema traz só data de hoje, nomes de contas e categorias; o modelo consulta os dados via tools do Ollama (`/api/chat` com `tools`).
- `app/services/chat_tools.py`: `consultar_transacoes` (período obrigatório; filtros opcionais conta, categoria, `descricao_regex`, status, ordem, `incluir_transferencias`), `resumo_por_categoria`, `resumo_mensal`, `listar_contas`, `listar_categorias`. Totais sempre calculados pelo app; até 40 linhas por consulta com aviso de truncamento. Nomes de conta/categoria são casados sem acento/caixa; inexistentes voltam como `{"erro": ...}` listando as opções para o modelo corrigir.
- Regex aplicada em Python (SQLite dos testes não tem `REGEXP`) sobre descrição e descrição do banco; limite de 100 caracteres e rejeição de quantificadores aninhados (ReDoS).
- `chat_financeiro.responder`: loop de tool calling (máx. 5 rodadas; a última vai sem tools para forçar resposta final), com sessão de banco própria (o job roda após o request). `ollama.chat_stream` emite eventos (`texto`/`pensando`/`tool_calls`); o semáforo agora é `ollama.reservar_chat()` e cobre a resposta inteira.
- Jobs do chat expõem `status` (ex.: "Consultando transações (2026-11-01 a 2026-11-30)…") exibido na bolha; o TTL (600 s) passou a contar a partir da conclusão, já que respostas com tools podem passar de 10 min e eram apagadas durante a geração.
- Novas configs: `OLLAMA_CHAT_NUM_CTX` (8192; antes 2048 fixo). `OLLAMA_CHAT_MODEL`, `OLLAMA_CHAT_NUM_PREDICT` e `OLLAMA_CHAT_NUM_CTX` agora são repassadas pelo docker-compose.
- Corrigido teste `test_enviar_registra_contexto` (o router não tinha `logger`).
- ⚠️ Modelos: `qwen2.5:1.5b-instruct` chama tools de forma instável (às vezes só anuncia a consulta, erra filtros). `deepseek-r1:8b` no Ollama 0.40.21 **não recebe as tools** (o template ignora `tools`) e inventa valores — não usar no chat. Preferir modelos com tools nativas (ex.: família qwen3) e aumentar `OLLAMA_CHAT_NUM_PREDICT` para modelos com thinking.
- Testes: novo `tests/test_chat_tools.py`; suíte com 390 testes passando.

## Atualização: Ajustes do chat com tools + diagnóstico de falhas Pluggy

- Chat: respostas cortadas pelo `num_predict` agora terminam com aviso (Ollama `done_reason=length`); padrão de `OLLAMA_CHAT_NUM_PREDICT` subiu de 400 para 1024. Avisos `⚠️` do app são removidos do histórico enviado ao modelo (ele repetia a resposta cortada).
- Chat: modelos pequenos às vezes escrevem a chamada de tool como texto (XML `<resumo_mensal .../>` ou JSON). Texto que começa com marcação é segurado até o fim do turno; se contiver uma tool conhecida, ela é executada (`chat_tools.chamadas_no_texto_sync`) em vez de aparecer na tela.
- Chat: prompt traz períodos prontos (este mês, mês passado, últimos 3 meses completos, este ano), orienta a não perguntar o período e a preferir resumos em análises. `resumo_por_categoria` passou a agrupar também por natureza (Fixa/Recorrente/Variável/Esporádica) e a devolver média mensal.
- Pluggy: `PluggyError` agora carrega a causa (`Pluggy respondeu HTTP 401 em /auth: <mensagem>`, falha de rede ou resposta inesperada) — antes os logs mostravam só `PluggyError()`. O detalhe também aparece nas respostas 502 das rotas Pluggy e no painel de sincronização.
- Diagnóstico 15/12: no homeserver, `POST /api/connect-token` falhava em ~85 ms (falha já no `/auth`/`connect_token`), enquanto as credenciais do `.env` da máquina de desenvolvimento autenticam normalmente, mas não enxergam os itens do homeserver (`ITEM_NOT_FOUND`) — indício de credenciais diferentes/rotacionadas entre as máquinas.
- ⚠️ `qwen2.5:1.5b-instruct` (padrão em uso no homeserver) segue escolhendo períodos/filtros errados mesmo com as tools funcionando; usar um modelo maior com tools nativas via `OLLAMA_CHAT_MODEL`.
- Testes: 403 passando.

## Atualização: Reconexão de banco na Pluggy sem duplicar histórico

- Causa da falha de sync em 15/12: as credenciais do homeserver foram trocadas e os itens/contas antigos não existem para o novo app Pluggy (`404 Account not found`). O erro 404 agora orienta a reconectar o banco em Contas.
- `importar_contas`: ao conectar um item novo cujo banco (nome do conector) tem um grupo com item que a Pluggy responde 404, o grupo e as subcontas são reaproveitados (`revinculadas`): troca `pluggy_item_id`/`pluggy_account_id` mantendo histórico e data de importação. Cartão casa pelo final; ambiguidade → cria conta nova.
- `sincronizar_conta`: lançamentos gravados na janela cujo id não veio mais e que batem em (data, valor, descrição do banco) com um lançamento de id novo são adotados (`adotadas`) em vez de duplicados.
- `_grupo_do_item`: se as subcontas já importadas do item estão todas em um único grupo (e as subcontas Pluggy desse grupo são do item), o item é gravado nesse grupo; um grupo vazio registrado para o item (ex.: "MeuPluggy", criado ao reconectar pelo conector MeuPluggy) é apagado. Corrige os grupos vazios na próxima sincronização.
- Testes: 407 passando.

## Atualização: Logs da aplicação no Docker

- Corrigida a ausência de logs `INFO` e `DEBUG` dos módulos `app`: o Uvicorn não configurava um handler para esses loggers e o nível efetivo era `WARNING`. A aplicação agora escreve no stderr em `INFO` ou, com `DEBUG=true`, em `DEBUG`.

## Atualização: Edição rápida de transações + busca por descrição

- **Categoria e transferência editáveis na lista** de `/transacoes/` sem abrir o modal: select de categoria e checkbox "Transferência entre contas" por linha, via `PATCH /transacoes/{id}/categoria` e `PATCH /transacoes/{id}/transferencia` (dedicados porque o PUT zera parcelas em atualizações parciais e não limpa categoria). Contrapartidas automáticas ficam bloqueadas e a origem de um par não pode ser desmarcada (400).
- **Busca por descrição** (`?busca=`, `icontains` em `descricao` e `descricao_banco`) com campo no topo do painel de filtros, aplicada com debounce via HTMX. Limitação: os links de mês/conta/natureza/categoria ainda não preservam `busca`.
- **Testes**: 346 passando (+2 em `TestEdicaoRapidaELista`).

## Atualização: Transferências automáticas entre contas

- Transações manuais executadas agora aplicam a regra ao criar ou salvar; lançamentos manuais antigos não são processados em lote para evitar contrapartidas inesperadas. Para aplicar a um lançamento antigo, edite e salve. A descrição bancária continua tendo prioridade quando presente.
- Regras por descrição bancária exata (ignorando maiúsculas/minúsculas), conta de origem e conta corrente manual de destino, configuráveis em Transações. Aplicam-se ao histórico Pluggy já importado e aos lançamentos executados futuros, inclusive conciliados; sinais são invertidos e ambos os lados ficam fora de categorias/gastos.
- Vínculo único impede duplicação; alteração da origem atualiza a contrapartida, exclusão da origem remove o par, e remover a regra preserva os lançamentos existentes. A exclusão de contas vinculadas é bloqueada; destino de regra não é vinculado automaticamente à Pluggy.
- Migração `f2b4a6c8d901`: upgrade idempotente e downgrade testados em SQLite isolado. A cadeia completa em SQLite falha em migração antiga PostgreSQL (`ALTER TYPE`); PostgreSQL não foi testado nesta sessão.
- Testes: 344 passando (+8). Destino deve ser manual; contrapartidas manuais já existentes não são detectadas automaticamente.

## Atualização: Filtro por categoria nas transações + período na categorização por IA

- **Filtro por categoria** em `/transacoes/` e `/transacoes/lista` (`?categoria=<id|sem>`; valor inválido é ignorado). Select na barra de filtros; mês/ano/conta/natureza preservam o filtro.
- **Período da categorização por IA**: select (todo o período, mês atual/anterior, 30/90 dias, 12 meses, personalizado De/Até) enviado via `hx-include` aos botões *Categorizar pendentes* e *Reclassificar IA*. `categorizar_pendentes(data_inicio, data_fim)` filtra por `data_vencimento` (inclusivo); `iniciar_em_background` repassa o período; resumo inclui `periodo`. Datas inválidas voltam com alerta.
- **Testes**: 336 passando (+4).
- **Débitos**: o painel é re-renderizado a cada resposta/polling e volta o período para "Todo o período"; o resumo da última categorização ainda não exibe o período.

---

## Atualização: Precisão da categorização por IA

- **Diagnóstico (dados reais exportados)**: várias categorias têm o mesmo nome e só mudam a natureza (Moradia ×4, Compras ×3 — uma com espaço no fim —, Pets ×3, Transporte ×2, Vestuário ×2). O d1-omni via só o nome, então a probabilidade se dividia entre rótulos idênticos (~0.4–0.5) e quase nada passava do corte de 0.6.
- **Grupos por nome** (`agrupar_categorias_sync`, chave `strip().casefold()`): o modelo escolhe o *nome*; a variante de natureza é decidida depois em `_escolher_variante` → `resolver_natureza_sync` (parcela `x/y` → Recorrente; não parcelada exclui Recorrente; natureza mais comum nos exemplos manuais) → pergunta extra `natureza` ao modelo se ainda ambíguo → `natureza_padrao_sync`.
- **Memória manual** (`services/categorizacao_dicas.py`, `MemoriaCategorias`): transações com categoria e sem `categoria_confianca` (manuais). Chave do estabelecimento normaliza acentos, parcela, espaços em `*`/`|` e tokens com dígitos (`Dl *Uberrides` = `Dl*Uberrides`). Grupo unânime → aplica sem IA (confiança 1.0, `origem="historico"`, funciona mesmo com Ollama fora). Conflito → vai para a IA com os exemplos. `semelhantes` (thefuzz ≥ 60, top 5; fallback: mesmo intermediador) entra no estado como `exemplos_do_usuario`.
- **Pistas** (`pistas_sync`): intermediadores (`Ifd*` = iFood, `Dl*`, `Ebn*`, `Pg*`, `Mp*`, …) + tabela ordenada de regex de estabelecimentos (IOF/juros, estorno, PIX, iFood Club, Uber/99, streaming, QuintoAndar, farmácias, pets…). Estado também leva `meio` (corrente/cartão), `parcelamento`, `estabelecimento`, `categoria_do_banco`. `INSTRUCAO` explica abreviações e parcelas.
- **`transacoes.categoria_banco`** (migração `e3a8c6f4b2d1`): categoria da Pluggy persistida no import/sync (e backfill na janela de sync) para ser usada em categorizações posteriores.
- **Reclassificar IA**: botão *♻️ Reclassificar IA* (`POST /sincronizacao/reclassificar`) → `categorizar_pendentes(reclassificar=True)` com `sobrescrever_ia`: reprocessa sem categoria + categorizadas pela IA; manuais nunca mudam; se a IA não decide, a categoria antiga da IA é removida. Reusa barra de progresso/cancelar.
- **Avaliação offline**: pistas cobrem 1140/1165 descrições não-transferência; memória manual leave-one-out 21/23 corretas (2 ambíguas na natureza, 0 erradas); memória resolve 635/1467 transações não-manuais sem IA. Acurácia real do d1-omni não medida (Ollama inacessível no ambiente).
- **Testes**: 332 passando (+15 `test_ollama`, +3 `test_sincronizacao`).
- **Débitos**: `categoria_banco` vazio em transações antigas fora da janela de sync; memória com conflito real (ex.: mesma transferência como Salário e Empréstimos) depende da IA; categoria por memória aparece como `🤖 100%`; migração não executada em PostgreSQL; 944 transações com `categoria_confianca` mas sem categoria (categorias excluídas) entram na reclassificação.

---

## Atualização: Cartão de crédito + contas pai/subcontas + dashboard consolidado

- **Modelo**: nova tabela `grupos_conta` (`GrupoConta`, "conta pai": `nome`, `pluggy_item_id` único). `contas` vira subconta: `grupo_id`, `tipo` (`TipoConta`: `Conta corrente` | `Cartão de crédito`, varchar — `native_enum=False`), dados do cartão (`final_cartao`, `limite`, `limite_disponivel`, `dia_fechamento`, `dia_vencimento`, `fatura_aberta`, `fatura_fechamento`, `fatura_vencimento`). `transacoes`: `transferencia`, `pluggy_pendente`. Listener `before_flush` cria um pai para toda conta nova sem grupo. `Conta.nome_completo` = "Pai › Sub" (exige `grupo` carregado). Migração `d5f1b7c3e9a2` (idempotente; um pai por conta existente).
- **Pluggy**: `importar_contas` importa `BANK` + `CREDIT` em BRL no pai do `itemId` (nome = conector via `GET /items/{id}`). Cartão: sinal invertido, `PENDING` → `pluggy_pendente`, data futura → Projetada, parcelas de `creditCardMetadata`, sem ajuste de `saldo_inicial`; `fatura_aberta`/limites/datas de `balance`/`creditData`. Sync: pendentes que sumiram na janela são removidos e a versão postada herda categoria/transferência; agendador sincroniza cartões antes das correntes.
- **Transferências** (`services/transferencias.py`): pagamento de fatura marcado dos dois lados (crédito no cartão por `operationType`/descrição; débito na corrente por palavras-chave ou pareamento valor ±3 dias com o mesmo pai). Fora de gastos/categorias/IA. Toggle manual no form de transação (`definir_transferencia` limpa a categoria).
- **Fatura** (`services/fatura.py`): `ciclo_da_fatura` (compra no dia do fechamento → próxima fatura; padrão venc. 10 / fech. venc−7), `projetar_faturas_sync`, `resumo_cartao_sync` (gasto no ciclo, pago antecipado, restante, uso do limite). Cartão manual: pagamentos abatem as faturas ainda não vencidas em ordem (fechada primeiro).
- **Projeção** (`calcular_projecao(db, conta_ids|int|None, ...)`): caixa consolidado das correntes; cartão entra como saída da fatura no vencimento (fatura aberta da Pluggy + itens/virtuais futuros por ciclo; cartão manual por soma do ciclo).
- **Dashboard**: todas as contas por padrão + multisseleção agrupada por pai (`conta_ids` repetido; `conta_id` legado aceito). Cards: Saldo atual, **Saldo livre** (saldo − faturas em aberto), Previsão fim do mês, Dias negativos. Painel por cartão. **Gastos por categoria** (ranking com barras + %, competência, sem transferências; clique filtra a lista). Natureza mantida (sem transferências). Nova lista paginada `/api/dashboard/transacoes` (20/pág., filtro `categoria=<id|sem>`). Projeção/calendário consolidados.
- **Contas** (`/contas`): cards por pai com subcontas; criar pai + 1ª subconta, adicionar subconta (corrente/cartão manual), editar/mover subconta, renomear/excluir pai. Pai vazio é removido automaticamente. Erros de validação voltam 200 com alerta (HTMX).
- **Ajustes**: selects/listas exibem "Pai › Subconta" (transações, form, importação); chat usa só correntes no saldo e lista faturas em aberto; IA ignora transferências.
- **Bugs corrigidos**: nenhum pré-existente; teste `test_importar_contas_sem_duplicar` ajustado à nova hierarquia (conta manual vira pai + subconta "Conta corrente").
- **Revisão de código (antes da PR)**: corrigidos (1) Saldo livre descontava em dobro a fatura que vence hoje (`saldo_livre_sync`); (2) cartão manual entre fechamento e vencimento ignorava a fatura fechada — pagamentos agora abatem as faturas não vencidas em ordem (`_faturas_manuais`) e o painel mostra a fatura fechada até ser quitada; (3) sync de cartão apagava a projetada do usuário conciliada com um pendente — pendentes não conciliam mais (só a versão postada); (4) itens projetados (fixas/variáveis) antes do fechamento eram descartados quando havia `fatura_aberta` — agora somam na fatura atual.
- **Bug pós-PR (relatado)**: banco conectado antes do suporte a cartões não trazia o cartão — a sync só processava contas já importadas e contas só eram descobertas no Connect; subconta cartão criada à mão ficava sem vínculo Pluggy. Agora `sincronizar_todas` chama `importar_contas` para cada `GrupoConta.pluggy_item_id`, vincula subconta manual do mesmo tipo e sem lançamentos (`_subconta_manual`) e faz a importação inicial das contas descobertas na mesma execução (cartões primeiro). Contas antigas nunca importadas continuam ignoradas. Dica na UI de subconta em banco conectado.
- **Progresso da categorização**: *Categorizar pendentes* mostra spinner no clique e barra de progresso (X de N, %, categorizadas/sem categoria, ETA pela média por transação), com polling de 2 s. Estado em memória `agendador.progresso_categorizacao`, alimentado pelo callback `ao_processar` de `categorizar_transacoes`; `resumo_progresso_sync` calcula % e ETA.
- **Cancelar categorização**: botão *Cancelar* na barra (`POST /sincronizacao/categorizar/cancelar`). Cancelamento cooperativo: flag `_cancelar_categorizacao` checada por `deve_parar` antes de cada transação; o lote atual é commitado (nada se perde) e o resumo marca `cancelada` + `restantes`.
- **Testes**: 314 passando (novos `test_fatura.py`, `test_transferencias.py`, `test_dashboard.py` + casos em `test_api`, `test_projecao`, `test_sincronizacao`, `test_ollama`).
- **Débitos**: migração executada só em SQLite (DDL compilado para PostgreSQL, não executado); pareamento de pagamento antecipado é heurístico; sandbox Pluggy pode não trazer `creditData`/`operationType` (fallbacks por descrição/dias padrão); importação OFX/CSV em subconta de cartão não ajusta sinal; gastos/natureza usam o período do dashboard (inclui projetadas futuras); sem autenticação (débito antigo).

---

## Atualização: Categorização com d1-omni + sincronização periódica Pluggy

- **Classificação por IA** passa a usar o modelo de decisão `d1-omni:600m` (`OLLAMA_CLASSIF_MODEL`) via `POST /v1/systemone` (`ollama.decidir`), com perguntas `choice` (categorias do tipo da transação + opção `nenhuma`). Mais de 25 categorias do mesmo tipo → torneio por blocos + rodada final. Confiança = probabilidade da opção escolhida; abaixo de `OLLAMA_CLASSIF_MIN_CONF` (0.6) fica sem categoria. A categoria da Pluggy vai como dica no estado. Chat continua no qwen2.5. `chat_json` removido.
- `Transacao.categoria_confianca` (Numeric 4,3): preenchida só quando a IA aplicou a categoria (badge `🤖 NN%` na lista); edição manual da categoria limpa o campo.
- **Sync incremental** `pluggy.sincronizar_conta`: só contas com importação inicial; `dateFrom = última sync (ou importação) − 10 dias`; dedupe por `pluggy_transaction_id`; ignora pendentes/futuras; concilia com Projetada da mesma conta (`_match_fuzzy`, mesmo sinal) mantendo a categoria dela; senão cria Executada e categoriza com d1-omni; recalcula `saldo_inicial` para bater com o saldo do banco; grava `Conta.pluggy_ultima_sync`. Helpers de auth/paginação extraídos de `importar_transacoes_demo` (comportamento mantido).
- **Agendador** (`services/agendador.py`): loop asyncio no lifespan (`SYNC_SCHEDULER_ENABLED`, verifica a cada 30 s), config na tabela `config_sync` (linha única; padrão ativo, 07:00 BRT). Modos: horários diários (BRT) ou intervalo em horas (1–168). Próxima execução persistida (recupera execução perdida após downtime). Sync e "categorizar pendentes" nunca rodam juntos. Falha em uma conta não derruba as outras; status `sucesso|parcial|erro|ignorado` + resumo JSON.
- **UI**: painel "Sincronização automática" na página Contas (`/sincronizacao/painel|config|executar|categorizar`, HTMX, sempre 200 com aviso), com polling enquanto roda e atualização da lista de contas ao terminar.
- Migração `c4e7a9d21f03`. `tzdata` adicionado ao `requirements.txt`. Compose: Ollama baixa os dois modelos e mantém até 2 carregados.
- Testes: `test_ollama.py` reescrito para a API do d1-omni; novo `test_sincronizacao.py`. Suíte esperada: ~261 testes. ⚠️ Não foi possível executar o pytest no ambiente desta sessão (venv inacessível, instalação de dependências bloqueada) — apenas checagem de sintaxe e smoke das funções puras. Rodar `pytest tests/ -v` antes do merge.
- Débitos: agendador roda no processo web (com vários workers do Uvicorn executaria em duplicidade — sem lock no banco); qualidade do d1-omni em descrições PT-BR ainda não validada com dados reais; contas reais continuam exigindo a importação inicial manual.

---

## Atualização: Pluggy Connect

- Endpoint `POST /api/connect-token` autentica no servidor e cria um Connect Token usando o `httpx` existente. O identificador opcional é enviado em `options.clientUserId`.
- Credenciais `PLUGGY_CLIENT_ID` e `PLUGGY_CLIENT_SECRET` são configuradas no ambiente do servidor e repassadas pelos arquivos Docker Compose; não são retornadas ao frontend.
- A página de Contas importa contas bancárias em BRL e permite uma importação única de transações liquidadas sem lançamentos existentes, incluindo contas reais e sandbox. O saldo inicial é recalculado para preservar o saldo bancário; pendentes, futuras e cartões não são importados. Datas usam UTC e o histórico pode estar incompleto.
- Corrigido o endereço do SDK Pluggy no CDN e a espera pela inicialização; a tela inicial do widget real foi verificada no navegador.
- Testes HTTP simulam a Pluggy, incluindo paginação, deduplicação, concorrência, falhas, configuração ausente e prefixo da aplicação. Suíte: 216 testes. A importação real da demo foi verificada em banco temporário; a migração foi executada em SQLite e o SQL PostgreSQL foi gerado, mas não executado em PostgreSQL.
- Débito de segurança: o aplicativo ainda não possui autenticação; proteger o acesso à aplicação e ao endpoint antes de expô-los em rede não confiável.

---

## 1. Visão Geral do Projeto

App web de **finanças pessoais** focado em **projeção de saldo futuro** e **conciliação inteligente de extratos bancários**. Single-player. O PRD completo está em `prompt-prd.md`.

**Stack:** Python 3.11 · FastAPI · SQLAlchemy async · PostgreSQL · Jinja2 · HTMX · Tailwind CSS (CDN) · Chart.js · pytest

---

## 2. Estrutura de Arquivos Atual

```
willu/
├── app/
│   ├── __init__.py
│   ├── main.py                  # Entrypoint FastAPI, lifespan cria tabelas
│   ├── config.py                # Settings via pydantic-settings + .env
│   ├── database.py              # Engine async + sessionmaker + Base + get_db
│   │
│   ├── models/
│   │   ├── __init__.py          # Re-exporta todos os models
│   │   ├── conta.py             # Conta (id, nome, saldo_inicial)
│   │   ├── categoria.py         # Categoria (id, nome, tipo, natureza) + enums
│   │   ├── transacao.py         # Transacao (ciclo Projetada→Executada) + property valor_efetivo
│   │   └── dicionario_conciliacao.py  # DicionarioConciliacao (aprendizado)
│   │
│   ├── schemas/
│   │   ├── __init__.py          # Re-exporta todos os schemas
│   │   ├── conta.py             # ContaCreate, ContaUpdate, ContaRead
│   │   ├── categoria.py         # CategoriaCreate, CategoriaUpdate, CategoriaRead
│   │   ├── transacao.py         # TransacaoCreate, TransacaoUpdate, TransacaoRead
│   │   └── conciliacao.py       # LinhaExtrato, SugestaoConciliacao, ConfirmacaoConciliacao
│   │
│   ├── services/
│   │   ├── __init__.py
│   │   ├── projecao.py          # calcular_projecao (async) + calcular_projecao_sync
│   │   ├── conciliacao.py       # Motor 3 camadas (async + sync). confirmar_conciliacao
│   │   └── importacao.py        # importar_ofx, importar_csv, detectar_formato
│   │
│   ├── routers/
│   │   ├── __init__.py
│   │   ├── dashboard.py         # GET / (dashboard), /api/projecao, /api/calendario
│   │   ├── contas.py            # CRUD /contas/ (GET, POST, PUT, DELETE)
│   │   ├── categorias.py        # CRUD /categorias/ + /categorias/options
│   │   ├── transacoes.py        # CRUD /transacoes/ + /form + /form/{id} (modal)
│   │   └── importacao.py        # /importacao/ + /upload + /confirmar + /confirmar-todas
│   │
│   └── templates/
│       ├── base.html            # Layout master: navbar, FAB, modal genérico, CDNs
│       ├── dashboard.html       # Cards resumo + gráfico Chart.js + calendário HTMX
│       ├── transacoes.html      # Filtros + lista com auto-refresh HTMX
│       ├── categorias.html      # Form inline + tabela
│       ├── contas.html          # Form inline + grid cards
│       ├── importacao.html      # Upload + box explicativo
│       └── partials/
│           ├── grafico.html           # Chart.js partial (HTMX swap)
│           ├── calendario.html        # Grid 7 colunas, navegação mês, cores por saldo
│           ├── transacoes_lista.html  # Tabela com badges, ações editar/excluir
│           ├── transacao_form.html    # Modal form: tipo, valor, data, conta, categoria, status
│           ├── categorias_lista.html  # Tabela com badges tipo/natureza
│           ├── contas_lista.html      # Grid cards com nome e saldo
│           └── conciliacao_lista.html # Tabela de sugestões + confirmar individual/todas
│
├── tests/
│   ├── __init__.py
│   ├── conftest.py              # Fixtures: SQLite in-memory, AsyncClient, db_session
│   ├── test_api.py              # 40 testes — integração HTTP (contas, categorias, transações, dashboard, importação)
│   ├── test_schemas.py          # 22 testes — validação Pydantic schemas
│   ├── test_models.py           # 17 testes — valor_efetivo, repr, enums
│   ├── test_projecao.py         # 15 testes — projeção de saldo dia a dia
│   ├── test_conciliacao.py      # 19 testes — motor conciliação (dicionário/fuzzy/keywords)
│   └── test_importacao.py       # 21 testes — parser CSV/OFX + detecção formato
│
├── alembic/
│   ├── env.py                   # Importa todos os models, usa DATABASE_URL_SYNC
│   ├── script.py.mako
│   └── versions/.gitkeep        # ⚠️  Sem migrações geradas ainda
│
├── scripts/
│   ├── __init__.py
│   └── seed.py                  # 24 categorias iniciais (idempotente)
│
├── requirements.txt             # 18 dependências (inclui aiosqlite para testes)
├── pytest.ini                   # asyncio_mode = auto
├── alembic.ini
├── Dockerfile                   # Multi-stage build (python:3.11-slim)
├── docker-compose.yml           # app + postgres:16-alpine, network host build
├── entrypoint.sh                # Wait DB + seed + uvicorn
├── .dockerignore                # Exclui .venv, tests, .git, .prompts
├── .github/
│   └── copilot-instructions.md  # Convenções de dev para GitHub Copilot
├── README.md
└── prompt-prd.md                # PRD completo
```

---

## 3. O Que Está Implementado (Must Have do PRD)

| Feature do PRD                              | Status | Localização                                      |
|---------------------------------------------|--------|--------------------------------------------------|
| Dashboard Visual (gráfico projeção)         | ✅     | `routers/dashboard.py` · `templates/dashboard.html` |
| Gráfico: linha sólida (real) + pontilhada   | ✅     | Chart.js no `dashboard.html` (JS inline)          |
| Tooltips interativos com composição diária   | ✅     | Chart.js tooltip callback                         |
| Calendário financeiro mensal                 | ✅     | `partials/calendario.html` — corrigido alinhamento |
| Cards resumo (saldo atual, fim mês, negativos)| ✅    | `routers/dashboard.py` + `dashboard.html`         |
| Gestão de Transações (CRUD completo)         | ✅     | `routers/transacoes.py` (7 endpoints)             |
| Entrada Rápida (FAB global)                  | ✅     | `base.html` — botão flutuante + modal HTMX       |
| Ciclo Projetada → Executada                  | ✅     | `models/transacao.py` (enum StatusTransacao)      |
| Classificação (Fixa/Recorrente/Variável/Espor.) | ✅     | `models/categoria.py` (enum NaturezaCategoria)    |
| Importação OFX                               | ✅     | `services/importacao.py` (ofxparse)               |
| Importação CSV                               | ✅     | `services/importacao.py` (configurável, defaults MercadoPago) |
| Descrição editável na conciliação            | ✅     | `partials/conciliacao_lista.html` (input + sync hidden) |
| Detecção de duplicatas na importação         | ✅     | `routers/importacao.py` + `schemas/conciliacao.py` |
| Motor Conciliação: Dicionário (exato)        | ✅     | `services/conciliacao.py` → `_match_dicionario`   |
| Motor Conciliação: Fuzzy (data±3d, valor±5%) | ✅     | `services/conciliacao.py` → `_match_fuzzy`        |
| Motor Conciliação: Palavras-chave (fallback) | ✅     | `services/conciliacao.py` → `_match_palavras_chave`|
| Loop de Aprendizado (dicionário)             | ✅     | `confirmar_conciliacao` → salva em `DicionarioConciliacao`|
| CRUD Contas                                  | ✅     | `routers/contas.py` (5 endpoints)                 |
| CRUD Categorias                              | ✅     | `routers/categorias.py` (6 endpoints: CRUD + PUT + options) |
| Seed de categorias iniciais (24)             | ✅     | `scripts/seed.py`                                 |
| Testes unitários + integração                | ✅     | 155/155 passando, 0 warnings                     |
| Projeção inteligente (fixas+recorrentes)     | ✅     | `services/projecao.py` — gera transações virtuais  |
| Selector de dias para projeção             | ✅     | `routers/dashboard.py` + `dashboard.html`         |
| Parcelas em transações recorrentes          | ✅     | `models/transacao.py` (parcela_atual, total_parcelas) |
| Projeção variável por média mensal          | ✅     | `services/projecao.py` — média da categoria          |
| Natureza Esporádica (não projeta)           | ✅     | `models/categoria.py` + `services/projecao.py`       |

---

## 4. Testes — Status Atual

```
tests/test_api.py            — 40 passed ✅  (integração HTTP: contas, categorias, transações, dashboard, importação)
tests/test_schemas.py        — 22 passed ✅  (validação Pydantic)
tests/test_models.py         — 17 passed ✅  (valor_efetivo, repr, enums — inclui Esporádica)
tests/test_projecao.py       — 45 passed ✅  (projeção saldo + virtuais fixas/recorrentes/variáveis/esporádicas + média mensal)
tests/test_conciliacao.py    — 19 passed ✅  (motor conciliação)
tests/test_importacao.py     — 21 passed ✅  (parser CSV/OFX)
tests/conftest.py            — fixtures (SQLite in-memory + AsyncClient)
=============================================
TOTAL: 168 passed, 0 failed, 0 warnings
```

### Cobertura dos testes:

**API (integração HTTP):** CRUD contas (criar, listar, editar, deletar, inexistente), CRUD categorias (criar despesa/receita, listar, editar, edição parcial, deletar, inexistente, options + filtro tipo), CRUD transações (criar despesa/receita, form nova/editar, atualizar, deletar, inexistente), dashboard (sem contas, com conta, seleção, projeção, calendário + alinhamento, projeção com transações), importação (página, upload CSV, conciliação, confirmar individual/todas).

**Schemas:** Validação dos 4 domínios (conta, categoria, transação, conciliação) — campos obrigatórios, defaults, rejeição de inválidos, update parcial, from_attributes.

**Models:** valor_efetivo (executada com/sem realizado, projetada, zero, receita), repr dos 4 models, enums (values, tipo string, contagem membros).

**Projeção:** sem transações, com despesa, com receita, múltiplas no mesmo dia, saldo negativo, tipo real/projetado, movimentação diária, acumulação antes do período, arredondamento 2 casas, período único dia, saldo zero, transações antes+durante, valores grandes, saldo inicial negativo, movimentação zero, **despesa fixa projeta meses futuros, recorrente projeta parcelas, variável não projeta, dedup mes existente, sem categoria não projeta, recorrente sem parcelas, última parcela, ajuste dia mês curto, múltiplas fixas independentes, receita fixa positiva, _gerar_virtuais isolado, descrição parcela, _add_months (básico, fim mês curto, bissexto, virada ano, múltiplos)**.

**Conciliação:** match dicionário (exato + sem), fuzzy (valor+data exatos, tolerância data ±3d, tolerância valor ±5%, fora tolerância, melhor candidato), palavras-chave (match + sem), prioridade dicionário > fuzzy, transação nova, edge cases (whitespace, valor zero, match perfeito, janela dias, case insensitive, preservação, prioridade fuzzy > keywords).

**Importação:** CSV (básico BR, ponto milhar, linhas inválidas, vazio, sem cabeçalho, delimitador custom, formato data, encoding latin1, colunas custom, centavos), OFX (básico, payee fallback, vazio, sem statement, date como date, múltiplas contas), detecção formato (ofx, csv, erro, caminho, sem extensão).

---

## 5. Bugs Conhecidos e Débitos Técnicos

### 🔴 Bugs

1. ~~**Calendário desalinhado**~~ — ✅ Corrigido. `primeiro_weekday` calculado no backend e passado ao template. Grid agora renderiza divs vazias antes do dia 1.

### 🟡 Débitos Técnicos

2. ~~**Alembic sem migrações**~~ — ✅ Resolvido. Migrations geradas (parcelas + enum Esporádica) e `entrypoint.sh` executa `alembic upgrade head` no startup.

3. ~~**Sem testes de integração HTTP**~~ — ✅ Resolvido. 40 testes de integração HTTP via `httpx.AsyncClient` com SQLite in-memory.

4. ~~**PUT de categorias não implementado**~~ — ✅ Corrigido. Endpoint PUT adicionado em `routers/categorias.py`.

5. ~~**Deprecação Pydantic**~~ — ✅ Corrigido. `app/config.py` usa `ConfigDict` em vez de `class Config:`. Warning residual vem do `pydantic-settings` internamente (fora do nosso controle).

6. **`descricao_banco` no model Transacao** — Campo adicional não previsto no PRD (seção 6), mas útil. Adicionado como extensão.

7. ~~**Enum StatusTransacao desalinhado com PostgreSQL**~~ — ✅ Corrigido via `values_callable`. SQLAlchemy agora armazena os values (`Projetada`/`Executada`) e não os names (`PROJETADA`/`EXECUTADA`). ⚠️ **ATENÇÃO:** Se houver dados existentes no PostgreSQL com nomes antigos, será necessária uma migration de dados para alinhar.

8. ~~**Starlette TemplateResponse deprecation**~~ — ✅ Corrigido. 20 ocorrências em 5 routers migradas de `TemplateResponse(name, {"request": request, ...})` para `TemplateResponse(request, name, context)`. Zero warnings nos testes.

---

## 6. O Que Falta Fazer (Roadmap)

### Prioridade Alta (corrigir o que existe)

- [x] Corrigir alinhamento do calendário (preencher dias vazios antes do dia 1 com base no weekday)
- [x] Gerar primeira migration Alembic
- [x] Adicionar endpoint PUT `/categorias/{id}` para edição

### Prioridade Média (robustez)

- [x] Testes de integração HTTP com `httpx.AsyncClient` (testar endpoints)
- [ ] Tratamento de erros mais robusto nos routers (try/except, mensagens amigáveis)
- [ ] Validação de dados no frontend (HTMX + HTML5 validation)
- [ ] Paginação na lista de transações (hoje carrega todas do mês)

### Should Have (PRD v1.1+)

- [ ] Importação de dados financeiros via `.pdf`
- [ ] Exportação dos dados consolidados para `.csv`
- [ ] Gráficos secundários de distribuição (pizza/barras por categoria no mês)

### Nice to Have (melhorias UX)

- [x] Recorrência automática de transações (gerar projetadas futuras)
- [ ] Dark mode
- [ ] Busca/filtro por descrição nas transações
- [ ] Confirmação visual mais clara no calendário (tooltip com detalhes)
- [ ] Mobile responsiveness refinado

---

## 7. Configurações e Constantes Importantes

### Motor de Conciliação (`services/conciliacao.py`)
```python
TOLERANCIA_DIAS = 3               # Janela de busca fuzzy: ±3 dias
TOLERANCIA_VALOR_PERCENTUAL = 0.05 # Margem de valor: ±5%
SCORE_MINIMO_FUZZY = 50            # Score mínimo para match fuzzy
SCORE_MINIMO_PALAVRAS = 50         # Score mínimo para match por palavras-chave
```

### Scoring do Fuzzy
- **Valor:** 0-50 pontos (proporcional à proximidade do valor)
- **Data:** 0-30 pontos (30 - diff_dias × 10)
- **Texto:** 0-20 pontos (token_sort_ratio / 100 × 20)
- **Total:** 0-100 pontos

### Enums do sistema
```python
TipoCategoria:    Receita | Despesa
NaturezaCategoria: Fixa | Recorrente | Variável | Esporádica
StatusTransacao:   Projetada | Executada
```

### CSV Import (defaults — corrigido para MercadoPago)
```python
encoding="utf-8", delimitador=";", col_data=0, col_descricao=1,
col_valor=3, formato_data="%d-%m-%Y", pular_cabecalho=True
```

---

## 8. Como Rodar

### Opção A — Docker (recomendado) 🐳

```bash
# Subir tudo (app + PostgreSQL)
cd willu && docker compose up --build -d

# Verificar status
docker compose ps
docker compose logs app --tail 30

# Acessar
# http://localhost:8000

# Parar
docker compose down

# Parar e apagar volume do banco
docker compose down -v
```

> **Nota WSL:** O Docker Desktop pode não estar disponível. Nesse caso, iniciar o daemon manualmente:
> ```bash
> sudo dockerd --iptables=false > /tmp/dockerd.log 2>&1 &
> ```

### Opção B — Local (dev)

```bash
# Setup
cd willu && source .venv/bin/activate

# Testes (não precisa de banco)
pytest tests/ -v

# App (precisa PostgreSQL com banco willu_financas)
python -m scripts.seed          # popular categorias iniciais
uvicorn app.main:app --reload   # http://localhost:8000
```

### Dependências instaladas (.venv ativo)
FastAPI 0.115, SQLAlchemy 2.0.35, asyncpg 0.29, Pydantic 2.9.2, pydantic-settings 2.5.2, Jinja2 3.1.4, HTMX 2.0.2 (CDN), Tailwind (CDN), Chart.js 4.4.4 (CDN), thefuzz 0.22.1, ofxparse 0.21, pytest 8.3.3, aiosqlite 0.22.1, httpx (para testes)

---

## 9. Decisões de Arquitetura Tomadas

1. **HTML over the wire** — Templates Jinja2 + HTMX em vez de SPA. Partials retornam HTML fragmentado para swaps dinâmicos.
2. **CDN para CSS/JS** — Tailwind e Chart.js via CDN (sem build step). Simplifica o setup.
3. **Funções `_sync`** — Cada serviço tem versão síncrona pura para testes unitários sem banco, além da versão async para produção.
4. **FAB global** — Botão flutuante em `base.html` dispara HTMX GET para carregar form no modal, disponível em todas as páginas.
5. **Auto-create tables** — `Base.metadata.create_all` no lifespan para dev. Alembic configurado para produção.
6. **Despesas como valores negativos** — Transações de despesa são armazenadas como valores negativos no banco. O form converte automaticamente.
7. **Docker multi-stage build** — Builder stage com gcc+libpq-dev para compilar deps; runtime stage leve com libpq5+curl apenas. Imagem final ~200MB.
8. **`network: host` no build** — Necessário no WSL onde a rede bridge do Docker não resolve DNS externo durante o build.
9. **Entrypoint com wait-for-db** — `entrypoint.sh` usa socket Python para aguardar PostgreSQL antes de rodar seed e uvicorn. Mais portável que `wait-for-it.sh`.
10. **Hot-reload com volume + `--reload`** — `docker-compose.yml` monta `./app:/app/app` e passa `UVICORN_ARGS="--reload"` para que alterações em código Python e templates reflitam automaticamente no container sem rebuild.

---

## 10. Changelog — Sessão 2026-02-28

### 🐛 Bug Fixes

1. **CSV MercadoPago: coluna do valor errada** — `col_valor` mudou de `2` → `3` (a coluna `TRANSACTION_NET_AMOUNT` é índice 3). Arquivo: `services/importacao.py`.
2. **CSV MercadoPago: formato de data errado** — `formato_data` mudou de `"%d/%m/%Y"` → `"%d-%m-%Y"` (datas com hífen). Arquivo: `services/importacao.py`.
3. **Detecção de duplicatas não funcionava** — A query filtrava por `StatusTransacao.EXECUTADA` mas o enum Python envia `"Executada"` enquanto o PostgreSQL armazena `"EXECUTADA"`. Removido filtro por status (desnecessário) e adicionada comparação case-insensitive com `func.lower(func.trim(...))`. Arquivo: `routers/importacao.py`.
4. **Código Python não recarregava no container** — O uvicorn rodava sem `--reload`, então o volume montado só atualizava templates (Jinja2 re-lê a cada request), mas não código Python. Adicionado `UVICORN_ARGS: "--reload"` no `docker-compose.yml`.

---

## 11. Changelog — Sessão 2026-03-07

### 🐛 Bug Fixes

1. **Calendário desalinhado** — Template `partials/calendario.html` tentava calcular weekday em Jinja2 com lógica incompleta. Corrigido: `primeiro_weekday` agora é calculado no Python (`date.weekday()`) em `routers/dashboard.py` e passado ao template que renderiza divs vazias antes do dia 1.

2. **Enum desalinhado com PostgreSQL** — `StatusTransacao`, `TipoCategoria` e `NaturezaCategoria` armazenavam os names dos enums (ex: `EXECUTADA`) no banco em vez dos values (ex: `Executada`). Adicionado `values_callable=lambda x: [e.value for e in x]` nos 3 campos `Enum()` em `models/transacao.py` e `models/categoria.py`. ⚠️ Dados existentes no PostgreSQL precisam de migration de dados.

3. **Deprecação Pydantic `class Config:`** — `app/config.py` migrado de `class Config: env_file = ".env"` para `model_config = ConfigDict(env_file=".env")`. Warning residual é do `pydantic-settings` internamente.

4. **Deprecação Starlette TemplateResponse** — 20 ocorrências em 5 routers (`contas.py`, `dashboard.py`, `categorias.py`, `transacoes.py`, `importacao.py`) migradas de `TemplateResponse(name, {"request": request, ...})` para `TemplateResponse(request, name, context)`. 63 warnings eliminados.

### ✨ Melhorias

5. **Endpoint PUT `/categorias/{id}`** — Schema `CategoriaUpdate` existia mas o endpoint não. Adicionado com suporte a atualização parcial (nome, tipo, natureza).

6. **Expansão massiva de testes: 27 → 138** — Criados `tests/conftest.py` (fixtures SQLite in-memory), `tests/test_api.py` (40 testes de integração HTTP), `tests/test_schemas.py` (22 testes), `tests/test_models.py` (17 testes). Expandidos `test_importacao.py` (7→21), `test_projecao.py` (9→15), `test_conciliacao.py` (11→19).

7. **Convenções de desenvolvimento** — Criado `.github/copilot-instructions.md` com regras de gerenciamento de dependências, TDD, código Python, templates, Docker, e progresso.

8. **`aiosqlite` no requirements.txt** — Dependência para testes com SQLite async adicionada ao `requirements.txt`.

### 📁 Arquivos Alterados/Criados

| Arquivo | Mudança |
|---|---|
| `app/templates/partials/calendario.html` | Removida lógica Jinja2 de weekday, usa `primeiro_weekday` do backend |
| `app/routers/dashboard.py` | Calcula `primeiro_weekday` + TemplateResponse nova assinatura |
| `app/config.py` | `class Config:` → `model_config = ConfigDict(env_file=".env")` |
| `app/routers/categorias.py` | Novo endpoint PUT + TemplateResponse nova assinatura |
| `app/models/transacao.py` | `values_callable` no Enum StatusTransacao |
| `app/models/categoria.py` | `values_callable` nos Enums TipoCategoria e NaturezaCategoria |
| `app/routers/contas.py` | TemplateResponse nova assinatura (5 ocorrências) |
| `app/routers/transacoes.py` | TemplateResponse nova assinatura (4 ocorrências) |
| `app/routers/importacao.py` | TemplateResponse nova assinatura (2 ocorrências) |
| `tests/conftest.py` | **NOVO** — Fixtures SQLite in-memory + AsyncClient |
| `tests/test_api.py` | **NOVO** — 40 testes integração HTTP |
| `tests/test_schemas.py` | **NOVO** — 22 testes validação Pydantic |
| `tests/test_models.py` | **NOVO** — 17 testes models |
| `tests/test_importacao.py` | Expandido 7→21 testes |
| `tests/test_projecao.py` | Expandido 9→15 testes |
| `tests/test_conciliacao.py` | Expandido 11→19 testes |
| `.github/copilot-instructions.md` | **NOVO** — Convenções de desenvolvimento |
| `requirements.txt` | Adicionado `aiosqlite==0.22.1` |

### ✨ Melhorias

5. **Hot-reload com Docker volume** — Adicionado `volumes: ["./app:/app/app"]` no `docker-compose.yml` para evitar rebuild a cada mudança de código.
6. **Descrição editável na importação** — Na tela de conciliação (`partials/conciliacao_lista.html`), a descrição agora mostra um input editável com a sugestão (ou descrição do banco), e a descrição original do banco em texto pequeno como referência. Funciona tanto para confirmação individual (sincroniza hidden field) quanto para "Confirmar Todas" (lê do input).
7. **Detecção de duplicatas na importação** — Ao importar extrato, cada linha é comparada com transações já existentes no banco (mesma `data_pagamento`, `descricao_banco` case-insensitive e `valor_realizado` com tolerância de R$ 0,01). Duplicatas aparecem com fundo amarelo, badge "⚠️ Duplicada" e botão "✕ Excluir" para remover da lista. Schema `SugestaoConciliacao` ganhou campo `duplicada: bool = False`.

### 📁 Arquivos Alterados

| Arquivo | Mudança |
|---|---|
| `services/importacao.py` | `col_valor=3`, `formato_data="%d-%m-%Y"` |
| `docker-compose.yml` | Volume `./app:/app/app` + `UVICORN_ARGS: "--reload"` |
| `schemas/conciliacao.py` | Campo `duplicada: bool = False` em `SugestaoConciliacao` |
| `routers/importacao.py` | Lógica de detecção de duplicatas (query sem filtro de status, case-insensitive) |
| `templates/partials/conciliacao_lista.html` | Input editável para descrição + UI de duplicatas (badge + botão excluir) |

---

## 12. Changelog — Sessão 2026-03-07 (Projeção Inteligente)

### ✨ Features

1. **Projeção inteligente de saldo com despesas fixas e recorrentes** — O serviço `services/projecao.py` agora gera transações virtuais futuras:
   - **Despesas Fixas (natureza=Fixa):** repetem mensalmente no mesmo dia do mês, indefinidamente, até o fim do período de projeção. Ex: Aluguel dia 5 → projeta dia 5 de cada mês futuro.
   - **Despesas Recorrentes (natureza=Recorrente):** usam `parcela_atual` e `total_parcelas` para calcular quantas parcelas restam e projetá-las mensalmente. Ex: Notebook parcela 3/12 → projeta parcelas 4 a 12.
   - **Despesas Variáveis:** não geram projeções, aparecem apenas quando lançadas.
   - **Dedup:** não duplica meses que já possuem transação real para a mesma (categoria_id, descricao).
   - Ajuste automático para meses mais curtos (ex: dia 31 → dia 28 em fevereiro).

2. **Seletor de dias para projeção** — O dashboard agora permite escolher o horizonte de projeção: 30, 60, 90, 180 dias ou 1 ano. Parâmetro `dias_futuro` substitui o antigo `meses`.

3. **Campos de parcela no model Transacao** — Adicionados `parcela_atual` e `total_parcelas` (ambos opcionais) ao model, schemas e formulário de transação. O form exibe os campos de parcela apenas quando a categoria selecionada é "Recorrente".

4. **Função `_add_months`** — Helper para adicionar N meses a uma data com ajuste automático do dia para meses mais curtos (ex: Jan 31 + 1 mês = Feb 28).

5. **Função `_gerar_virtuais`** — Core da lógica de projeção. Recebe transações reais e gera virtuais futuros baseados na natureza da categoria. Usado tanto pela versão async quanto pela sync.

### 📊 Testes

6. **Expansão de testes de projeção: 15 → 32** — 17 novos testes cobrindo:
   - `TestAddMonths` (5 testes): básico, fim mês curto, ano bissexto, virada de ano, múltiplos meses.
   - `TestProjecaoVirtuais` (12 testes): fixa projeta futuros, recorrente projeta parcelas, variável não projeta, dedup mês existente, sem categoria, recorrente sem parcelas, última parcela, ajuste dia mês curto, múltiplas fixas independentes, receita fixa positiva, `_gerar_virtuais` isolado, descrição com número de parcela.

### 📁 Arquivos Alterados

| Arquivo | Mudança |
|---|---|
| `app/models/transacao.py` | Adicionados `parcela_atual: int \| None` e `total_parcelas: int \| None` |
| `app/schemas/transacao.py` | Campos `parcela_atual` e `total_parcelas` em Create/Update/Read |
| `app/services/projecao.py` | Reescrito: `_add_months`, `_gerar_virtuais`, projeção com virtuais, `selectinload(categoria)` |
| `app/routers/dashboard.py` | `meses` → `dias_futuro`, passa `dias_futuro` ao template |
| `app/routers/transacoes.py` | Criação e atualização de transações com campos de parcela |
| `app/templates/dashboard.html` | Seletor de dias (30/60/90/180/365), preserva `dias_futuro` na URL |
| `app/templates/partials/transacao_form.html` | Campos de parcela (visíveis quando categoria=Recorrente), JS toggle |
| `tests/test_projecao.py` | 15 → 32 testes (3 classes: TestAddMonths, TestProjecaoVirtuais + existentes) |
| `.prompts/progresso.md` | Atualizado com changelog e contagens |

---

## 13. Changelog — Sessão 2026-03-07 (Variáveis + Esporádica)

### ✨ Features

1. **Projeção de despesas variáveis por média mensal** — Categorias com natureza "Variável" (ex: Alimentação, Supermercado, Transporte) agora projetam para meses futuros usando a média dos totais mensais históricos daquela categoria. A projeção aparece no dia 15 de cada mês futuro. Meses incompletos (mês atual) são excluídos do cálculo; se só há dados do mês corrente, usa como fallback. Transações de descrições diferentes são agrupadas pela `categoria_id`.

2. **Nova natureza "Esporádica"** — Adicionada ao enum `NaturezaCategoria`. Despesas esporádicas (ex: presentes, viagens, lazer) **não geram projeções futuras**. Isso separa gastos imprevisíveis/únicos (Esporádica) dos gastos variáveis mas recorrentes e previsíveis (Variável).

3. **Função `_calcular_media_mensal`** — Helper que agrupa transações por (ano, mês), soma os valores de cada mês, exclui o mês corrente (incompleto), e retorna a média dos totais mensais.

4. **Seed atualizado com Esporádica** — Categorias de despesa reclassificadas:
   - **Variável** (projetável): Alimentação, Supermercado, Transporte, Saúde
   - **Esporádica** (não projetável): Lazer, Vestuário, Educação, Presentes, Viagens, Outros
   - Adicionadas categorias novas: "Presentes" e "Viagens" (26 categorias no seed)

5. **Migration Alembic para enum** — Gerada migration que executa `ALTER TYPE naturezacategoria ADD VALUE IF NOT EXISTS 'Esporádica'` no PostgreSQL.

### 📊 Testes

6. **Expansão de testes de projeção: 32 → 45** — 13 novos testes:
   - `TestProjecaoEsporadica` (3 testes): esporádica não projeta, `_gerar_virtuais` retorna vazio, mix esporádica+fixa independentes.
   - `TestProjecaoVariavelMedia` (5 testes): média de 2 meses, fallback mês atual, agrupamento por categoria, não duplica mêses com real, receita variável positiva.
   - `TestCalcularMediaMensal` (5 testes): média básica, exclui mês atual, fallback mês atual, sem transações, múltiplas no mesmo mês.
   - `test_despesa_variavel_nao_projeta` → renomeado para `test_despesa_variavel_projeta_media`.

### 📁 Arquivos Alterados

| Arquivo | Mudança |
|---|---|
| `app/models/categoria.py` | `NaturezaCategoria.ESPORADICA = "Esporádica"` adicionado |
| `app/services/projecao.py` | `_gerar_virtuais` com lógica Variável (média) e Esporádica (skip); `_calcular_media_mensal` |
| `scripts/seed.py` | Reclassificação: Lazer/Vestuário/Educação/Outros → Esporádica; +Presentes, +Viagens |
| `tests/test_projecao.py` | 32 → 45 testes (+3 Esporádica, +5 Variável, +5 Média) |
| `tests/test_models.py` | Enum Esporádica no test_natureza + contagem 3→4 |
| `alembic/versions/929353c776fe_*.py` | Migration: ALTER TYPE naturezacategoria ADD VALUE 'Esporádica' |
| `.prompts/progresso.md` | Atualizado com changelog e contagens |

## 14. Changelog — Sessão 2026-03-07 (Dark Mode + Filtros Botões)

### O que foi feito

1. **Dark Mode completo** — Implementado em toda a aplicação
   - `darkMode: 'class'` habilitado no Tailwind config
   - Toggle sol/lua na navbar com persistência via `localStorage`
   - Detecta preferência do sistema (`prefers-color-scheme: dark`) no primeiro acesso
   - Script no `<head>` previne flash branco (FOUC)
   - CSS global para `select`, `input`, `textarea` em dark mode
   - Todos os templates atualizados com classes `dark:` (13 arquivos)

2. **Filtros de Transações com Botões** — UX de 1 clique
   - Meses: 12 botões-pill (Jan–Dez) com navegação de ano (setas ◀ ▶)
   - Contas: botões "Todas" + cada conta cadastrada
   - Botão ativo destacado com `bg-primary-600 text-white`
   - Removido o form GET com selects + botão "Filtrar" (2 cliques → 1 clique)

3. **Bug fix: filtro "Todas" contas** — Corrigido
   - Antes: `<select>` enviava `conta_id=` (string vazia) → FastAPI falhava ao parsear `int | None`
   - Agora: botão "Todas" simplesmente não inclui `conta_id` na URL → FastAPI recebe `None`

### Testes
- **168 passed, 0 failed** — Nenhum teste quebrou

### Arquivos alterados

| Arquivo | Mudança |
|---|---|
| `app/templates/base.html` | Dark mode infra (config, toggle, CSS global, script), modal e navbar com `dark:` |
| `app/templates/transacoes.html` | Filtros trocados de selects para botões-link + dark mode |
| `app/templates/dashboard.html` | Dark mode em cards, gráfico, calendário |
| `app/templates/categorias.html` | Dark mode em formulário e lista |
| `app/templates/contas.html` | Dark mode em formulário e lista |
| `app/templates/importacao.html` | Dark mode em upload, info box |
| `app/templates/partials/transacoes_lista.html` | Dark mode na tabela |
| `app/templates/partials/categorias_lista.html` | Dark mode na tabela |
| `app/templates/partials/contas_lista.html` | Dark mode nos cards |
| `app/templates/partials/transacao_form.html` | Dark mode no formulário modal |
| `app/templates/partials/calendario.html` | Dark mode no grid do calendário |
| `app/templates/partials/conciliacao_lista.html` | Dark mode na tabela de conciliação |
| `.prompts/progresso.md` | Atualizado com changelog |

## 15. Changelog — Sessão 2026-11-14 (Responsividade Mobile)

### O que foi feito

- **Navbar mobile**: menu hambúrguer (`sm:hidden`); links gerados de uma única lista `nav_items` (desktop + mobile).
- **Modal**: bottom-sheet no mobile (`items-end`, `rounded-t-2xl`), padding reduzido.
- **FAB** e `main` com espaçamentos menores; `pb-24` no mobile para o FAB não cobrir conteúdo.
- **iOS**: inputs/selects com `font-size: 16px` abaixo de 640px (evita zoom automático).
- **Dashboard**: filtros em grid 2 colunas no mobile; gráfico `h-64` com menos ticks, fonte menor e eixo Y abreviado (`R$ 1,5k`).
- **Calendário**: células menores, saldo diário oculto no mobile (só movimentação), legenda com wrap.
- **Tabelas**: colunas Categoria/Status (transações), Tipo/Detalhes (projeção) ocultas no mobile, com info resumida dentro da célula principal; datas curtas (`dd/mm`).
- **Formulários** (categorias, contas, importação): campos e botões `w-full` no mobile.
- **Conciliação**: header com wrap, `whitespace-nowrap` em data/valor, input com largura mínima (tabela rola horizontalmente).

### Testes
- **168 passed, 0 failed**

## 16. Changelog — Integração Ollama (classificação + chat)

### O que foi feito
- `app/services/ollama.py`: cliente httpx (JSON schema / streaming), semáforo global (1 inferência por vez), `OllamaIndisponivel`.
- `app/services/classificador_llm.py`: 4º fallback da conciliação para linhas `nova` (`origem="llm"`, score 40); cache por descrição, circuit breaker, validação de id/tipo pelo sinal do valor.
- `app/services/chat_financeiro.py` + `app/routers/chat.py` + `chat.html`: página `/chat` com streaming; contexto calculado pelo app; histórico no navegador.
- Config `OLLAMA_*` (desligado por padrão), serviço `ollama` no docker-compose (mem_limit 3g), badge "🤖 IA" na conciliação, item "Chat" no menu.
- Testes novos em `tests/test_ollama.py` (httpx.MockTransport).

### Débitos / pendências
- Testes: 186 (168 + 18 novos em `test_ollama.py`); `conftest.py` força `OLLAMA_ENABLED=False` para isolar do `.env` local.
- Modelo baixado automaticamente pelo entrypoint do serviço `ollama` no compose.
- Latência em CPU: avaliar classificação assíncrona se extratos grandes ficarem lentos.
