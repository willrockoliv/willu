"""
Serviço de projeção de saldo dia-a-dia.
Calcula saldo passado (real) e futuro (projetado) para o gráfico principal.
Considera:
- Fixas: repetição mensal indefinida no mesmo dia. Séries da mesma categoria que se alternam (descrição
  mudou) são mescladas; Fixas sem lançamento real nos últimos meses ficam pausadas.
- Recorrentes: parcelas com data de início e total.
- Variáveis: projeção baseada na média mensal histórica da categoria.
- Esporádicas: não entram na projeção.
- Transferências entre contas próprias: não geram projeção.
- Ajustes do usuário: séries ocultas, projeções manuais e sugestões da IA pendentes (só como prévia).
- Cartões de crédito: as compras não mexem no caixa; as faturas saem no vencimento.
"""

import re
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.conta import Conta
from app.models.projecao import FrequenciaProjecao, ProjecaoManual, ProjecaoOculta, StatusSugestao, SugestaoProjecao
from app.models.transacao import Transacao, StatusTransacao
from app.services.fatura import CartaoInfo, ItemCartao, ciclo_da_fatura, dias_do_cartao, projetar_faturas_sync

# Fixa sem lançamento real no mês atual nem nos N meses anteriores deixa de ser projetada
MESES_PARA_PAUSAR_FIXA = 2
# Fixa antiga que parou antes de uma nova da mesma categoria começar (descrição mudou), a até N dias, é mesclada
DIAS_PARA_MESCLAR_FIXA = 5
_PARCELA = re.compile(r"\s*[\(\[]?\b\d{1,3}\s*/\s*\d{1,3}\b[\)\]]?")
MAX_MESES_PROJECAO = 120


def _add_months(data_base: date, n: int) -> date:
    """Adiciona n meses a uma data, ajustando o dia para meses mais curtos."""
    month = data_base.month - 1 + n
    year = data_base.year + month // 12
    month = month % 12 + 1
    day = min(data_base.day, monthrange(year, month)[1])
    return date(year, month, day)


def normalizar(texto) -> str:
    return " ".join(str(texto or "").split()).casefold()


def descricao_base(descricao: str) -> str:
    """Descrição sem o número da parcela ("Notebook 3/10" → "Notebook")."""
    return " ".join(_PARCELA.sub(" ", descricao or "").split()) or (descricao or "").strip()


def chave_serie(tipo: str, categoria_id, descricao: str | None = None) -> str:
    """Identificador estável de uma série automática dentro de uma conta (usado para ocultá-la)."""
    if tipo == "media":
        return f"media:{categoria_id}"
    return f"{tipo}:{categoria_id}:{normalizar(descricao)}"


def _natureza(t: dict) -> str | None:
    natureza = t.get("natureza")
    return natureza.value if hasattr(natureza, "value") else natureza


