"""
Sugestões de projeção feitas pela IA, com memória das decisões do usuário.

Pipeline (o modelo local é pequeno: números e datas saem sempre do backend):
1. `candidatos_sync`: padrões do histórico que a projeção automática não cobre — gastos/receitas anuais,
   lançamentos mensais em categoria não projetada (ou sem categoria) e parcelas sem série.
2. `filtrar_por_memoria_sync`: remove o que já está pendente, aprovado ou incluído manualmente e o que foi
   reprovado ("Não se repete" e "Cancelei" bloqueiam de vez; os demais motivos só voltam se o valor mudar
   mais de 20% ou depois de 6 meses).
3. `curar_com_llm`: o modelo escolhe até 5 candidatos, dá título e justificativa considerando as decisões
   anteriores. Sem Ollama (ou com resposta inválida) entram os candidatos com título e justificativa padrão.
"""

import asyncio
import json
import logging
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import database
from app.models.projecao import (
    FrequenciaProjecao, MotivoReprovacao, ProjecaoManual, StatusSugestao, SugestaoProjecao,
)
from app.services import ollama
from app.services.projecao import (
    _add_months, carregar_contas, carregar_dados_contas, descricao_base, normalizar, ocorrencias_sync,
)

logger = logging.getLogger(__name__)

MAX_SUGESTOES = 5
MAX_CANDIDATOS_LLM = 15
MAX_MEMORIA_LLM = 30
MESES_HISTORICO = 26
TOLERANCIA_VALOR = 0.2
DIAS_PARA_REVISITAR = 180
MOTIVOS_DEFINITIVOS = {MotivoReprovacao.NAO_REPETE.value, MotivoReprovacao.CANCELADO.value}
MESES_PT = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
NATUREZAS_PROJETADAS = {"Fixa", "Recorrente"}

SISTEMA_CURADORIA = (
    "Você revisa a projeção de saldo de um app de finanças pessoais. Recebe candidatos (padrões do histórico "
    "que ainda não estão na projeção) e as decisões do usuário sobre sugestões anteriores.\n"
    "Escolha no máximo {maximo} candidatos que façam sentido incluir na projeção. Evite candidatos parecidos "
    "com os que o usuário reprovou e prefira os parecidos com os que ele aprovou. Para cada escolhido, escreva "
    "um título curto (até 40 caracteres, sem valores) e uma justificativa de uma frase baseada nas evidências. "
    "Não altere valores nem datas.\n"
    'Responda somente com JSON: {{"sugestoes": [{{"id": <id do candidato>, "titulo": "...", "justificativa": "..."}}]}}'
)


def _ym(d: date) -> int:
    return d.year * 12 + d.month - 1


def _mes_ano(d: date) -> str:
    return f"{MESES_PT[d.month - 1]}/{d.year}"


def _evidencias(grupo: list[dict]) -> list[dict]:
    return [{"data": t["data"].isoformat(), "valor": round(t["valor"], 2)} for t in sorted(grupo, key=lambda t: t["data"])[-6:]]


def _proxima(data: date, meses: int, hoje: date) -> date:
    proxima = _add_months(data, meses)
    while proxima <= hoje:
        proxima = _add_months(proxima, meses)
    return proxima


def _candidato(tipo: str, grupo: list[dict], **campos) -> dict:
    ultima = max(grupo, key=lambda t: t["data"])
    descricao = descricao_base(ultima["descricao"])
    return {
        "chave": f"{tipo}:{ultima['conta_id']}:{normalizar(descricao)}",
        "tipo": tipo,
        "conta_id": ultima["conta_id"],
        "conta": ultima.get("conta"),
        "categoria_id": ultima.get("categoria_id"),
        "descricao": descricao[:255],
        "titulo": descricao[:80],
        "evidencias": _evidencias(grupo),
        "repeticoes": None,
        **campos,
    }


