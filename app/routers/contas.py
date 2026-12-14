from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.conta import Conta, GrupoConta, TipoConta
from app.services import contas as svc
from app.services.agendador import formatar_brt

router = APIRouter(prefix="/contas", tags=["Contas"])
templates = Jinja2Templates(directory="app/templates")
templates.env.filters["data_brt"] = formatar_brt


async def _contexto(db: AsyncSession) -> dict:
    return {"grupos": await svc.listar_grupos(db), "tipos": list(TipoConta)}


async def _lista(request: Request, db: AsyncSession, erro: str | None = None):
    """Erros voltam com 200 para o HTMX renderizar a mensagem junto da lista."""
    contexto = await _contexto(db)
    contexto["erro"] = erro
    return templates.TemplateResponse(request, "partials/contas_lista.html", contexto)


@router.get("/", response_class=HTMLResponse)
async def listar_contas(request: Request, db: AsyncSession = Depends(get_db)):
    return templates.TemplateResponse(request, "contas.html", await _contexto(db))


@router.get("/lista", response_class=HTMLResponse)
async def lista_contas_partial(request: Request, db: AsyncSession = Depends(get_db)):
    return await _lista(request, db)


@router.post("/", response_class=HTMLResponse)
async def criar_conta(request: Request, db: AsyncSession = Depends(get_db)):
    """Cria subconta. Sem `grupo_id`, cria também a conta pai com o nome informado."""
    try:
        dados = svc.dados_conta_form_sync(await request.form())
        if "grupo_id" not in dados and not dados.get("nome"):
            raise ValueError("Informe o nome da conta")
        await svc.criar_conta(db, dados)
    except (ValueError, LookupError) as erro:
        return await _lista(request, db, str(erro))
    return await _lista(request, db)


@router.post("/grupos", response_class=HTMLResponse)
async def criar_grupo(request: Request, db: AsyncSession = Depends(get_db)):
    nome = str((await request.form()).get("nome", "")).strip()
    if not nome:
        return await _lista(request, db, "Informe o nome da conta")
    await svc.criar_grupo(db, nome)
    return await _lista(request, db)


@router.put("/grupos/{grupo_id}", response_class=HTMLResponse)
async def renomear_grupo(grupo_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    grupo = await db.get(GrupoConta, grupo_id)
    if not grupo:
        return HTMLResponse("<p class='text-red-500'>Conta não encontrada</p>", status_code=404)
    nome = str((await request.form()).get("nome", "")).strip()
    if nome:
        grupo.nome = nome
        await db.flush()
    return await _lista(request, db)


@router.delete("/grupos/{grupo_id}", response_class=HTMLResponse)
async def excluir_grupo(grupo_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    grupo = await db.get(GrupoConta, grupo_id)
    if grupo:
        try:
            await svc.excluir_grupo(db, grupo)
        except ValueError as erro:
            return await _lista(request, db, str(erro))
    return await _lista(request, db)


@router.put("/{conta_id}", response_class=HTMLResponse)
async def atualizar_conta(
    conta_id: int, request: Request, db: AsyncSession = Depends(get_db)
):
    conta = (await db.execute(select(Conta).where(Conta.id == conta_id))).scalar_one_or_none()
    if not conta:
        return HTMLResponse("<p class='text-red-500'>Conta não encontrada</p>", status_code=404)
    try:
        await svc.atualizar_conta(db, conta, svc.dados_conta_form_sync(await request.form()))
    except (ValueError, LookupError) as erro:
        return await _lista(request, db, str(erro))
    return await _lista(request, db)


@router.delete("/{conta_id}", response_class=HTMLResponse)
async def deletar_conta(
    conta_id: int, request: Request, db: AsyncSession = Depends(get_db)
):
    conta = (await db.execute(select(Conta).where(Conta.id == conta_id))).scalar_one_or_none()
    if conta:
        try:
            await svc.excluir_conta(db, conta)
        except ValueError as erro:
            return await _lista(request, db, str(erro))
    return await _lista(request, db)
