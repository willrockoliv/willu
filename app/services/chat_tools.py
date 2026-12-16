"""
Tools do chat financeiro (function calling do Ollama).
O modelo escolhe a consulta; filtros e totais são calculados aqui, nunca pelo LLM.
"""

import json
import re
import unicodedata
from collections import defaultdict
from datetime import date

from dateutil.relativedelta import relativedelta
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.categoria import Categoria
from app.models.conta import Conta
from app.models.projecao import StatusSugestao, SugestaoProjecao
from app.models.transacao import StatusTransacao, Transacao
from app.services import sugestoes_projecao
from app.services.contas import listar_contas
from app.services.dashboard import resumos_cartoes

MAX_LINHAS = 40
MAX_DIAS_PERIODO = 732
MAX_TAMANHO_REGEX = 100
STATUS = [s.value for s in StatusTransacao]
SEM_CATEGORIA = "Sem categoria"
# Grupo quantificado contendo quantificador, ex.: (a+)+ — backtracking exponencial
_REGEX_PERIGOSA = re.compile(r"\([^)]*[+*}][^)]*\)\s*[+*{]")

_PERIODO = {
    "data_inicio": {"type": "string", "description": "Data inicial (AAAA-MM-DD), inclusiva."},
    "data_fim": {"type": "string", "description": "Data final (AAAA-MM-DD), inclusiva."},
}
_CONTA = {"type": "string", "description": "Parte do nome da conta (ex.: 'Nubank'). Opcional."}
_STATUS = {
    "type": "string", "enum": STATUS,
    "description": "Executada = já aconteceu; Projetada = prevista/futura. Omita para considerar ambas.",
}


def _tool(nome: str, descricao: str, propriedades: dict | None = None, obrigatorios: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": nome,
            "description": descricao,
            "parameters": {"type": "object", "properties": propriedades or {}, "required": obrigatorios or []},
        },
    }


TOOLS = [
    _tool(
        "consultar_transacoes",
        "Lista as transações de um período com totais já calculados (receitas, despesas, saldo). "
        "Filtros opcionais: conta, categoria, descrição (regex) e status.",
        {
            **_PERIODO,
            "conta": _CONTA,
            "categoria": {"type": "string", "description": f"Nome da categoria ou '{SEM_CATEGORIA}'. Opcional."},
            "descricao_regex": {
                "type": "string",
                "description": "Expressão regular aplicada à descrição, sem diferenciar maiúsculas (ex.: 'uber|99'). Opcional.",
            },
            "status": _STATUS,
            "ordem": {
                "type": "string", "enum": ["data", "valor"],
                "description": "'data' (padrão, mais antigas primeiro) ou 'valor' (maiores valores primeiro).",
            },
            "incluir_transferencias": {
                "type": "boolean",
                "description": "Inclui transferências entre contas próprias, como pagamento de fatura (padrão: false).",
            },
        },
        ["data_inicio", "data_fim"],
    ),
    _tool(
        "resumo_por_categoria",
        "Totais e média mensal de despesas e receitas por categoria e por natureza "
        "(Fixa, Recorrente, Variável, Esporádica) em um período, com percentual (sem transferências). "
        "Use para análises de gastos e custos fixos/variáveis.",
        {**_PERIODO, "conta": _CONTA, "status": _STATUS},
        ["data_inicio", "data_fim"],
    ),
    _tool(
        "resumo_mensal",
        "Receitas, despesas e saldo de cada mês em um período (sem transferências).",
        {**_PERIODO, "conta": _CONTA, "status": _STATUS},
        ["data_inicio", "data_fim"],
    ),
    _tool("listar_contas", "Saldo atual das contas correntes e fatura em aberto dos cartões de crédito."),
    _tool("listar_categorias", "Categorias cadastradas, com tipo (Receita/Despesa) e natureza."),
    _tool(
        "sugerir_projecoes",
        "Procura no histórico gastos e receitas que ainda não estão na projeção de saldo (anuais, assinaturas "
        "novas, parcelas) e cria sugestões para o usuário aprovar ou reprovar no dashboard. Já considera as "
        "decisões anteriores do usuário. Use quando ele pedir sugestões ou perguntar o que falta na projeção.",
        {"conta": _CONTA},
    ),
    _tool(
        "consultar_decisoes_projecao",
        "Sugestões de projeção que o usuário já aprovou ou reprovou, com o motivo. "
        "Use para explicar por que algo não foi sugerido.",
    ),
]

LINK_REVISAR_SUGESTOES = "../?painel=projecoes"



# ── Validação dos argumentos ──