def series_sync(transacoes: list[dict], hoje: date) -> list[dict]:
    """
    Séries automáticas de uma conta, na ordem em que aparecem no histórico (fixas/recorrentes, depois médias).

    Cada série: {chave, chaves (todas as chaves mescladas), tipo ("fixa"/"recorrente"/"media"), rotulo, valor,
    data_base, categoria_id, conta, conta_id, meses (meses com lançamento real), pausada, mescladas (descrições),
    parcela_atual, total_parcelas}.
    """
    validas = [t for t in transacoes if t.get("categoria_id") and not t.get("transferencia") and not t.get("virtual")]

    meses: dict[tuple, set[tuple[int, int]]] = defaultdict(set)
    templates: dict[tuple, dict] = {}
    for t in validas:
        key = (t["categoria_id"], t["descricao"])
        meses[key].add((t["data"].year, t["data"].month))
        if key not in templates or t["data"] > templates[key]["data"]:
            templates[key] = t

    # Mescla só quando a antiga parou antes da nova começar, a nova já se repetiu e a antiga não lançou este mês:
    # assim uma Fixa nova (1 mês) nunca engole outra ainda ativa que só não lançou neste mês.
    mes_atual = (hoje.year, hoje.month)
    clusters: dict[tuple, dict] = {}
    fixas = [k for k, t in templates.items() if _natureza(t) == "Fixa"]
    for key in sorted(fixas, key=lambda k: templates[k]["data"], reverse=True):
        dia = templates[key]["data"].day
        for cluster in clusters.values():
            if (
                cluster["categoria_id"] == key[0]
                and len(cluster["meses"]) >= 2
                and max(meses[key]) < min(cluster["meses"])
                and mes_atual not in meses[key]
                and abs(cluster["dia"] - dia) <= DIAS_PARA_MESCLAR_FIXA
            ):
                cluster["membros"].append(key)
                cluster["meses"] |= meses[key]
                break
        else:
            clusters[key] = {"categoria_id": key[0], "membros": [key], "meses": set(meses[key]), "dia": dia}

    inicio_recente = _add_months(date(hoje.year, hoje.month, 1), -MESES_PARA_PAUSAR_FIXA)

    def _base(t: dict, tipo: str, chaves: list[str]) -> dict:
        return {
            "chave": chaves[0], "chaves": chaves, "tipo": tipo, "rotulo": t["descricao"],
            "valor": t["valor"], "data_base": t["data"], "categoria_id": t["categoria_id"],
            "conta": t.get("conta"), "conta_id": t.get("conta_id"), "pausada": False, "mescladas": [],
            "parcela_atual": None, "total_parcelas": None,
        }

    series = []
    for key, template in templates.items():
        natureza = _natureza(template)
        if natureza == "Fixa" and key in clusters:
            cluster = clusters[key]
            serie = _base(template, "fixa", [chave_serie("fixa", *k) for k in cluster["membros"]])
            serie["meses"] = cluster["meses"]
            serie["mescladas"] = [k[1] for k in cluster["membros"][1:]]
            serie["pausada"] = template["data"] < inicio_recente
            series.append(serie)
        elif natureza == "Recorrente":
            atual, total = template.get("parcela_atual"), template.get("total_parcelas")
            if atual is None or total is None or atual >= total:
                continue
            serie = _base(template, "recorrente", [chave_serie("recorrente", *key)])
            serie.update(meses=meses[key], parcela_atual=atual, total_parcelas=total)
            series.append(serie)

    historico_variavel: dict[int, list[dict]] = defaultdict(list)
    for t in validas:
        if _natureza(t) == "Variável":
            historico_variavel[t["categoria_id"]].append(t)
    for categoria_id, historico in historico_variavel.items():
        media = _calcular_media_mensal(historico, hoje)
        if media == 0:
            continue
        mais_recente = max(historico, key=lambda t: t["data"])
        serie = _base(mais_recente, "media", [chave_serie("media", categoria_id)])
        serie.update(
            rotulo=historico[0].get("categoria_nome") or historico[0]["descricao"],
            valor=round(media, 2),
            meses={(t["data"].year, t["data"].month) for t in historico},
        )
        series.append(serie)
    return series


def datas_serie_sync(serie: dict, data_fim: date, hoje: date) -> list[tuple[date, str]]:
    """Datas futuras (após hoje) em que a série é projetada, com a descrição de cada ocorrência."""
    datas = []
    if serie["tipo"] == "recorrente":
        restantes = serie["total_parcelas"] - serie["parcela_atual"]
        candidatas = [
            (_add_months(serie["data_base"], i), f"{serie['rotulo']} ({serie['parcela_atual'] + i}/{serie['total_parcelas']})")
            for i in range(1, restantes + 1)
        ]
    elif serie["tipo"] == "media":
        base = date(hoje.year, hoje.month, 15)
        candidatas = [(_add_months(base, i), f"{serie['rotulo']} (média)") for i in range(1, MAX_MESES_PROJECAO + 1)]
    else:
        candidatas = [
            (_add_months(serie["data_base"], i), f"{serie['rotulo']} (projeção)") for i in range(1, MAX_MESES_PROJECAO + 1)
        ]
    for nova_data, descricao in candidatas:
        if nova_data > data_fim:
            break
        if nova_data <= hoje or (nova_data.year, nova_data.month) in serie["meses"]:
            continue
        datas.append((nova_data, descricao))
    return datas


