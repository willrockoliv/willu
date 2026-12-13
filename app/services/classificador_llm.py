"""
Classificação de transações via modelo de decisão local (Ollama /v1/systemone, ex.: d1-omni:600m).
Usado como 4º fallback da conciliação manual e na sincronização automática com a Pluggy.

Fluxo de `ClassificadorLLM.classificar`:
1. Memória: se o usuário já categorizou MANUALMENTE o mesmo estabelecimento (sempre com o mesmo nome de
   categoria), usa essa categoria sem chamar a IA (confiança 1.0).
2. IA escolhe entre os NOMES de categoria do tipo (Moradia Fixa/Recorrente/... viram uma opção só), recebendo
   pistas sobre o estabelecimento, parcela, meio (cartão/corrente), categoria da Pluggy e exemplos parecidos
   categorizados pelo usuário. Só aceita se a probabilidade atingir OLLAMA_CLASSIF_MIN_CONF.
3. Natureza (variante do nome): parcela "x/y" → Recorrente; senão histórico do usuário; senão pergunta à IA.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.categoria import Categoria
from app.models.conta import Conta, TipoConta
from app.models.transacao import Transacao
from app.schemas.conciliacao import SugestaoConciliacao
from app.services import ollama
from app.services.categorizacao_dicas import (
    MemoriaCategorias,
    estabelecimento_sync,
    extrair_parcela_sync,
    formatar_exemplos_sync,
    montar_memoria_sync,
    natureza_padrao_sync,
    nome_grupo_sync,
    pistas_sync,
    resolver_natureza_sync,
)

logger = logging.getLogger(__name__)

OPCAO_NENHUMA = "nenhuma"
# Perguntas "choice" aceitam 2–26 opções; 1 vaga é da opção "nenhuma".
MAX_CATEGORIAS_POR_PERGUNTA = 25
INSTRUCAO = (
    "Qual categoria de finanças pessoais do usuário melhor descreve esta transação de extrato bancário ou "
    "fatura de cartão brasileiro? As descrições vêm abreviadas e cortadas: 'Ifd*' = iFood; 'Dl*', 'Ebn*', "
    "'Pg*', 'Mp*' e 'Evo*' são intermediadores de pagamento e o estabelecimento real vem depois do '*'; "
    "'x/y' no fim = parcela x de y. Use as 'pistas' (o que já sabemos sobre o estabelecimento) e siga os "
    "'exemplos_do_usuario' (como o próprio usuário categorizou transações parecidas) quando forem do mesmo "
    "estabelecimento. Escolha 'nenhuma' só se nenhuma categoria servir."
)
INSTRUCAO_NATUREZA = (
    "Esta transação é da categoria '{nome}'. Qual a natureza dela para o orçamento do usuário?"
)
DESCRICAO_NATUREZA = {
    "Fixa": "Fixa: mesmo valor todo mês (aluguel, mensalidade, assinatura, plano)",
    "Variável": "Variável: gasto frequente com valor que muda (mercado, delivery, corrida de app, farmácia)",
    "Esporádica": "Esporádica: gasto eventual, sem regularidade (compra pontual, viagem, presente, conserto)",
    "Recorrente": "Recorrente: compra parcelada (parcela x de y)",
}
CONFIANCA_MEMORIA = 1.0


@dataclass
class Classificacao:
    categoria: dict
    confianca: float
    origem: str = "ia"  # "ia" | "historico"


def _tipo_esperado(valor: float) -> str:
    return "Receita" if valor >= 0 else "Despesa"


def categorias_do_tipo_sync(categorias: list[dict], valor: float) -> list[dict]:
    """categorias: [{id, nome, tipo, natureza}]. Mantém só as do tipo compatível com o sinal do valor."""
    tipo = _tipo_esperado(valor)
    return [c for c in categorias if c["tipo"] == tipo]


def agrupar_categorias_sync(categorias: list[dict]) -> list[list[dict]]:
    """Agrupa categorias de mesmo nome (ignorando caixa/espaços); a de menor id representa o grupo."""
    grupos: dict[str, list[dict]] = {}
    for c in sorted(categorias, key=lambda c: c["id"]):
        grupos.setdefault(nome_grupo_sync(c["nome"]), []).append(c)
    return list(grupos.values())


def montar_estado_sync(
    descricao: str,
    valor: float,
    categoria_banco: str | None = None,
    *,
    meio: str | None = None,
    parcela: tuple[int, int] | None = None,
    estabelecimento: str | None = None,
    pistas: list[str] | None = None,
    exemplos: str | None = None,
) -> dict:
    estado = {
        "descricao": descricao.strip(),
        "valor": f"R$ {abs(valor):.2f}",
        "tipo": _tipo_esperado(valor),
    }
    if meio:
        estado["meio"] = meio
    if parcela:
        estado["parcelamento"] = f"parcela {parcela[0]} de {parcela[1]}"
    if estabelecimento:
        estado["estabelecimento"] = estabelecimento
    if categoria_banco:
        estado["categoria_do_banco"] = categoria_banco
    if pistas:
        estado["pistas"] = "; ".join(pistas)
    if exemplos:
        estado["exemplos_do_usuario"] = exemplos
    return estado


def montar_pergunta_sync(categorias: list[dict]) -> dict:
    criterios = {f"c{c['id']}": c["nome"].strip() for c in categorias}
    criterios[OPCAO_NENHUMA] = "Nenhuma das categorias listadas"
    return {"type": "choice", "instructions": INSTRUCAO, "criteria": criterios}


def montar_perguntas_sync(categorias: list[dict]) -> dict[str, dict]:
    """Uma pergunta por bloco de até 25 categorias (todas já do mesmo tipo)."""
    blocos = [
        categorias[i:i + MAX_CATEGORIAS_POR_PERGUNTA]
        for i in range(0, len(categorias), MAX_CATEGORIAS_POR_PERGUNTA)
    ]
    return {f"bloco_{n}": montar_pergunta_sync(bloco) for n, bloco in enumerate(blocos)}


def montar_pergunta_natureza_sync(variantes: list[dict]) -> dict:
    criterios = {
        f"c{v['id']}": DESCRICAO_NATUREZA.get(v.get("natureza"), v.get("natureza") or v["nome"])
        for v in variantes
    }
    return {
        "type": "choice",
        "instructions": INSTRUCAO_NATUREZA.format(nome=variantes[0]["nome"].strip()),
        "criteria": criterios,
    }


def parse_decisao_sync(resposta, categorias: list[dict]) -> Classificacao | None:
    """
    Interpreta a resposta de uma pergunta "choice". Retorna None para "nenhuma",
    ids desconhecidos/incompatíveis ou formato inválido. Não aplica o limiar de confiança.
    """
    if not isinstance(resposta, dict):
        return None
    escolha = resposta.get("choice")
    if not isinstance(escolha, str) or not escolha.startswith("c"):
        return None
    try:
        cat_id = int(escolha[1:])
    except ValueError:
        return None
    categoria = next((c for c in categorias if c["id"] == cat_id), None)
    if categoria is None:
        return None
    probabilidades = resposta.get("probabilities")
    prob = probabilidades.get(escolha) if isinstance(probabilidades, dict) else None
    if prob is None:
        prob = resposta.get("confidence")
    try:
        confianca = float(prob)
    except (TypeError, ValueError):
        return None
    if not 0.0 <= confianca <= 1.0:
        return None
    return Classificacao(categoria=categoria, confianca=confianca)


class ClassificadorLLM:
    """Estado por lote: memória manual, cache por descrição e circuit breaker após a 1ª falha do Ollama."""

    def __init__(
        self,
        categorias: list[dict],
        transport: httpx.AsyncBaseTransport | None = None,
        confianca_minima: float | None = None,
        memoria: MemoriaCategorias | None = None,
    ):
        self.categorias = categorias
        self.transport = transport
        self.confianca_minima = (
            get_settings().OLLAMA_CLASSIF_MIN_CONF if confianca_minima is None else confianca_minima
        )
        self.memoria = memoria or MemoriaCategorias()
        self._cache: dict[tuple, Classificacao | None] = {}
        self.quebrado = False

    def _ia_disponivel(self) -> bool:
        return not self.quebrado and ollama.habilitado()

    async def _decidir(self, estado: dict, categorias: list[dict]) -> Classificacao | None:
        perguntas = montar_perguntas_sync(categorias)
        respostas = await ollama.decidir(estado, perguntas, transport=self.transport)
        vencedores = []
        for nome in perguntas:
            resultado = parse_decisao_sync(respostas.get(nome), categorias)
            if resultado:
                vencedores.append(resultado)
        if len(vencedores) <= 1:
            return vencedores[0] if vencedores else None
        # Torneio: rodada final entre os vencedores de cada bloco
        finalistas = [v.categoria for v in vencedores][:MAX_CATEGORIAS_POR_PERGUNTA]
        respostas = await ollama.decidir(
            estado, {"final": montar_pergunta_sync(finalistas)}, transport=self.transport
        )
        return parse_decisao_sync(respostas.get("final"), finalistas)

    async def _escolher_variante(
        self, variantes: list[dict], parcelada: bool, naturezas: list[str], estado: dict
    ) -> dict:
        """Natureza entre categorias de mesmo nome: regras/histórico; se ambíguo, pergunta à IA."""
        escolhida = resolver_natureza_sync(variantes, parcelada, naturezas)
        if escolhida:
            return escolhida
        if self._ia_disponivel():
            candidatas = [v for v in variantes if v.get("natureza") != "Recorrente"] or variantes
            try:
                respostas = await ollama.decidir(
                    estado, {"natureza": montar_pergunta_natureza_sync(candidatas)}, transport=self.transport
                )
                resultado = parse_decisao_sync(respostas.get("natureza"), candidatas)
                if resultado:
                    return resultado.categoria
            except ollama.OllamaIndisponivel as exc:
                logger.warning("Classificação por IA indisponível: %s", exc)
                self.quebrado = True
        return natureza_padrao_sync(variantes)

    async def classificar(
        self,
        descricao: str,
        valor: float,
        categoria_banco: str | None = None,
        *,
        meio: str | None = None,
        parcela: tuple[int, int] | None = None,
    ) -> Classificacao | None:
        if not descricao.strip():
            return None
        candidatas = categorias_do_tipo_sync(self.categorias, valor)
        if not candidatas:
            return None
        tipo = _tipo_esperado(valor)
        parcela = parcela or extrair_parcela_sync(descricao)
        parcelada = parcela is not None
        chave = (descricao.strip().lower(), tipo, (categoria_banco or "").lower(), meio, parcelada)
        if chave in self._cache:
            return self._cache[chave]
        grupos = {nome_grupo_sync(g[0]["nome"]): g for g in agrupar_categorias_sync(candidatas)}
        intermediador = estabelecimento_sync(descricao)
        semelhantes = self.memoria.semelhantes(descricao, tipo)
        estado = montar_estado_sync(
            descricao, valor, categoria_banco, meio=meio, parcela=parcela,
            estabelecimento=intermediador[1] if intermediador else None,
            pistas=pistas_sync(descricao), exemplos=formatar_exemplos_sync(semelhantes),
        )

        exatos = self.memoria.grupo_unanime(descricao, tipo)
        variantes = grupos.get(nome_grupo_sync(exatos[0].categoria["nome"])) if exatos else None
        if variantes:
            naturezas = [e.categoria.get("natureza") for e in exatos if e.parcelada == parcelada]
            categoria = await self._escolher_variante(variantes, parcelada, naturezas, estado)
            resultado = Classificacao(categoria, CONFIANCA_MEMORIA, "historico")
            self._cache[chave] = resultado
            return resultado

        if not self._ia_disponivel():
            return None
        try:
            resultado = await self._decidir(estado, [g[0] for g in grupos.values()])
        except ollama.OllamaIndisponivel as exc:
            logger.warning("Classificação por IA indisponível: %s", exc)
            self.quebrado = True
            return None
        if resultado and resultado.confianca < self.confianca_minima:
            resultado = None
        if resultado:
            grupo = nome_grupo_sync(resultado.categoria["nome"])
            naturezas = [e.categoria.get("natureza") for e in semelhantes
                         if nome_grupo_sync(e.categoria["nome"]) == grupo and e.parcelada == parcelada]
            categoria = await self._escolher_variante(grupos[grupo], parcelada, naturezas, estado)
            resultado = Classificacao(categoria, resultado.confianca)
        self._cache[chave] = resultado
        return resultado

    async def aplicar(self, sugestao: SugestaoConciliacao) -> SugestaoConciliacao:
        """Preenche sugestões 'nova' (sem match) com a categoria sugerida pela IA."""
        if sugestao.origem != "nova":
            return sugestao
        linha = sugestao.linha_extrato
        resultado = await self.classificar(linha.descricao, linha.valor)
        if resultado:
            sugestao.categoria_id = resultado.categoria["id"]
            sugestao.categoria_nome = resultado.categoria["nome"]
            sugestao.score = round(resultado.confianca * 100, 1)
            sugestao.origem = "llm"
        return sugestao


async def categorizar_transacoes(
    db: AsyncSession,
    itens: list[tuple[Transacao, str | None]],
    transport: httpx.AsyncBaseTransport | None = None,
    ao_processar: Callable[[bool], None] | None = None,
    deve_parar: Callable[[], bool] | None = None,
    sobrescrever_ia: bool = False,
) -> dict:
    """
    Categoriza transações sem categoria. itens: [(transacao, categoria_do_banco)] — sem categoria do banco
    no item, usa a gravada na transação (Pluggy).
    Grava categoria_id + categoria_confianca; abaixo do limiar a transação fica sem categoria.
    `sobrescrever_ia`: refaz também as já categorizadas pela IA (categoria_confianca preenchida) — se a nova
    classificação não decidir, a categoria anterior da IA é removida. Categorias manuais nunca são tocadas.
    `ao_processar(categorizada)` é chamado após cada transação classificada (progresso);
    `deve_parar()` é checado antes de cada uma (cancelamento — o que já foi classificado é mantido).
    """
    resumo = {"categorizadas": 0, "sem_categoria": 0, "ia_indisponivel": False}
    if not itens:
        return resumo
    if not ollama.habilitado():
        resumo["sem_categoria"] = len(itens)
        resumo["ia_indisponivel"] = True
        return resumo
    classificador = await criar_classificador(db, transport=transport)
    conta_ids = {t.conta_id for t, _ in itens}
    tipos_conta = dict((await db.execute(
        select(Conta.id, Conta.tipo).where(Conta.id.in_(conta_ids))
    )).all())
    for transacao, categoria_banco in itens:
        if deve_parar and deve_parar():
            break
        if transacao.transferencia:
            continue
        da_ia = transacao.categoria_confianca is not None
        if transacao.categoria_id is not None and not (sobrescrever_ia and da_ia):
            continue
        parcela = (
            (transacao.parcela_atual, transacao.total_parcelas)
            if transacao.parcela_atual and transacao.total_parcelas else None
        )
        tipo_conta = tipos_conta.get(transacao.conta_id)
        resultado = await classificador.classificar(
            transacao.descricao_banco or transacao.descricao,
            float(transacao.valor_efetivo),
            categoria_banco or transacao.categoria_banco,
            meio=tipo_conta.value.lower() if isinstance(tipo_conta, TipoConta) else None,
            parcela=parcela,
        )
        if resultado:
            transacao.categoria_id = resultado.categoria["id"]
            transacao.categoria_confianca = Decimal(f"{resultado.confianca:.3f}")
            resumo["categorizadas"] += 1
        else:
            if sobrescrever_ia and da_ia:
                transacao.categoria_id = None
                transacao.categoria_confianca = None
            resumo["sem_categoria"] += 1
        if ao_processar:
            ao_processar(bool(resultado))
    resumo["ia_indisponivel"] = classificador.quebrado
    await db.flush()
    return resumo


async def carregar_categorias(db: AsyncSession) -> list[dict]:
    result = await db.execute(select(Categoria).order_by(Categoria.nome))
    return [
        {"id": c.id, "nome": c.nome, "tipo": c.tipo.value, "natureza": c.natureza.value}
        for c in result.scalars().all()
    ]


async def carregar_memoria(db: AsyncSession, categorias: list[dict]) -> MemoriaCategorias:
    """Exemplos = transações categorizadas manualmente (sem categoria_confianca), fora transferências."""
    linhas = (await db.execute(
        select(Transacao.descricao_banco, Transacao.descricao, Transacao.categoria_id, Transacao.total_parcelas)
        .where(
            Transacao.categoria_id.is_not(None),
            Transacao.categoria_confianca.is_(None),
            Transacao.transferencia.is_(False),
        )
    )).all()
    return montar_memoria_sync(
        [(banco or descricao, categoria_id, bool(total)) for banco, descricao, categoria_id, total in linhas],
        categorias,
    )


async def criar_classificador(
    db: AsyncSession, transport: httpx.AsyncBaseTransport | None = None
) -> ClassificadorLLM:
    categorias = await carregar_categorias(db)
    return ClassificadorLLM(categorias, transport=transport, memoria=await carregar_memoria(db, categorias))