def _normalizar(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return sem_acento.casefold().strip()


def _texto(args: dict, campo: str) -> str | None:
    valor = args.get(campo)
    if valor is None:
        return None
    return str(valor).strip() or None


def periodo_sync(args: dict) -> tuple[date, date]:
    datas = []
    for campo in ("data_inicio", "data_fim"):
        valor = _texto(args, campo)
        if valor is None:
            raise ValueError(f"Parâmetro obrigatório ausente: {campo}")
        try:
            datas.append(date.fromisoformat(valor))
        except ValueError:
            raise ValueError(f"{campo} deve estar no formato AAAA-MM-DD (recebido: {valor!r})") from None
    inicio, fim = datas
    if inicio > fim:
        raise ValueError("data_inicio deve ser anterior ou igual a data_fim")
    if (fim - inicio).days > MAX_DIAS_PERIODO:
        raise ValueError("Período máximo é de 2 anos; divida a consulta")
    return inicio, fim


def _resolver_nome(valor: str, nomes: list[str], rotulo: str) -> set[str]:
    alvo = _normalizar(valor)
    exatos = {n for n in nomes if _normalizar(n) == alvo}
    encontrados = exatos or {n for n in nomes if alvo in _normalizar(n)}
    if not encontrados:
        raise ValueError(f"{rotulo} '{valor}' não encontrada. Opções: {', '.join(nomes)}")
    return encontrados


def filtros_sync(args: dict, contas: list[str], categorias: list[str]) -> dict:
    """Valida os filtros opcionais; nomes inexistentes viram erro listando as opções válidas."""
    filtros: dict = {
        "transferencias": str(args.get("incluir_transferencias", "")).strip().lower() in ("true", "1", "sim"),
    }
    if conta := _texto(args, "conta"):
        filtros["contas"] = _resolver_nome(conta, contas, "Conta")
    if categoria := _texto(args, "categoria"):
        if _normalizar(categoria) in (_normalizar(SEM_CATEGORIA), "nenhuma"):
            filtros["categorias"] = {None}
        else:
            filtros["categorias"] = _resolver_nome(categoria, categorias, "Categoria")
    if regex := _texto(args, "descricao_regex"):
        if len(regex) > MAX_TAMANHO_REGEX:
            raise ValueError(f"descricao_regex deve ter no máximo {MAX_TAMANHO_REGEX} caracteres")
        if _REGEX_PERIGOSA.search(regex):
            raise ValueError("descricao_regex não pode ter quantificadores aninhados, ex.: (a+)+")
        try:
            filtros["regex"] = re.compile(regex, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"descricao_regex inválida: {exc}") from None
    if status := _texto(args, "status"):
        validos = {_normalizar(s): s for s in STATUS}
        if _normalizar(status) not in validos:
            raise ValueError(f"status deve ser um de: {', '.join(STATUS)}")
        filtros["status"] = validos[_normalizar(status)]
    return filtros


# ── Consultas puras (transações como dicts) ──


def filtrar_sync(transacoes: list[dict], inicio: date, fim: date, filtros: dict) -> list[dict]:
    """
    transacoes: [{data, descricao, descricao_banco, conta, categoria, valor, status, transferencia}]
    `data` é a data de competência (pagamento ou vencimento).
    """
    regex = filtros.get("regex")

    def passa(t: dict) -> bool:
        if not inicio <= t["data"] <= fim:
            return False
        if t["transferencia"] and not filtros.get("transferencias"):
            return False
        if "contas" in filtros and t["conta"] not in filtros["contas"]:
            return False
        if "categorias" in filtros and t["categoria"] not in filtros["categorias"]:
            return False
        if "status" in filtros and t["status"] != filtros["status"]:
            return False
        if regex and not (regex.search(t["descricao"]) or regex.search(t.get("descricao_banco") or "")):
            return False
        return True

    return [t for t in transacoes if passa(t)]


def _totais(transacoes: list[dict]) -> dict:
    receitas = sum(t["valor"] for t in transacoes if t["valor"] > 0)
    despesas = -sum(t["valor"] for t in transacoes if t["valor"] < 0)
    return {"receitas": round(receitas, 2), "despesas": round(despesas, 2), "saldo": round(receitas - despesas, 2)}


def _periodo_dict(inicio: date, fim: date) -> dict:
    return {"inicio": inicio.isoformat(), "fim": fim.isoformat()}


def consultar_transacoes_sync(
    transacoes: list[dict], inicio: date, fim: date, filtros: dict, ordem: str = "data"
) -> dict:
    encontradas = filtrar_sync(transacoes, inicio, fim, filtros)
    if ordem == "valor":
        encontradas.sort(key=lambda t: -abs(t["valor"]))
    else:
        encontradas.sort(key=lambda t: t["data"])
    linhas = []
    for t in encontradas[:MAX_LINHAS]:
        linha = {
            "data": t["data"].isoformat(),
            "descricao": t["descricao"],
            "valor": round(t["valor"], 2),
            "conta": t["conta"],
            "categoria": t["categoria"] or SEM_CATEGORIA,
            "status": t["status"],
        }
        if t["transferencia"]:
            linha["transferencia"] = True
        linhas.append(linha)
    resultado = {
        "periodo": _periodo_dict(inicio, fim),
        "quantidade": len(encontradas),
        **_totais(encontradas),
        "transacoes": linhas,
    }
    if len(encontradas) > MAX_LINHAS:
        resultado["aviso"] = (
            f"Mostrando {MAX_LINHAS} de {len(encontradas)} transações; os totais consideram todas. "
            "Refine os filtros ou o período para ver as demais."
        )
    return resultado


def _meses_no_periodo(inicio: date, fim: date) -> int:
    return (fim.year - inicio.year) * 12 + fim.month - inicio.month + 1


def _agrupar(transacoes: list[dict], chave, total: float, meses: int) -> list[dict]:
    grupos: dict[str, dict] = {}
    for t in transacoes:
        nome = chave(t)
        g = grupos.setdefault(nome, {"total": 0.0, "quantidade": 0, "natureza": t.get("natureza")})
        g["total"] += abs(t["valor"])
        g["quantidade"] += 1
    return [
        {"nome": nome, "natureza": g["natureza"], "total": round(g["total"], 2),
         "media_mensal": round(g["total"] / meses, 2), "percentual": round(g["total"] / total * 100, 1),
         "quantidade": g["quantidade"]}
        for nome, g in sorted(grupos.items(), key=lambda x: -x[1]["total"])
    ]


def resumo_por_categoria_sync(transacoes: list[dict], inicio: date, fim: date, filtros: dict) -> dict:
    """Totais por categoria e por natureza (Fixa, Recorrente, Variável, Esporádica), com média mensal."""
    encontradas = filtrar_sync(transacoes, inicio, fim, {**filtros, "transferencias": False})
    meses = _meses_no_periodo(inicio, fim)
    resultado: dict = {"periodo": _periodo_dict(inicio, fim), "meses_no_periodo": meses, **_totais(encontradas)}
    for tipo, sinal in (("despesas", -1), ("receitas", 1)):
        do_tipo = [t for t in encontradas if t["valor"] * sinal > 0]
        total = sum(abs(t["valor"]) for t in do_tipo)
        resultado[f"{tipo}_por_categoria"] = [
            {"categoria": g.pop("nome"), **g}
            for g in _agrupar(do_tipo, lambda t: t["categoria"] or SEM_CATEGORIA, total, meses)
        ]
        resultado[f"{tipo}_por_natureza"] = [
            {"natureza": g["nome"], "total": g["total"], "media_mensal": g["media_mensal"],
             "percentual": g["percentual"], "quantidade": g["quantidade"]}
            for g in _agrupar(do_tipo, lambda t: t.get("natureza") or SEM_CATEGORIA, total, meses)
        ]
    return resultado


def resumo_mensal_sync(transacoes: list[dict], inicio: date, fim: date, filtros: dict) -> dict:
    encontradas = filtrar_sync(transacoes, inicio, fim, {**filtros, "transferencias": False})
    por_mes: dict[str, list[dict]] = defaultdict(list)
    for t in encontradas:
        por_mes[t["data"].strftime("%Y-%m")].append(t)
    meses = []
    mes = inicio.replace(day=1)
    while mes <= fim:
        chave = mes.strftime("%Y-%m")
        meses.append({"mes": chave, "quantidade": len(por_mes[chave]), **_totais(por_mes[chave])})
        mes += relativedelta(months=1)
    return {"periodo": _periodo_dict(inicio, fim), "total": _totais(encontradas), "meses": meses}


def listar_contas_sync(correntes: list[dict], cartoes: list[dict]) -> dict:
    """
    correntes: [{nome, saldo_inicial, executado}] (executado = soma das transações executadas)
    cartoes: [{nome, fatura, vencimento, limite, limite_disponivel}]
    """
    saldos = [
        {"conta": c["nome"], "saldo": round(float(c["saldo_inicial"] or 0) + float(c["executado"] or 0), 2)}
        for c in correntes
    ]
    return {
        "contas_correntes": saldos,
        "saldo_total": round(sum(s["saldo"] for s in saldos), 2),
        "cartoes_de_credito": [
            {
                "cartao": c["nome"],
                "fatura_em_aberto": round(float(c["fatura"] or 0), 2),
                "vencimento": c["vencimento"].isoformat() if c.get("vencimento") else None,
                "limite": float(c["limite"]) if c.get("limite") is not None else None,
                "limite_disponivel": float(c["limite_disponivel"]) if c.get("limite_disponivel") is not None else None,
            }
            for c in cartoes
        ],
        "observacao": "A fatura do cartão sai do saldo da conta corrente no vencimento.",
    }


def descrever_sync(nome: str, args: dict) -> str:
    """Texto de status exibido ao usuário enquanto a tool roda."""
    periodo = ""
    if isinstance(args, dict) and args.get("data_inicio") and args.get("data_fim"):
        periodo = f" ({args['data_inicio']} a {args['data_fim']})"
    textos = {
        "consultar_transacoes": "Consultando transações",
        "resumo_por_categoria": "Somando gastos por categoria",
        "resumo_mensal": "Calculando resumo mensal",
        "listar_contas": "Consultando saldos",
        "listar_categorias": "Consultando categorias",
        "sugerir_projecoes": "Procurando o que falta na projeção",
        "consultar_decisoes_projecao": "Consultando decisões sobre sugestões",
    }
    return f"{textos.get(nome, 'Consultando dados')}{periodo}…"


# ── Acesso ao banco ──


async def _nomes(db: AsyncSession) -> tuple[list[str], list[str]]:
    contas = [c.nome_completo for c in await listar_contas(db)]
    categorias = list((await db.execute(select(Categoria.nome).order_by(Categoria.nome))).scalars().all())
    return contas, categorias


async def _transacoes(db: AsyncSession, inicio: date, fim: date) -> list[dict]:
    competencia = func.coalesce(Transacao.data_pagamento, Transacao.data_vencimento)
    resultado = await db.execute(
        select(Transacao)
        .options(selectinload(Transacao.categoria), selectinload(Transacao.conta).selectinload(Conta.grupo))
        .where(competencia >= inicio, competencia <= fim)
    )
    return [
        {
            "data": t.data_pagamento or t.data_vencimento,
            "descricao": t.descricao,
            "descricao_banco": t.descricao_banco,
            "conta": t.conta.nome_completo,
            "categoria": t.categoria.nome if t.categoria else None,
            "natureza": t.categoria.natureza.value if t.categoria else None,
            "valor": t.valor_efetivo,
            "status": t.status.value,
            "transferencia": t.transferencia,
        }
        for t in resultado.scalars().all()
    ]


async def _consulta_periodo(db: AsyncSession, args: dict, consulta) -> dict:
    inicio, fim = periodo_sync(args)
    filtros = filtros_sync(args, *await _nomes(db))
    return consulta(await _transacoes(db, inicio, fim), inicio, fim, filtros)


async def _consultar_transacoes(db: AsyncSession, args: dict, hoje: date) -> dict:
    ordem = "valor" if _texto(args, "ordem") == "valor" else "data"
    return await _consulta_periodo(
        db, args, lambda t, i, f, filtros: consultar_transacoes_sync(t, i, f, filtros, ordem)
    )


async def _resumo_por_categoria(db: AsyncSession, args: dict, hoje: date) -> dict:
    return await _consulta_periodo(db, args, resumo_por_categoria_sync)


async def _resumo_mensal(db: AsyncSession, args: dict, hoje: date) -> dict:
    return await _consulta_periodo(db, args, resumo_mensal_sync)


async def _listar_contas(db: AsyncSession, args: dict, hoje: date) -> dict:
    contas = await listar_contas(db)
    executado = dict((await db.execute(
        select(Transacao.conta_id, func.sum(Transacao.valor_realizado))
        .where(Transacao.status == StatusTransacao.EXECUTADA)
        .group_by(Transacao.conta_id)
    )).all())
    cartoes = await resumos_cartoes(db, contas, hoje)
    return listar_contas_sync(
        [
            {"nome": c.nome_completo, "saldo_inicial": c.saldo_inicial, "executado": executado.get(c.id)}
            for c in contas if not c.is_cartao
        ],
        [
            {"nome": r["conta"].nome_completo, "fatura": r["restante"], "vencimento": r["vencimento"],
             "limite": r["limite"], "limite_disponivel": r["limite_disponivel"]}
            for r in cartoes
        ],
    )


async def _listar_categorias(db: AsyncSession, args: dict, hoje: date) -> dict:
    categorias = (await db.execute(select(Categoria).order_by(Categoria.tipo, Categoria.nome))).scalars().all()
    return {"categorias": [{"nome": c.nome, "tipo": c.tipo.value, "natureza": c.natureza.value} for c in categorias]}


def _sugestao_para_dict(s: SugestaoProjecao) -> dict:
    return {
        "titulo": s.titulo,
        "valor": float(s.valor),
        "frequencia": s.frequencia.value,
        "repeticoes": s.repeticoes,
        "a_partir_de": s.data_inicio.isoformat(),
        "justificativa": s.justificativa,
    }


async def _sugerir_projecoes(db: AsyncSession, args: dict, hoje: date) -> dict:
    contas = await listar_contas(db)
    conta_ids = None
    if conta := _texto(args, "conta"):
        nomes = _resolver_nome(conta, [c.nome_completo for c in contas], "Conta")
        conta_ids = [c.id for c in contas if c.nome_completo in nomes]
    resultado = await sugestoes_projecao.gerar_sugestoes(db, conta_ids, hoje, usar_llm=False)
    await db.commit()
    filtro = [SugestaoProjecao.status == StatusSugestao.PENDENTE]
    if conta_ids:
        filtro.append(SugestaoProjecao.conta_id.in_(conta_ids))
    pendentes = (await db.execute(select(func.count(SugestaoProjecao.id)).where(*filtro))).scalar() or 0
    return {
        "novas_sugestoes": [_sugestao_para_dict(s) for s in resultado["novas"]],
        "pendentes_total": pendentes,
        "nao_sugeridas_por_decisoes_anteriores": resultado["bloqueadas"],
        "observacao": (
            "As sugestões não entram no saldo até o usuário aprovar. Termine a resposta com o link em Markdown "
            f"[Revisar sugestões]({LINK_REVISAR_SUGESTOES})."
        ),
    }


async def _consultar_decisoes_projecao(db: AsyncSession, args: dict, hoje: date) -> dict:
    memoria = await sugestoes_projecao.listar_memoria(db, limite=MAX_LINHAS)
    return {
        "decisoes": [
            {
                **_sugestao_para_dict(s), "decisao": s.status.value,
                "motivo": s.motivo_rotulo or None, "comentario": s.motivo_texto,
            }
            for s in memoria if s.status != StatusSugestao.PENDENTE
        ],
    }


_EXECUTORES = {
    "consultar_transacoes": _consultar_transacoes,
    "resumo_por_categoria": _resumo_por_categoria,
    "resumo_mensal": _resumo_mensal,
    "listar_contas": _listar_contas,
    "listar_categorias": _listar_categorias,
    "sugerir_projecoes": _sugerir_projecoes,
    "consultar_decisoes_projecao": _consultar_decisoes_projecao,
}
_CHAMADA_XML = re.compile(rf"<({'|'.join(_EXECUTORES)})\b([^<>]*?)/?>(?:(.*?)</\1>)?", re.S)


def chamadas_no_texto_sync(texto: str) -> list[dict]:
    """
    Chamadas de tool escritas como texto (XML ou JSON) por modelos pequenos que não usam o formato
    nativo do Ollama. Devolve no mesmo formato de `message.tool_calls`; nomes desconhecidos são ignorados.
    """
    chamadas = []
    for m in _CHAMADA_XML.finditer(texto):
        args = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', m.group(2)))
        args.update(re.findall(r"<(\w+)>([^<]*)</\1>", m.group(3) or ""))
        chamadas.append({"function": {"name": m.group(1), "arguments": args}})
    if chamadas:
        return chamadas
    decoder = json.JSONDecoder()
    i = texto.find("{")
    while i != -1:
        try:
            obj, fim = decoder.raw_decode(texto, i)
        except ValueError:
            i = texto.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            nome = obj.get("name") or obj.get("function")
            args = obj.get("arguments", obj.get("parameters", {}))
            if isinstance(nome, str) and nome in _EXECUTORES and isinstance(args, (dict, str)):
                chamadas.append({"function": {"name": nome, "arguments": args}})
        i = texto.find("{", fim)
    return chamadas


async def executar(db: AsyncSession, nome: str, args, hoje: date) -> str:
    """Executa a tool e devolve JSON; erros de argumento voltam ao modelo como {"erro": ...}."""
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            args = None
    try:
        if not isinstance(args, dict):
            raise ValueError("Argumentos devem ser um objeto JSON")
        executor = _EXECUTORES.get(nome)
        if executor is None:
            raise ValueError(f"Ferramenta desconhecida: {nome}. Disponíveis: {', '.join(_EXECUTORES)}")
        resultado = await executor(db, args, hoje)
    except ValueError as exc:
        resultado = {"erro": str(exc)}
    return json.dumps(resultado, ensure_ascii=False)