def _gerar_virtuais(
    transacoes: list[dict],
    data_fim: date,
    hoje: date | None = None,
    ocultas: set[str] | frozenset = frozenset(),
) -> list[dict]:
    """
    Gera transações virtuais futuras com base na natureza da categoria (ver `series_sync`).

    Cada dict em transacoes deve ter: data, valor, descricao
    Campos opcionais: categoria_id, natureza ("Fixa"/"Recorrente"/"Variável"/"Esporádica"),
                      parcela_atual, total_parcelas, transferencia, categoria_nome, conta, conta_id
    Séries pausadas ou com a chave em `ocultas` não são projetadas (a chave é a da série exibida, a mais recente).

    Retorna lista de dicts: {data, valor, descricao, virtual: True, serie, conta, conta_id, categoria_id}
    """
    hoje = hoje or date.today()
    virtuais = []
    for serie in series_sync(transacoes, hoje):
        if serie["pausada"] or serie["chave"] in ocultas:
            continue
        info = {"chave": serie["chave"], "tipo": serie["tipo"], "rotulo": serie["rotulo"]}
        for nova_data, descricao in datas_serie_sync(serie, data_fim, hoje):
            virtuais.append({
                "data": nova_data,
                "valor": serie["valor"],
                "descricao": descricao,
                "virtual": True,
                "serie": info,
                "conta": serie["conta"],
                "conta_id": serie["conta_id"],
                "categoria_id": serie["categoria_id"],
            })
    return virtuais


def ocorrencias_sync(item: dict, ate: date) -> list[date]:
    """Datas de uma projeção manual/sugestão até `ate` (inclusive), respeitando repetições e data final."""
    frequencia = item["frequencia"]
    frequencia = frequencia.value if hasattr(frequencia, "value") else frequencia
    inicio = item["data_inicio"]
    if frequencia == FrequenciaProjecao.UNICA.value:
        return [inicio] if inicio <= ate else []
    passo = 12 if frequencia == FrequenciaProjecao.ANUAL.value else 1
    limite = min(ate, item["data_fim"]) if item.get("data_fim") else ate
    datas = []
    for i in range(MAX_MESES_PROJECAO * 2):
        if item.get("repeticoes") and i >= item["repeticoes"]:
            break
        nova = _add_months(inicio, i * passo)
        if nova > limite:
            break
        datas.append(nova)
    return datas


def _gerar_manuais_sync(
    itens: list[dict],
    transacoes: list[dict],
    data_fim: date,
    hoje: date,
    sugestao: bool = False,
) -> list[dict]:
    """
    Ocorrências futuras de projeções manuais (ou de sugestões pendentes, com `sugestao=True`).
    Um mês que já tem lançamento real com a mesma descrição (e categoria, se houver) é pulado para não
    contar em dobro; projeção que substitui uma média pula os meses com lançamento real da categoria.
    """
    reais = [t for t in transacoes if not t.get("virtual") and not t.get("transferencia")]
    por_descricao = {(normalizar(descricao_base(t["descricao"])), t["data"].year, t["data"].month) for t in reais}
    por_desc_categoria = {
        (normalizar(descricao_base(t["descricao"])), t.get("categoria_id"), t["data"].year, t["data"].month)
        for t in reais
    }
    por_categoria = {(t.get("categoria_id"), t["data"].year, t["data"].month) for t in reais if t.get("categoria_id")}

    resultado = []
    for item in itens:
        descricao = normalizar(descricao_base(item.get("descricao_base") or item["descricao"]))
        categoria_id = item.get("categoria_id")
        substitui_media = str(item.get("substitui_chave") or "").startswith("media:")
        for data in ocorrencias_sync(item, data_fim):
            if data <= hoje:
                continue
            if substitui_media and categoria_id:
                if (categoria_id, data.year, data.month) in por_categoria:
                    continue
            elif categoria_id:
                if (descricao, categoria_id, data.year, data.month) in por_desc_categoria:
                    continue
            elif (descricao, data.year, data.month) in por_descricao:
                continue
            resultado.append({
                "data": data,
                "valor": float(item["valor"]),
                "descricao": item["descricao"],
                "id": None,
                "status": "Projetada",
                "virtual": True,
                "sugestao": sugestao,
                "manual_id": None if sugestao else item.get("id"),
                "sugestao_id": item.get("id") if sugestao else item.get("sugestao_id"),
                "categoria_id": categoria_id,
                "conta": item.get("conta"),
                "conta_id": item.get("conta_id"),
            })
    return resultado


