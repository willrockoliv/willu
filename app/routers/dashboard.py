from datetime import date, timedelta
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.projecao import ROTULOS_MOTIVO, StatusSugestao, SugestaoProjecao
from app.services import dashboard as svc
from app.services.projecao import calcular_projecao, carregar_contas

router = APIRouter(tags=["Dashboard"])
templates = Jinja2Templates(directory="app/templates")


def _periodo(data_inicio: str | None, data_fim: str | None, dias_futuro: int, hoje: date) -> tuple[date, date]:
    inicio = date.fromisoformat(data_inicio) if data_inicio else hoje - timedelta(days=30)
    fim = date.fromisoformat(data_fim) if data_fim else hoje + timedelta(days=dias_futuro)
    return inicio, fim


async def _selecao(db: AsyncSession, conta_ids: list[int], conta_id: int | None):
    """(contas selecionadas, ids, todas_selecionadas)."""
    todas = await carregar_contas(db)
    ids_todas = [c.id for c in todas]
    ids = svc.resolver_selecao_sync(ids_todas, conta_ids, conta_id)
    return [c for c in todas if c.id in ids], ids, len(ids) == len(ids_todas)


async def _sugestoes_pendentes(db: AsyncSession, ids: list[int]) -> int:
    return (await db.execute(
        select(func.count(SugestaoProjecao.id))
        .where(SugestaoProjecao.status == StatusSugestao.PENDENTE, SugestaoProjecao.conta_id.in_(ids or [0]))
    )).scalar() or 0


def _fim_do_mes(hoje: date) -> date:
    if hoje.month == 12:
        return date(hoje.year, 12, 31)
    return date(hoje.year, hoje.month + 1, 1) - timedelta(days=1)


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    conta_ids: list[int] = Query(default=[]),
    conta_id: int | None = None,
    dias_futuro: int = 90,
    data_inicio: str | None = None,
    data_fim: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Página principal: visão consolidada de todas as contas (ou das selecionadas no filtro)."""
    hoje = date.today()
    grupos = await svc.listar_grupos(db)
    if not grupos:
        return templates.TemplateResponse(
            request, "dashboard.html",
            {"grupos": [], "projecao": [], "hoje": hoje, "dias_futuro": dias_futuro,
             "data_inicio": "", "data_fim": ""},
        )

    contas, ids, todas = await _selecao(db, conta_ids, conta_id)
    dt_inicio, dt_fim = _periodo(data_inicio, data_fim, dias_futuro, hoje)
    projecao = await calcular_projecao(db, ids, dt_inicio, dt_fim, hoje=hoje, incluir_sugestoes=True)

    saldo_atual = saldo_fim_mes = saldo_fim_mes_sugestoes = 0.0
    fim_mes = _fim_do_mes(hoje).isoformat()
    for p in projecao:
        if p["data"] == hoje.isoformat():
            saldo_atual = p["saldo"]
        if p["data"] == fim_mes:
            saldo_fim_mes = p["saldo"]
            saldo_fim_mes_sugestoes = p["saldo_com_sugestoes"]
    dias_negativos = sum(1 for p in projecao if p["saldo"] < 0 and p["tipo"] == "projetado")

    cartoes = await svc.resumos_cartoes(db, contas, hoje)
    faturas_abertas = round(sum(c["restante"] for c in cartoes), 2)
    filtro_qs = svc.query_filtro(ids, todas, data_inicio=dt_inicio.isoformat(), data_fim=dt_fim.isoformat())

    return templates.TemplateResponse(
        request, "dashboard.html",
        {
            "grupos": grupos,
            "selecionadas": set(ids),
            "todas_selecionadas": todas,
            "contas_selecionadas": contas,
            "tem_corrente": any(not c.is_cartao for c in contas),
            "projecao": projecao,
            "saldo_atual": saldo_atual,
            "saldo_livre": svc.saldo_livre_sync(projecao, hoje, faturas_abertas),
            "faturas_abertas": faturas_abertas,
            "saldo_fim_mes": saldo_fim_mes,
            "saldo_fim_mes_sugestoes": saldo_fim_mes_sugestoes,
            "sugestoes_pendentes": await _sugestoes_pendentes(db, ids),
            "tem_previa_sugestoes": any(p["mov_sugestoes"] for p in projecao),
            "abrir_painel": request.query_params.get("painel") == "projecoes",
            "dias_negativos": dias_negativos,
            "cartoes": cartoes,
            "hoje": hoje,
            "dias_futuro": dias_futuro,
            "data_inicio": dt_inicio.isoformat(),
            "data_fim": dt_fim.isoformat(),
            "despesas_natureza": await svc.despesas_por_natureza(db, ids, dt_inicio, dt_fim),
            "gastos_categoria": await svc.gastos_por_categoria(db, ids, dt_inicio, dt_fim),
            "filtro_qs": filtro_qs,
            "contas_qs": svc.query_filtro(ids, todas),
        },
    )


@router.get("/api/projecao", response_class=HTMLResponse)
async def api_projecao(
    request: Request,
    conta_ids: list[int] = Query(default=[]),
    conta_id: int | None = None,
    dias_futuro: int = 90,
    data_inicio: str | None = None,
    data_fim: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Retorna o partial do gráfico via HTMX."""
    hoje = date.today()
    dt_inicio, dt_fim = _periodo(data_inicio, data_fim, dias_futuro, hoje)
    _, ids, _ = await _selecao(db, conta_ids, conta_id)
    projecao = await calcular_projecao(db, ids, dt_inicio, dt_fim, hoje=hoje)
    return templates.TemplateResponse(request, "partials/grafico.html", {"projecao": projecao, "hoje": hoje})


