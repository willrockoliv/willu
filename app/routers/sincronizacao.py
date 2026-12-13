import json
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.services import agendador, ollama
from app.services.agendador import formatar_brt

router = APIRouter(prefix="/sincronizacao", tags=["Sincronização"])
templates = Jinja2Templates(directory="app/templates")


async def _painel(
    request: Request, db: AsyncSession, mensagem: str | None = None, erro: str | None = None,
    headers: dict | None = None,
) -> HTMLResponse:
    settings = get_settings()
    # Lido antes do primeiro await: uma tarefa recém-disparada pode terminar enquanto o banco responde
    rodando = agendador.em_andamento()
    config = await agendador.obter_config(db)
    try:
        resumo = json.loads(config.ultimo_resumo) if config.ultimo_resumo else None
    except ValueError:
        resumo = None
    return templates.TemplateResponse(
        request, "partials/sincronizacao_painel.html",
        {
            "config": config,
            "modo": config.modo.value if hasattr(config.modo, "value") else config.modo,
            "resumo": resumo,
            "ultima_execucao": formatar_brt(config.ultima_execucao),
            "proxima_execucao": formatar_brt(config.proxima_execucao),
            "rodando": rodando,
            "ultima_categorizacao": agendador.ultima_categorizacao,
            "progresso": agendador.progresso_atual() if rodando == "categorizacao" else None,
            "pluggy_configurada": bool(settings.PLUGGY_CLIENT_ID and settings.PLUGGY_CLIENT_SECRET),
            "ia_habilitada": ollama.habilitado(),
            "modelo_ia": settings.OLLAMA_CLASSIF_MODEL,
            "mensagem": mensagem,
            "erro": erro,
        },
        headers=headers,
    )


def _periodo(form) -> tuple[date | None, date | None]:
    """Converte o período do formulário em (início, fim) inclusivos; levanta ValueError se inválido."""
    hoje = date.today()
    preset = form.get("periodo") or "tudo"
    if preset == "mes_atual":
        return hoje.replace(day=1), None
    if preset == "mes_anterior":
        fim = hoje.replace(day=1) - timedelta(days=1)
        return fim.replace(day=1), fim
    if preset in ("30d", "90d", "365d"):
        return hoje - timedelta(days=int(preset[:-1])), None
    if preset == "personalizado":
        inicio = date.fromisoformat(form["data_inicio"]) if form.get("data_inicio") else None
        fim = date.fromisoformat(form["data_fim"]) if form.get("data_fim") else None
        if inicio and fim and inicio > fim:
            raise ValueError("a data inicial não pode ser maior que a final.")
        return inicio, fim
    return None, None


@router.get("/painel", response_class=HTMLResponse)
async def painel(request: Request, db: AsyncSession = Depends(get_db)):
    headers = None
    if request.query_params.get("acompanhando") and not agendador.em_andamento():
        # Fim de uma execução acompanhada pelo navegador: atualiza saldos na lista de contas
        headers = {"HX-Trigger": "contasAtualizadas"}
    return await _painel(request, db, headers=headers)


@router.post("/config", response_class=HTMLResponse)
async def salvar_config(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    try:
        intervalo = int(form.get("intervalo_horas") or 0)
    except ValueError:
        intervalo = 0
    try:
        await agendador.salvar_config(
            db,
            ativo=form.get("ativo") == "on",
            modo=form.get("modo", ""),
            horarios=form.get("horarios", ""),
            intervalo_horas=intervalo,
        )
    except agendador.ConfigInvalida as exc:
        await db.rollback()
        return await _painel(request, db, erro=str(exc))
    return await _painel(request, db, mensagem="Configuração salva.")


@router.post("/executar", response_class=HTMLResponse)
async def executar(request: Request, db: AsyncSession = Depends(get_db)):
    settings = get_settings()
    if not settings.PLUGGY_CLIENT_ID or not settings.PLUGGY_CLIENT_SECRET:
        return await _painel(request, db, erro="Pluggy não configurada no servidor.")
    if agendador.iniciar_em_background("sync") is None:
        return await _painel(request, db, erro="Já existe uma sincronização ou categorização em andamento.")
    return await _painel(request, db, mensagem="Sincronização iniciada.")


@router.post("/categorizar", response_class=HTMLResponse)
async def categorizar(request: Request, db: AsyncSession = Depends(get_db)):
    if not ollama.habilitado():
        return await _painel(request, db, erro="IA desabilitada (defina OLLAMA_ENABLED=true).")
    try:
        inicio, fim = _periodo(await request.form())
    except ValueError as exc:
        return await _painel(request, db, erro=f"Período inválido: {exc}")
    if agendador.iniciar_em_background("categorizacao", data_inicio=inicio, data_fim=fim) is None:
        return await _painel(request, db, erro="Já existe uma sincronização ou categorização em andamento.")
    return await _painel(request, db, mensagem="Categorização iniciada.")


@router.post("/reclassificar", response_class=HTMLResponse)
async def reclassificar(request: Request, db: AsyncSession = Depends(get_db)):
    if not ollama.habilitado():
        return await _painel(request, db, erro="IA desabilitada (defina OLLAMA_ENABLED=true).")
    try:
        inicio, fim = _periodo(await request.form())
    except ValueError as exc:
        return await _painel(request, db, erro=f"Período inválido: {exc}")
    if agendador.iniciar_em_background("reclassificacao", data_inicio=inicio, data_fim=fim) is None:
        return await _painel(request, db, erro="Já existe uma sincronização ou categorização em andamento.")
    return await _painel(
        request, db, mensagem="Reclassificação iniciada: refazendo as categorias da IA com base nas suas manuais."
    )


@router.post("/categorizar/cancelar", response_class=HTMLResponse)
async def cancelar_categorizacao(request: Request, db: AsyncSession = Depends(get_db)):
    if not agendador.solicitar_cancelamento_categorizacao():
        return await _painel(request, db, erro="Nenhuma categorização em andamento.")
    return await _painel(request, db, mensagem="Cancelamento solicitado: para após a transação atual.")