def _calcular_media_mensal(transacoes: list[dict], hoje: date) -> float:
    """
    Calcula a média mensal a partir das transações históricas.
    Agrupa os valores por mês e retorna a média dos totais mensais.
    Considera apenas meses completos (exclui o mês atual se incompleto).
    """
    totais_por_mes: dict[tuple[int, int], float] = defaultdict(float)
    for t in transacoes:
        d = t["data"]
        totais_por_mes[(d.year, d.month)] += t["valor"]

    # Remover o mês atual (pode estar incompleto)
    totais_por_mes.pop((hoje.year, hoje.month), None)

    if not totais_por_mes:
        # Se só tem dados do mês atual, usar esse
        totais_todos = defaultdict(float)
        for t in transacoes:
            d = t["data"]
            totais_todos[(d.year, d.month)] += t["valor"]
        if totais_todos:
            return sum(totais_todos.values()) / len(totais_todos)
        return 0.0

    valores = list(totais_por_mes.values())
    return sum(valores) / len(valores)


def _transacao_para_dict(t: Transacao) -> dict:
    d = (
        t.data_pagamento
        if t.data_pagamento and t.status == StatusTransacao.EXECUTADA
        else t.data_vencimento
    )
    return {
        "data": d,
        "valor": float(t.valor_efetivo),
        "descricao": t.descricao,
        "id": t.id,
        "status": t.status.value,
        "conta_id": t.conta_id,
        "categoria_id": t.categoria_id,
        "categoria_nome": t.categoria.nome if t.categoria else None,
        "natureza": t.categoria.natureza.value if t.categoria else None,
        "parcela_atual": t.parcela_atual,
        "total_parcelas": t.total_parcelas,
        "transferencia": bool(t.transferencia),
        "virtual": False,
    }


def _serie_diaria(saldo_inicial: float, todas: list[dict], data_inicio: date, data_fim: date, hoje: date) -> list[dict]:
    """
    Série {data, saldo, tipo, movimentacao, detalhes, saldo_com_sugestoes, mov_sugestoes} acumulando o saldo
    dia a dia. Itens com `sugestao=True` (sugestões da IA pendentes) só entram em `saldo_com_sugestoes`.
    """
    transacoes_por_dia: dict[date, list[dict]] = {}
    for t in todas:
        transacoes_por_dia.setdefault(t["data"], []).append(t)

    saldo = saldo_inicial + sum(t["valor"] for t in todas if t["data"] < data_inicio and not t.get("sugestao"))
    saldo_sug = saldo + sum(t["valor"] for t in todas if t["data"] < data_inicio and t.get("sugestao"))

    projecao = []
    dia_atual = data_inicio
    while dia_atual <= data_fim:
        movimentacao = mov_sugestoes = 0.0
        detalhes = []
        for t in sorted(transacoes_por_dia.get(dia_atual, []), key=lambda t: bool(t.get("sugestao"))):
            if t.get("sugestao"):
                mov_sugestoes += t["valor"]
            else:
                movimentacao += t["valor"]
            detalhes.append({
                "id": t.get("id"),
                "descricao": t["descricao"],
                "valor": t["valor"],
                "status": t.get("status", "Projetada"),
                "virtual": t.get("virtual", False),
                "conta": t.get("conta"),
                "conta_id": t.get("conta_id"),
                "fatura": t.get("fatura", False),
                "serie": t.get("serie"),
                "manual_id": t.get("manual_id"),
                "sugestao": bool(t.get("sugestao")),
                "sugestao_id": t.get("sugestao_id"),
                "aprovada_ia": bool(t.get("manual_id") and t.get("sugestao_id")),
            })
        saldo += movimentacao
        saldo_sug += movimentacao + mov_sugestoes
        projecao.append({
            "data": dia_atual.isoformat(),
            "saldo": round(saldo, 2),
            "saldo_com_sugestoes": round(saldo_sug, 2),
            "tipo": "real" if dia_atual <= hoje else "projetado",
            "movimentacao": round(movimentacao, 2),
            "mov_sugestoes": round(mov_sugestoes, 2),
            "detalhes": detalhes,
        })
        dia_atual += timedelta(days=1)
    return projecao


def _saidas_fatura(info: CartaoInfo, itens: list[dict], data_fim: date, hoje: date) -> dict[date, float]:
    cartao_itens = [
        ItemCartao(t["data"], t["valor"], bool(t.get("transferencia")), bool(t.get("virtual")))
        for t in itens
        if t["data"] <= data_fim
    ]
    return {
        saida["data"]: saida["valor"]
        for saida in projetar_faturas_sync(info, cartao_itens, hoje)
        if saida["data"] <= data_fim
    }