def candidatos_sync(transacoes: list[dict], hoje: date) -> list[dict]:
    """
    Candidatos a sugestão a partir do histórico (dicts de `carregar_dados_contas`), do maior impacto para o menor.
    Cada um: {chave, tipo ("anual"/"mensal"/"parcelas"), conta_id, conta, categoria_id, descricao, titulo,
    justificativa, valor, frequencia, data_inicio, repeticoes, evidencias}.
    """
    inicio = _add_months(hoje, -MESES_HISTORICO)
    grupos: dict[tuple, list[dict]] = defaultdict(list)
    futuros: set[tuple] = set()
    for t in transacoes:
        if t.get("transferencia") or t.get("virtual"):
            continue
        chave = (t["conta_id"], normalizar(descricao_base(t["descricao"])))
        if t["data"] > hoje:
            futuros.add(chave)
        elif t["data"] >= inicio:
            grupos[chave].append(t)

    candidatos = []
    for chave, grupo in grupos.items():
        if chave in futuros:
            continue
        ultima = max(grupo, key=lambda t: t["data"])
        natureza = ultima.get("natureza")
        por_mes: dict[int, float] = defaultdict(float)
        for t in grupo:
            por_mes[_ym(t["data"])] += t["valor"]
        meses = sorted(por_mes)

        if natureza != "Recorrente" and ultima.get("parcela_atual") and ultima.get("total_parcelas"):
            restantes = ultima["total_parcelas"] - ultima["parcela_atual"]
            proxima = _add_months(ultima["data"], 1)
            if restantes > 0 and proxima > hoje:
                candidatos.append(_candidato(
                    "parcelas", grupo, valor=round(ultima["valor"], 2), frequencia=FrequenciaProjecao.MENSAL.value,
                    data_inicio=proxima, repeticoes=restantes,
                    justificativa=(
                        f"Parcela {ultima['parcela_atual']}/{ultima['total_parcelas']}: faltam {restantes} "
                        "parcelas que ainda não estão na projeção."
                    ),
                ))
            continue
        if natureza in NATUREZAS_PROJETADAS or natureza == "Variável":
            continue  # já projetadas (Variável entra na média mensal da categoria)

        lacunas = [b - a for a, b in zip(meses, meses[1:])]
        totais = [abs(por_mes[m]) for m in meses]
        if len(meses) >= 2 and all(10 <= g <= 14 for g in lacunas) and max(totais) <= min(totais) * 1.5:
            proxima = _proxima(ultima["data"], 12, hoje)
            datas = sorted({date(m // 12, m % 12 + 1, 1) for m in meses})
            candidatos.append(_candidato(
                "anual", grupo, valor=round(por_mes[meses[-1]], 2), frequencia=FrequenciaProjecao.ANUAL.value,
                data_inicio=proxima,
                justificativa=(
                    f"Lançado em {', '.join(_mes_ano(d) for d in datas)}; deve se repetir em {_mes_ano(proxima)}."
                ),
            ))
            continue

        atual = _ym(hoje)
        if meses[-1] < atual - 1:
            continue
        sequencia = 1
        while meses[-1] - sequencia in por_mes:
            sequencia += 1
        valores = [abs(por_mes[m]) for m in meses[-sequencia:]]
        lancamentos = sum(1 for t in grupo if _ym(t["data"]) > meses[-1] - sequencia)
        if sequencia >= 3 and max(valores) <= min(valores) * 1.25 and lancamentos <= sequencia * 1.5:
            motivo = (
                f"a categoria {ultima['categoria_nome']} ({natureza}) não é projetada"
                if ultima.get("categoria_nome") else "está sem categoria"
            )
            candidatos.append(_candidato(
                "mensal", grupo, valor=round(ultima["valor"], 2), frequencia=FrequenciaProjecao.MENSAL.value,
                data_inicio=_proxima(ultima["data"], 1, hoje),
                justificativa=f"Apareceu nos últimos {sequencia} meses seguidos, mas {motivo}.",
            ))

    def impacto(c: dict) -> float:
        vezes = 1 if c["frequencia"] != FrequenciaProjecao.MENSAL.value else min(c["repeticoes"] or 12, 12)
        return abs(c["valor"]) * vezes

    return sorted(candidatos, key=impacto, reverse=True)


def filtrar_por_memoria_sync(
    candidatos: list[dict],
    memoria: list[dict],
    manuais: set[tuple[int, str]],
    hoje: date,
) -> tuple[list[dict], list[dict]]:
    """
    (aceitos, bloqueados). `memoria`: decisões não esquecidas {chave, status, motivo_codigo, motivo, valor,
    decidido_em, titulo}; `manuais`: {(conta_id, descrição normalizada)} de projeções manuais existentes.
    `bloqueados` lista as reprovações que impediram uma sugestão: {titulo, motivo}.
    """
    por_chave: dict[str, list[dict]] = defaultdict(list)
    for m in memoria:
        por_chave[m["chave"]].append(m)

    aceitos, bloqueados = [], []
    for candidato in candidatos:
        if (candidato["conta_id"], normalizar(candidato["descricao"])) in manuais:
            continue
        registros = por_chave.get(candidato["chave"], [])
        if any(r["status"] != StatusSugestao.REPROVADA.value for r in registros):
            continue
        if registros:
            ultima = max(registros, key=lambda r: r.get("decidido_em") or date.min)
            valor_antigo = abs(float(ultima["valor"])) or 1.0
            mudou = abs(abs(candidato["valor"]) - valor_antigo) / valor_antigo > TOLERANCIA_VALOR
            antiga = ultima.get("decidido_em") and (hoje - ultima["decidido_em"]).days > DIAS_PARA_REVISITAR
            if ultima.get("motivo_codigo") in MOTIVOS_DEFINITIVOS or not (mudou or antiga):
                bloqueados.append({"titulo": ultima["titulo"], "motivo": ultima.get("motivo") or "reprovada"})
                continue
        aceitos.append(candidato)
    return aceitos, bloqueados


def _limpar(texto, limite: int) -> str:
    return " ".join(str(texto or "").split())[:limite].strip()


def aplicar_curadoria_sync(candidatos: list[dict], resposta: str) -> list[dict] | None:
    """
    Aplica a resposta do modelo ({"sugestoes": [{id, titulo, justificativa}]}, ids 1-based) aos candidatos.
    Ignora ids inválidos e repetidos e limita a MAX_SUGESTOES. None quando a resposta não é JSON válido.
    """
    inicio = resposta.find("{")
    try:
        dados, _ = json.JSONDecoder().raw_decode(resposta, inicio) if inicio >= 0 else (None, 0)
    except ValueError:
        return None
    itens = dados.get("sugestoes") if isinstance(dados, dict) else None
    if not isinstance(itens, list):
        return None
    escolhidos, vistos = [], set()
    for item in itens:
        if not isinstance(item, dict):
            continue
        try:
            indice = int(item.get("id")) - 1
        except (TypeError, ValueError):
            continue
        if not 0 <= indice < len(candidatos) or indice in vistos:
            continue
        vistos.add(indice)
        candidato = dict(candidatos[indice])
        candidato["titulo"] = _limpar(item.get("titulo"), 80) or candidato["titulo"]
        candidato["justificativa"] = _limpar(item.get("justificativa"), 300) or candidato["justificativa"]
        escolhidos.append(candidato)
        if len(escolhidos) == MAX_SUGESTOES:
            break
    return escolhidos


def montar_mensagens_curadoria_sync(candidatos: list[dict], memoria: list[dict]) -> list[dict]:
    dados = {
        "candidatos": [
            {
                "id": i, "descricao": c["descricao"], "conta": c.get("conta"), "valor": c["valor"],
                "frequencia": c["frequencia"], "proxima_data": c["data_inicio"].isoformat(),
                "repeticoes": c["repeticoes"], "evidencias": c["evidencias"], "observacao": c["justificativa"],
            }
            for i, c in enumerate(candidatos, start=1)
        ],
        "decisoes_anteriores": [
            {
                "descricao": m["titulo"], "valor": float(m["valor"]), "frequencia": m.get("frequencia"),
                "decisao": m["status"], "motivo": m.get("motivo") or None, "comentario": m.get("motivo_texto") or None,
            }
            for m in memoria[:MAX_MEMORIA_LLM]
        ],
    }
    return [
        {"role": "system", "content": SISTEMA_CURADORIA.format(maximo=MAX_SUGESTOES)},
        {"role": "user", "content": json.dumps(dados, ensure_ascii=False)},
    ]


async def curar_com_llm(candidatos: list[dict], memoria: list[dict]) -> list[dict] | None:
    """Chama o modelo (o chamador reserva o semáforo). None quando a resposta é inválida."""
    texto = ""
    async for tipo, valor in ollama.chat_stream(montar_mensagens_curadoria_sync(candidatos, memoria), formato="json"):
        if tipo == "texto":
            texto += valor
    logger.debug("Curadoria de sugestões: %s", texto)
    return aplicar_curadoria_sync(candidatos, texto)


def memoria_para_dict(s: SugestaoProjecao) -> dict:
    return {
        "chave": s.chave,
        "status": s.status.value,
        "motivo_codigo": s.motivo_codigo,
        "motivo": s.motivo_rotulo,
        "motivo_texto": s.motivo_texto,
        "valor": float(s.valor),
        "frequencia": s.frequencia.value,
        "titulo": s.titulo,
        "decidido_em": (s.decidido_em or s.criado_em).date() if (s.decidido_em or s.criado_em) else None,
    }


async def listar_memoria(db: AsyncSession, limite: int | None = None) -> list[SugestaoProjecao]:
    """Decisões não esquecidas (inclui pendentes, que também bloqueiam repetição), mais recentes primeiro."""
    stmt = (
        select(SugestaoProjecao)
        .where(SugestaoProjecao.esquecida.is_(False))
        .order_by(SugestaoProjecao.decidido_em.desc().nullsfirst(), SugestaoProjecao.id.desc())
    )
    if limite:
        stmt = stmt.limit(limite)
    return list((await db.execute(stmt)).scalars().all())


async def gerar_sugestoes(db: AsyncSession, conta_ids, hoje: date | None = None, usar_llm: bool = True) -> dict:
    """
    Roda o pipeline e grava as novas sugestões como pendentes.
    Retorna {"novas": [SugestaoProjecao], "bloqueadas": [{titulo, motivo}], "analisou_ia": bool, "aviso": str|None}.
    """
    hoje = hoje or date.today()
    contas = await carregar_contas(db, conta_ids or None)
    por_conta = await carregar_dados_contas(db, contas)
    transacoes = [t for conta in contas for t in por_conta[conta.id]]
    candidatos = candidatos_sync(transacoes, hoje)

    memoria = [memoria_para_dict(s) for s in await listar_memoria(db)]
    manuais = {
        (m.conta_id, normalizar(m.descricao))
        for m in (await db.execute(select(ProjecaoManual))).scalars().all()
    }
    aceitos, bloqueados = filtrar_por_memoria_sync(candidatos, memoria, manuais, hoje)

    analisou, aviso = False, None
    escolhidos = aceitos[:MAX_SUGESTOES]
    if usar_llm and aceitos:
        decididas = [m for m in memoria if m["status"] != StatusSugestao.PENDENTE.value]
        try:
            async with ollama.reservar_chat():
                curados = await curar_com_llm(aceitos[:MAX_CANDIDATOS_LLM], decididas)
            if curados is None:
                aviso = "A IA respondeu num formato inválido; as sugestões vieram sem análise."
            else:
                escolhidos, analisou = curados, True
        except ollama.OllamaIndisponivel as exc:
            aviso = f"IA indisponível ({exc}); as sugestões vieram sem análise."

    novas = []
    for c in escolhidos:
        sugestao = SugestaoProjecao(
            chave=c["chave"], tipo=c["tipo"], conta_id=c["conta_id"], categoria_id=c["categoria_id"],
            descricao=c["descricao"], titulo=c["titulo"], justificativa=c["justificativa"], valor=c["valor"],
            frequencia=FrequenciaProjecao(c["frequencia"]), data_inicio=c["data_inicio"], repeticoes=c["repeticoes"],
            evidencias=c["evidencias"], status=StatusSugestao.PENDENTE,
        )
        db.add(sugestao)
        novas.append(sugestao)
    await db.flush()
    return {"novas": novas, "bloqueadas": bloqueados, "analisou_ia": analisou, "aviso": aviso}


# ── Decisões ──


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def inicio_restante_sync(data: date, frequencia: str, repeticoes: int | None, hoje: date) -> tuple[date | None, int | None]:
    """
    (primeira data futura, repetições restantes) de uma sugestão cuja data prevista pode já ter passado.
    Ocorrências passadas contam nas repetições (parcelas não "andam" para frente); (None, 0) se não sobrou nenhuma.
    """
    if frequencia == FrequenciaProjecao.UNICA.value:
        return (data, None) if data > hoje else (None, 0)
    passo = 12 if frequencia == FrequenciaProjecao.ANUAL.value else 1
    if not repeticoes:
        return (data if data > hoje else _proxima(data, passo, hoje)), None
    item = {"data_inicio": data, "frequencia": frequencia, "repeticoes": repeticoes}
    futuras = [d for d in ocorrencias_sync(item, _add_months(data, passo * repeticoes)) if d > hoje]
    return (futuras[0], len(futuras)) if futuras else (None, 0)


async def aprovar(db: AsyncSession, sugestao: SugestaoProjecao, hoje: date | None = None) -> ProjecaoManual | None:
    """
    Vira projeção manual (com selo "aprovada da IA") e fica registrada como aprovada. A descrição da manual é a do
    histórico (não o título da IA), para casar com os lançamentos reais e não contar em dobro. Sem ocorrência
    futura restante, só registra a decisão (retorna None).
    """
    hoje = hoje or date.today()
    inicio, repeticoes = inicio_restante_sync(sugestao.data_inicio, sugestao.frequencia.value, sugestao.repeticoes, hoje)
    manual = None
    if inicio is not None:
        manual = ProjecaoManual(
            conta_id=sugestao.conta_id, categoria_id=sugestao.categoria_id, descricao=sugestao.descricao,
            valor=sugestao.valor, frequencia=sugestao.frequencia, repeticoes=repeticoes, data_inicio=inicio,
            sugestao_id=sugestao.id,
        )
        db.add(manual)
    sugestao.status = StatusSugestao.APROVADA
    sugestao.motivo_codigo = sugestao.motivo_texto = None
    sugestao.decidido_em = _agora()
    await db.flush()
    return manual


async def reprovar(db: AsyncSession, sugestao: SugestaoProjecao, motivo_codigo: str | None, motivo_texto: str | None) -> None:
    codigos = {m.value for m in MotivoReprovacao}
    sugestao.status = StatusSugestao.REPROVADA
    sugestao.motivo_codigo = motivo_codigo if motivo_codigo in codigos else None
    sugestao.motivo_texto = _limpar(motivo_texto, 300) or None
    sugestao.decidido_em = _agora()
    await db.flush()


async def desfazer_decisao(db: AsyncSession, sugestao: SugestaoProjecao) -> None:
    """Volta a sugestão para pendente (remove a projeção manual criada na aprovação)."""
    await db.execute(delete(ProjecaoManual).where(ProjecaoManual.sugestao_id == sugestao.id))
    sugestao.status = StatusSugestao.PENDENTE
    sugestao.motivo_codigo = sugestao.motivo_texto = None
    sugestao.decidido_em = None
    await db.flush()


# ── Jobs em background (painel) ──

TTL_JOB_SEGUNDOS = 600
_jobs: dict[str, dict] = {}
_tarefas: set[asyncio.Task] = set()
SESSAO: async_sessionmaker | None = None


def _limpar_jobs() -> None:
    agora = time.monotonic()
    for jid in [j for j, job in _jobs.items() if job.get("concluido_em") and agora - job["concluido_em"] > TTL_JOB_SEGUNDOS]:
        del _jobs[jid]


def iniciar_job(conta_ids: list[int], hoje: date | None = None) -> str:
    _limpar_jobs()
    jid = uuid.uuid4().hex
    _jobs[jid] = {"concluido": False}
    tarefa = asyncio.create_task(_rodar_job(_jobs[jid], conta_ids, hoje))
    _tarefas.add(tarefa)
    tarefa.add_done_callback(_tarefas.discard)
    return jid


async def _rodar_job(job: dict, conta_ids: list[int], hoje: date | None) -> None:
    try:
        async with (SESSAO or database.async_session)() as db:
            resultado = await gerar_sugestoes(db, conta_ids, hoje)
            job.update(
                novas=[s.titulo for s in resultado["novas"]], bloqueadas=resultado["bloqueadas"],
                analisou_ia=resultado["analisou_ia"], aviso=resultado["aviso"],
            )
            await db.commit()
    except Exception:
        logger.exception("Erro ao gerar sugestões de projeção")
        job["erro"] = "Erro ao gerar sugestões (veja os logs do app)."
    finally:
        job["concluido"] = True
        job["concluido_em"] = time.monotonic()


def consultar_job(jid: str) -> dict | None:
    return _jobs.get(jid)


def resumo_resultado_sync(job: dict) -> str:
    """Mensagem curta do resultado para o aviso (toast) do painel."""
    if job.get("erro"):
        return f"⚠️ {job['erro']}"
    novas = job.get("novas") or []
    partes = [f"✨ {len(novas)} nova{'s' if len(novas) != 1 else ''} sugest{'ões' if len(novas) != 1 else 'ão'}."]
    if not novas:
        partes = ["Nenhuma sugestão nova: a IA já considerou o histórico e as suas decisões."]
    bloqueadas = job.get("bloqueadas") or []
    if bloqueadas:
        nomes = ", ".join(f"{b['titulo']} ({b['motivo'].lower()})" for b in bloqueadas[:3])
        partes.append(f"Não sugeridas por decisões anteriores: {nomes}.")
    if job.get("aviso"):
        partes.append(job["aviso"])
    return " ".join(partes)
