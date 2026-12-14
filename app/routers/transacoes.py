from datetime import date
from fastapi import APIRouter, Depends, Request, Query
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models.transacao import Transacao, StatusTransacao
from app.models.conta import Conta
from app.models.categoria import Categoria, NaturezaCategoria
from app.models.regra_transferencia import RegraTransferencia, TransferenciaAutomatica
from app.schemas.transacao import TransacaoCreate
from app.services.contas import listar_contas
from app.services.transferencias import (
    aplicar_regras_transferencia, atualizar_contrapartida, criar_regra_transferencia as criar_regra,
    definir_transferencia, excluir_transacao_com_contrapartida,
)

router = APIRouter(prefix="/transacoes", tags=["Transações"])
templates = Jinja2Templates(directory="app/templates")


async def _contexto_regras(db: AsyncSession) -> dict:
    contas = await listar_contas(db)
    regras = (await db.execute(select(RegraTransferencia).order_by(RegraTransferencia.id))).scalars().all()
    return {"contas_regras": contas, "regras_transferencia": regras, "contas_por_id": {conta.id: conta for conta in contas}}


async def _ids_contrapartidas(db: AsyncSession, transacoes) -> set[int]:
    ids = [transacao.id for transacao in transacoes]
    if not ids:
        return set()
    return set((await db.execute(select(TransferenciaAutomatica.destino_id).where(
        TransferenciaAutomatica.destino_id.in_(ids)
    ))).scalars().all())