def movimentos_conta_sync(
    transacoes: list[dict],
    data_fim: date,
    hoje: date,
    cartao: tuple[CartaoInfo, str] | None = None,
    ocultas: set[str] | frozenset = frozenset(),
    manuais: list[dict] = (),
    sugestoes: list[dict] = (),
    conta_id: int | None = None,
) -> list[dict]:
    """
    Movimentos de caixa de uma conta:
    - Conta corrente: transações reais + virtuais (fixas, recorrentes, variáveis) + projeções manuais.
    - Cartão: compras não mexem no caixa; o que sai é a fatura no vencimento. A fatura aberta (ou a soma do
      ciclo, em cartões manuais) e os itens futuros (parcelas, virtuais e manuais) viram saídas projetadas.
    Sugestões pendentes entram com `sugestao=True` (no cartão, como a diferença que causariam em cada fatura).
    """
    virtuais = _gerar_virtuais(transacoes, data_fim, hoje=hoje, ocultas=ocultas)
    extras = _gerar_manuais_sync(list(manuais), transacoes, data_fim, hoje)
    previas = _gerar_manuais_sync(list(sugestoes), transacoes, data_fim, hoje, sugestao=True)
    if cartao is None:
        movimentos = list(transacoes)
        for virtual in virtuais:
            virtual.setdefault("id", None)
            virtual.setdefault("status", "Projetada")
            movimentos.append(virtual)
        return movimentos + extras + previas

    info, nome = cartao
    base = list(transacoes) + virtuais + extras
    sem = _saidas_fatura(info, base, data_fim, hoje)
    movimentos = [
        {
            "data": data, "valor": valor, "descricao": f"Fatura {nome}", "id": None, "status": "Projetada",
            "virtual": True, "fatura": True, "conta": nome, "conta_id": conta_id,
        }
        for data, valor in sorted(sem.items())
    ]
    if previas:
        com = _saidas_fatura(info, base + previas, data_fim, hoje)
        dia_fech, dia_venc = dias_do_cartao(info)
        por_vencimento: dict[date, list[dict]] = defaultdict(list)
        for previa in previas:
            por_vencimento[ciclo_da_fatura(previa["data"], dia_fech, dia_venc)[1]].append(previa)
        for data in sorted(set(com) | set(sem)):
            delta = round(com.get(data, 0.0) - sem.get(data, 0.0), 2)
            if delta == 0:
                continue
            itens = por_vencimento.get(data, [])
            unica = itens[0] if len(itens) == 1 else None
            movimentos.append({
                "data": data, "valor": delta, "id": None, "status": "Projetada", "virtual": True,
                "descricao": f"{unica['descricao']} (na fatura {nome})" if unica else f"Sugestões da IA na fatura {nome}",
                "sugestao": True, "sugestao_id": unica["sugestao_id"] if unica else None,
                "conta": nome, "conta_id": conta_id,
            })
    return movimentos


def movimentos_de_caixa_sync(
    correntes: list[dict],
    cartoes: list[tuple[CartaoInfo, list[dict], str]],
    data_fim: date,
    hoje: date,
) -> list[dict]:
    """
    Movimentos que afetam o caixa no modelo consolidado (ver `movimentos_conta_sync`).
    correntes: dicts de transação (com `conta` opcional para exibição).
    cartoes: [(info do cartão, dicts de transação do cartão, nome para exibição)].
    """
    movimentos = movimentos_conta_sync(correntes, data_fim, hoje) if correntes else []
    for info, transacoes, nome in cartoes:
        movimentos += movimentos_conta_sync(transacoes, data_fim, hoje, cartao=(info, nome))
    return movimentos


def _normalizar_ids(conta_ids) -> list[int] | None:
    if conta_ids is None:
        return None
    if isinstance(conta_ids, int):
        return [conta_ids]
    return [int(c) for c in conta_ids]


async def carregar_contas(db: AsyncSession, conta_ids=None) -> list[Conta]:
    """Subcontas selecionadas (todas quando conta_ids é None/vazio), com o grupo carregado."""
    ids = _normalizar_ids(conta_ids)
    stmt = select(Conta).options(selectinload(Conta.grupo)).order_by(Conta.grupo_id, Conta.id)
    if ids:
        stmt = stmt.where(Conta.id.in_(ids))
    return list((await db.execute(stmt)).scalars().all())