@router.get("/api/projecao-lista", response_class=HTMLResponse)
async def api_projecao_lista(
    request: Request,
    conta_ids: list[int] = Query(default=[]),
    conta_id: int | None = None,
    dias_futuro: int = 90,
    data_inicio: str | None = None,
    data_fim: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Retorna o partial da lista de projeção via HTMX."""
    hoje = date.today()
    dt_inicio, dt_fim = _periodo(data_inicio, data_fim, dias_futuro, hoje)
    _, ids, _ = await _selecao(db, conta_ids, conta_id)
    projecao = await calcular_projecao(db, ids, dt_inicio, dt_fim, hoje=hoje, incluir_sugestoes=True)
    return templates.TemplateResponse(
        request, "partials/projecao_lista.html", {"projecao": projecao, "hoje": hoje, "motivos": ROTULOS_MOTIVO}
    )


@router.get("/api/calendario", response_class=HTMLResponse)
async def api_calendario(
    request: Request,
    conta_ids: list[int] = Query(default=[]),
    conta_id: int | None = None,
    ano: int | None = None,
    mes: int | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Retorna o partial do calendário financeiro via HTMX."""
    hoje = date.today()
    ano = ano or hoje.year
    mes = mes or hoje.month

    data_inicio = date(ano, mes, 1)
    if mes == 12:
        data_fim = date(ano + 1, 1, 1) - timedelta(days=1)
    else:
        data_fim = date(ano, mes + 1, 1) - timedelta(days=1)

    _, ids, todas = await _selecao(db, conta_ids, conta_id)
    projecao = await calcular_projecao(db, ids, data_inicio, data_fim, hoje=hoje)

    return templates.TemplateResponse(
        request, "partials/calendario.html",
        {
            "projecao": projecao,
            "ano": ano,
            "mes": mes,
            "contas_qs": svc.query_filtro(ids, todas),
            "hoje": hoje,
            # Weekday do dia 1 do mês (0=segunda, 6=domingo) para alinhar o grid
            "primeiro_weekday": data_inicio.weekday(),
        },
    )


@router.get("/api/dashboard/transacoes", response_class=HTMLResponse)
async def api_dashboard_transacoes(
    request: Request,
    conta_ids: list[int] = Query(default=[]),
    conta_id: int | None = None,
    dias_futuro: int = 90,
    data_inicio: str | None = None,
    data_fim: str | None = None,
    categoria: str | None = None,
    pagina: int = 1,
    db: AsyncSession = Depends(get_db),
):
    """Lista paginada das transações do dashboard (filtrável por categoria a partir do ranking)."""
    hoje = date.today()
    dt_inicio, dt_fim = _periodo(data_inicio, data_fim, dias_futuro, hoje)
    _, ids, todas = await _selecao(db, conta_ids, conta_id)
    if categoria not in (None, "", "sem") and not categoria.isdigit():
        categoria = None
    dados = await svc.listar_transacoes(db, ids, dt_inicio, dt_fim, categoria or None, pagina)
    return templates.TemplateResponse(
        request, "partials/dashboard_transacoes.html",
        {
            **dados,
            "hoje": hoje,
            "categoria": categoria or "",
            "filtro_qs": svc.query_filtro(ids, todas, data_inicio=dt_inicio.isoformat(), data_fim=dt_fim.isoformat()),
        },
    )