@router.post("/regras-transferencia", response_class=HTMLResponse)
async def criar_regra_transferencia(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    erro = None
    try:
        await criar_regra(db, str(form.get("descricao", "")), int(str(form.get("origem_id", ""))), int(str(form.get("destino_id", ""))))
    except (ValueError, TypeError) as exc:
        erro = str(exc) if str(exc).startswith(("Informe", "Escolha", "A conta", "Já existe")) else "Escolha as contas de origem e destino."
    contexto = await _contexto_regras(db)
    contexto["erro_regra"] = erro
    return templates.TemplateResponse(request, "partials/regras_transferencia.html", contexto, headers={"HX-Trigger": "transacaoAtualizada"})


@router.delete("/regras-transferencia/{regra_id}", response_class=HTMLResponse)
async def excluir_regra_transferencia(regra_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    regra = await db.get(RegraTransferencia, regra_id)
    if regra:
        await db.delete(regra)
        await db.flush()
    return templates.TemplateResponse(request, "partials/regras_transferencia.html", await _contexto_regras(db))


def _filtrar_busca(query, busca: str | None):
    """Busca parcial, sem diferenciar maiúsculas, na descrição e na descrição do banco."""
    termo = (busca or "").strip()
    if not termo:
        return query
    return query.where(or_(
        Transacao.descricao.icontains(termo, autoescape=True),
        Transacao.descricao_banco.icontains(termo, autoescape=True),
    ))


def _filtrar_categoria(query, categoria: str | None):
    """`categoria`: id da categoria ou 'sem' (sem categoria). Valor inválido é ignorado."""
    if categoria == "sem":
        return query.where(Transacao.categoria_id.is_(None))
    if categoria and categoria.isdigit():
        return query.where(Transacao.categoria_id == int(categoria))
    return query


@router.get("/", response_class=HTMLResponse)
async def listar_transacoes(
    request: Request,
    conta_id: int | None = None,
    status: str | None = None,
    natureza: str | None = None,
    categoria: str | None = None,
    busca: str | None = None,
    mes: int | None = None,
    ano: int | None = None,
    db: AsyncSession = Depends(get_db),
):
    hoje = date.today()
    mes = mes or hoje.month
    ano = ano or hoje.year

    query = select(Transacao).options(
        selectinload(Transacao.categoria), selectinload(Transacao.conta).selectinload(Conta.grupo)
    ).order_by(Transacao.data_vencimento.desc())

    if conta_id:
        query = query.where(Transacao.conta_id == conta_id)
    if status:
        query = query.where(Transacao.status == status)
    if natureza:
        query = query.join(Categoria, Transacao.categoria_id == Categoria.id).where(
            Categoria.natureza == natureza
        )
    query = _filtrar_categoria(query, categoria)
    query = _filtrar_busca(query, busca)

    # Filtrar por mês/ano
    data_inicio = date(ano, mes, 1)
    if mes == 12:
        data_fim = date(ano + 1, 1, 1)
    else:
        data_fim = date(ano, mes + 1, 1)
    query = query.where(
        and_(
            Transacao.data_vencimento >= data_inicio,
            Transacao.data_vencimento < data_fim,
        )
    )

    result = await db.execute(query)
    transacoes = result.scalars().all()

    contas = await listar_contas(db)

    result_cats = await db.execute(select(Categoria).order_by(Categoria.nome))
    categorias = result_cats.scalars().all()

    return templates.TemplateResponse(
        request, "transacoes.html",
        {
            "transacoes": transacoes,
            "contas": contas,
            "categorias": categorias,
            "conta_id": conta_id,
            "status_filtro": status,
            "natureza_filtro": natureza,
            "categoria_filtro": categoria if categoria == "sem" or (categoria and categoria.isdigit()) else None,
            "busca": busca or "",
            "naturezas": [n.value for n in NaturezaCategoria],
            "mes": mes,
            "ano": ano,
            "hoje": hoje,
            "contrapartidas_ids": await _ids_contrapartidas(db, transacoes),
            **await _contexto_regras(db),
        },
    )


@router.get("/lista", response_class=HTMLResponse)
async def lista_transacoes_partial(
    request: Request,
    conta_id: int | None = None,
    natureza: str | None = None,
    categoria: str | None = None,
    busca: str | None = None,
    mes: int | None = None,
    ano: int | None = None,
    db: AsyncSession = Depends(get_db),
):
    hoje = date.today()
    mes = mes or hoje.month
    ano = ano or hoje.year

    query = select(Transacao).options(
        selectinload(Transacao.categoria), selectinload(Transacao.conta).selectinload(Conta.grupo)
    ).order_by(Transacao.data_vencimento.desc())
    if conta_id:
        query = query.where(Transacao.conta_id == conta_id)
    if natureza:
        query = query.join(Categoria, Transacao.categoria_id == Categoria.id).where(
            Categoria.natureza == natureza
        )
    query = _filtrar_categoria(query, categoria)
    query = _filtrar_busca(query, busca)

    data_inicio = date(ano, mes, 1)
    if mes == 12:
        data_fim = date(ano + 1, 1, 1)
    else:
        data_fim = date(ano, mes + 1, 1)
    query = query.where(
        and_(
            Transacao.data_vencimento >= data_inicio,
            Transacao.data_vencimento < data_fim,
        )
    )

    result = await db.execute(query)
    transacoes = result.scalars().all()

    categorias = (await db.execute(select(Categoria).order_by(Categoria.nome))).scalars().all()

    return templates.TemplateResponse(
        request, "partials/transacoes_lista.html",
        {
            "transacoes": transacoes,
            "categorias": categorias,
            "contrapartidas_ids": await _ids_contrapartidas(db, transacoes),
        },
    )


@router.get("/form", response_class=HTMLResponse)
async def form_transacao(request: Request, db: AsyncSession = Depends(get_db)):
    """Retorna o formulário modal para nova transação."""
    contas = await listar_contas(db)
    result_cats = await db.execute(select(Categoria).order_by(Categoria.nome))
    categorias = result_cats.scalars().all()

    return templates.TemplateResponse(
        request, "partials/transacao_form.html",
        {"contas": contas, "categorias": categorias, "transacao": None},
    )


@router.get("/form/{transacao_id}", response_class=HTMLResponse)
async def form_editar_transacao(
    transacao_id: int, request: Request, db: AsyncSession = Depends(get_db)
):
    """Retorna o formulário modal para editar transação."""
    result = await db.execute(select(Transacao).where(Transacao.id == transacao_id))
    transacao = result.scalar_one_or_none()

    contas = await listar_contas(db)
    result_cats = await db.execute(select(Categoria).order_by(Categoria.nome))
    categorias = result_cats.scalars().all()

    return templates.TemplateResponse(
        request, "partials/transacao_form.html",
        {"contas": contas, "categorias": categorias, "transacao": transacao},
    )


@router.post("/", response_class=HTMLResponse)
async def criar_transacao(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()

    valor = float(form.get("valor_previsto", 0))
    # Despesas são negativas
    tipo_valor = form.get("tipo_valor", "despesa")
    if tipo_valor == "despesa" and valor > 0:
        valor = -valor
    elif tipo_valor == "receita" and valor < 0:
        valor = -valor

    status = form.get("status", StatusTransacao.PROJETADA)

    parcela_atual_str = (form.get("parcela_atual") or "").strip()
    total_parcelas_str = (form.get("total_parcelas") or "").strip()

    transacao = Transacao(
        conta_id=int(form.get("conta_id")),
        categoria_id=int(form.get("categoria_id")) if form.get("categoria_id") else None,
        valor_previsto=valor,
        valor_realizado=valor if status == StatusTransacao.EXECUTADA.value else None,
        data_vencimento=date.fromisoformat(form.get("data_vencimento")),
        data_pagamento=date.fromisoformat(form.get("data_pagamento")) if form.get("data_pagamento") else None,
        status=status,
        descricao=form.get("descricao", ""),
        parcela_atual=int(parcela_atual_str) if parcela_atual_str else None,
        total_parcelas=int(total_parcelas_str) if total_parcelas_str else None,
    )
    if form.get("transferencia") == "1":
        definir_transferencia(transacao, True)
    db.add(transacao)
    await db.flush()
    await aplicar_regras_transferencia(db, transacao.conta_id, transacao.id)

    return HTMLResponse(
        headers={"HX-Trigger": "transacaoCriada"},
        content='<div class="p-3 bg-green-100 text-green-800 rounded-lg text-sm">✅ Transação criada com sucesso!</div>',
    )


@router.put("/{transacao_id}", response_class=HTMLResponse)
async def atualizar_transacao(
    transacao_id: int, request: Request, db: AsyncSession = Depends(get_db)
):
    form = await request.form()
    result = await db.execute(select(Transacao).where(Transacao.id == transacao_id))
    transacao = result.scalar_one_or_none()
    if not transacao:
        return HTMLResponse("<p class='text-red-500'>Transação não encontrada</p>", status_code=404)

    gerada = (await db.execute(select(TransferenciaAutomatica.id).where(TransferenciaAutomatica.destino_id == transacao_id))).first()
    if gerada:
        return HTMLResponse("Edite a transação de origem.", status_code=400)

    if form.get("descricao"):
        transacao.descricao = form["descricao"]
    if form.get("valor_previsto"):
        valor = float(form["valor_previsto"])
        tipo_valor = form.get("tipo_valor", "despesa")
        if tipo_valor == "despesa" and valor > 0:
            valor = -valor
        transacao.valor_previsto = valor
    if form.get("data_vencimento"):
        transacao.data_vencimento = date.fromisoformat(form["data_vencimento"])
    if form.get("categoria_id"):
        nova_categoria = int(form["categoria_id"])
        if nova_categoria != transacao.categoria_id:
            transacao.categoria_id = nova_categoria
            transacao.categoria_confianca = None  # escolhida pelo usuário, não pela IA
    if form.get("status"):
        transacao.status = form["status"]
    if form.get("data_pagamento"):
        transacao.data_pagamento = date.fromisoformat(form["data_pagamento"])
    if form.get("valor_realizado"):
        transacao.valor_realizado = float(form["valor_realizado"])

    parcela_atual_str = (form.get("parcela_atual") or "").strip()
    transacao.parcela_atual = int(parcela_atual_str) if parcela_atual_str else None
    total_parcelas_str = (form.get("total_parcelas") or "").strip()
    transacao.total_parcelas = int(total_parcelas_str) if total_parcelas_str else None
    if "transferencia" in form:
        definir_transferencia(transacao, form["transferencia"] == "1")

    await db.flush()
    await aplicar_regras_transferencia(db, transacao.conta_id, transacao.id)
    await atualizar_contrapartida(db, transacao)
    await db.flush()

    return HTMLResponse(
        headers={"HX-Trigger": "transacaoAtualizada"},
        content='<div class="p-3 bg-green-100 text-green-800 rounded-lg text-sm">✅ Transação atualizada!</div>',
    )


@router.patch("/{transacao_id}/categoria", response_class=HTMLResponse)
async def alterar_categoria_transacao(transacao_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    """Troca a categoria direto pela lista (campo vazio = sem categoria)."""
    transacao = await db.get(Transacao, transacao_id)
    if not transacao:
        return HTMLResponse("Transação não encontrada.", status_code=404)
    if transacao.transferencia:
        return HTMLResponse("Transferências não têm categoria.", status_code=400)

    form = await request.form()
    categoria_id = int(form["categoria_id"]) if form.get("categoria_id") else None
    if categoria_id is not None and categoria_id != transacao.categoria_id:
        if not await db.get(Categoria, categoria_id):
            return HTMLResponse("Categoria não encontrada.", status_code=400)
        transacao.categoria_id = categoria_id
        transacao.categoria_confianca = None  # escolhida pelo usuário, não pela IA
    elif categoria_id is None and transacao.categoria_id is not None:
        transacao.categoria_id = None
        transacao.categoria_confianca = None
    await db.flush()

    return HTMLResponse(headers={"HX-Trigger": "transacaoAtualizada"}, content="")


@router.patch("/{transacao_id}/transferencia", response_class=HTMLResponse)
async def alterar_transferencia_transacao(transacao_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    """Marca/desmarca transferência entre contas direto pela lista (campo ausente = desmarcada)."""
    transacao = await db.get(Transacao, transacao_id)
    if not transacao:
        return HTMLResponse("Transação não encontrada.", status_code=404)

    form = await request.form()
    marcada = form.get("transferencia") == "1"
    if not marcada:
        vinculo = (await db.execute(select(TransferenciaAutomatica.id).where(or_(
            TransferenciaAutomatica.origem_id == transacao_id,
            TransferenciaAutomatica.destino_id == transacao_id,
        )))).first()
        if vinculo:
            return HTMLResponse(
                "Transação ligada a uma regra de transferência não pode ser desmarcada.", status_code=400
            )

    definir_transferencia(transacao, marcada)
    await db.flush()

    return HTMLResponse(headers={"HX-Trigger": "transacaoAtualizada"}, content="")


@router.delete("/{transacao_id}", response_class=HTMLResponse)
async def deletar_transacao(
    transacao_id: int, request: Request, db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Transacao).where(Transacao.id == transacao_id))
    transacao = result.scalar_one_or_none()
    if transacao:
        try:
            await excluir_transacao_com_contrapartida(db, transacao)
        except ValueError as erro:
            return HTMLResponse(str(erro), status_code=400)

    return HTMLResponse(
        headers={"HX-Trigger": "transacaoDeletada"},
        content="",
    )