def manual_para_dict(m: ProjecaoManual | SugestaoProjecao, conta: str | None = None) -> dict:
    sugestao = isinstance(m, SugestaoProjecao)
    return {
        "id": m.id,
        "descricao": m.titulo if sugestao else m.descricao,
        "descricao_base": m.descricao,
        "valor": float(m.valor),
        "data_inicio": m.data_inicio,
        "frequencia": m.frequencia.value,
        "repeticoes": m.repeticoes,
        "data_fim": None if sugestao else m.data_fim,
        "categoria_id": m.categoria_id,
        "substitui_chave": None if sugestao else m.substitui_chave,
        "sugestao_id": None if sugestao else m.sugestao_id,
        "conta_id": m.conta_id,
        "conta": conta,
    }


async def carregar_dados_contas(db: AsyncSession, contas: list[Conta], data_fim: date | None = None) -> dict[int, list[dict]]:
    """Transações (dicts) de cada conta até `data_fim` (todas quando None), com o nome da conta."""
    if not contas:
        return {}
    stmt = (
        select(Transacao)
        .options(selectinload(Transacao.categoria))
        .where(Transacao.conta_id.in_([c.id for c in contas]))
        .order_by(Transacao.data_vencimento)
    )
    if data_fim is not None:
        stmt = stmt.where(Transacao.data_vencimento <= data_fim)
    nomes = {c.id: c.nome_completo for c in contas}
    por_conta: dict[int, list[dict]] = defaultdict(list)
    for t in (await db.execute(stmt)).scalars().all():
        dado = _transacao_para_dict(t)
        dado["conta"] = nomes[t.conta_id]
        por_conta[t.conta_id].append(dado)
    return por_conta


async def carregar_ajustes(db: AsyncSession, conta_ids: list[int], incluir_sugestoes: bool = False) -> dict:
    """{"ocultas": {conta_id: {chave: ProjecaoOculta}}, "manuais": {conta_id: [...]}, "sugestoes": {conta_id: [...]}}."""
    ocultas: dict[int, dict[str, ProjecaoOculta]] = defaultdict(dict)
    manuais: dict[int, list[ProjecaoManual]] = defaultdict(list)
    sugestoes: dict[int, list[SugestaoProjecao]] = defaultdict(list)
    if conta_ids:
        for o in (await db.execute(select(ProjecaoOculta).where(ProjecaoOculta.conta_id.in_(conta_ids)))).scalars():
            ocultas[o.conta_id][o.chave] = o
        for m in (await db.execute(
            select(ProjecaoManual).where(ProjecaoManual.conta_id.in_(conta_ids)).order_by(ProjecaoManual.data_inicio, ProjecaoManual.id)
        )).scalars():
            manuais[m.conta_id].append(m)
        if incluir_sugestoes:
            for s in (await db.execute(
                select(SugestaoProjecao)
                .where(SugestaoProjecao.conta_id.in_(conta_ids), SugestaoProjecao.status == StatusSugestao.PENDENTE)
                .order_by(SugestaoProjecao.id)
            )).scalars():
                sugestoes[s.conta_id].append(s)
    return {"ocultas": ocultas, "manuais": manuais, "sugestoes": sugestoes}


async def calcular_projecao(
    db: AsyncSession,
    conta_ids,
    data_inicio: date,
    data_fim: date,
    hoje: date | None = None,
    incluir_sugestoes: bool = False,
) -> list[dict]:
    """
    Retorna lista de dicts {data, saldo, tipo, movimentacao, detalhes, saldo_com_sugestoes, mov_sugestoes}
    para cada dia no intervalo [data_inicio, data_fim], consolidando as contas selecionadas.
    `conta_ids` aceita um id, uma lista de ids ou None (todas as contas).
    Saldo = caixa das contas correntes; cartões entram pelas faturas (ver movimentos_conta_sync).
    Com `incluir_sugestoes`, as sugestões pendentes da IA aparecem como prévia (fora do saldo oficial).
    """
    hoje = hoje or date.today()
    if conta_ids is not None and not _normalizar_ids(conta_ids):
        return []
    contas = await carregar_contas(db, conta_ids)
    if not contas:
        return []

    por_conta = await carregar_dados_contas(db, contas, data_fim)
    ajustes = await carregar_ajustes(db, [c.id for c in contas], incluir_sugestoes)

    saldo_inicial = 0.0
    movimentos: list[dict] = []
    for conta in contas:
        nome = conta.nome_completo
        if not conta.is_cartao:
            saldo_inicial += float(conta.saldo_inicial or 0)
        movimentos += movimentos_conta_sync(
            por_conta[conta.id], data_fim, hoje,
            cartao=(CartaoInfo.from_conta(conta), nome) if conta.is_cartao else None,
            ocultas=set(ajustes["ocultas"][conta.id]),
            manuais=[manual_para_dict(m, nome) for m in ajustes["manuais"][conta.id]],
            sugestoes=[manual_para_dict(s, nome) for s in ajustes["sugestoes"][conta.id]],
            conta_id=conta.id,
        )

    return _serie_diaria(saldo_inicial, movimentos, data_inicio, data_fim, hoje)


async def listar_series(db: AsyncSession, contas: list[Conta], hoje: date) -> dict:
    """
    Séries automáticas das contas (ativas, ocultas e pausadas) para o painel de projeções, e o resumo dos
    ajustes automáticos (séries mescladas, pausadas e transferências ignoradas).
    """
    por_conta = await carregar_dados_contas(db, contas)
    ajustes = await carregar_ajustes(db, [c.id for c in contas])
    horizonte = hoje + timedelta(days=400)
    series, transferencias = [], set()
    for conta in contas:
        ocultas = ajustes["ocultas"][conta.id]
        for t in por_conta[conta.id]:
            if t.get("transferencia") and t.get("categoria_id") and _natureza(t) in ("Fixa", "Recorrente", "Variável"):
                transferencias.add((conta.id, t["categoria_id"], normalizar(t["descricao"])))
        for serie in series_sync(por_conta[conta.id], hoje):
            oculta = ocultas.get(serie["chave"])
            datas = datas_serie_sync(serie, horizonte, hoje)
            serie.update(
                conta=conta.nome_completo,
                conta_id=conta.id,
                is_cartao=conta.is_cartao,
                oculta_id=oculta.id if oculta else None,
                proxima=datas[0][0] if datas else None,
                restantes=(serie["total_parcelas"] - serie["parcela_atual"]) if serie["tipo"] == "recorrente" else None,
            )
            series.append(serie)
    return {
        "series": series,
        "manuais": [m for conta in contas for m in ajustes["manuais"][conta.id]],
        "mescladas": [s for s in series if s["mescladas"]],
        "pausadas": [s for s in series if s["pausada"]],
        "transferencias_ignoradas": len(transferencias),
    }


def calcular_projecao_sync(
    saldo_inicial: float,
    transacoes: list[dict],
    data_inicio: date,
    data_fim: date,
    hoje: date | None = None,
) -> list[dict]:
    """
    Versão síncrona para uso em testes.
    transacoes: lista de dicts com {data, valor, status, descricao}
                campos opcionais: categoria_id, natureza, parcela_atual, total_parcelas
    """
    if hoje is None:
        hoje = date.today()

    # Gerar transações virtuais (fixas + recorrentes)
    virtuais = _gerar_virtuais(transacoes, data_fim, hoje=hoje)

    # Combinar reais + virtuais
    todas = list(transacoes) + virtuais

    transacoes_por_dia: dict[date, list[dict]] = {}
    for t in todas:
        transacoes_por_dia.setdefault(t["data"], []).append(t)

    saldo = saldo_inicial
    # Acumular antes do período
    for t in todas:
        if t["data"] < data_inicio:
            saldo += t["valor"]

    projecao = []
    dia_atual = data_inicio
    while dia_atual <= data_fim:
        movimentacao = 0.0
        for t in transacoes_por_dia.get(dia_atual, []):
            movimentacao += t["valor"]

        saldo += movimentacao
        tipo = "real" if dia_atual <= hoje else "projetado"

        projecao.append({
            "data": dia_atual.isoformat(),
            "saldo": round(saldo, 2),
            "tipo": tipo,
            "movimentacao": round(movimentacao, 2),
        })
        dia_atual += timedelta(days=1)

    return projecao
