from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.services.pluggy import (
    PluggyAccountNotFound, PluggyError, PluggyImportConflict,
    criar_connect_token, importar_contas, importar_transacoes_demo,
)


router = APIRouter()


class ConnectTokenRequest(BaseModel):
    clientUserId: str | None = None


class ImportarContasRequest(BaseModel):
    itemId: UUID


@router.post("/api/connect-token")
async def connect_token(request: ConnectTokenRequest, response: Response):
    settings = get_settings()
    if not settings.PLUGGY_CLIENT_ID or not settings.PLUGGY_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Pluggy nao configurada")

    try:
        access_token = await criar_connect_token(request.clientUserId)
    except PluggyError as exc:
        raise HTTPException(status_code=502, detail=f"Falha ao criar token Pluggy: {exc}") from None

    response.headers["Cache-Control"] = "no-store"
    return {"accessToken": access_token}


@router.post("/api/pluggy/importar-contas")
async def importar_contas_pluggy(request: ImportarContasRequest, db: AsyncSession = Depends(get_db)):
    settings = get_settings()
    if not settings.PLUGGY_CLIENT_ID or not settings.PLUGGY_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Pluggy nao configurada")
    try:
        resumo = await importar_contas(str(request.itemId), db)
    except PluggyError as exc:
        raise HTTPException(status_code=502, detail=f"Falha ao importar contas Pluggy: {exc}") from None
    resumo.pop("conta_ids", None)
    return resumo


@router.post("/api/pluggy/contas/{conta_id}/importar-transacoes")
async def importar_transacoes_pluggy(conta_id: int, db: AsyncSession = Depends(get_db)):
    settings = get_settings()
    if not settings.PLUGGY_CLIENT_ID or not settings.PLUGGY_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Pluggy nao configurada")
    try:
        return await importar_transacoes_demo(conta_id, db)
    except PluggyAccountNotFound:
        raise HTTPException(status_code=404, detail="Conta nao encontrada") from None
    except PluggyImportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except PluggyError as exc:
        raise HTTPException(status_code=502, detail=f"Falha ao importar transacoes Pluggy: {exc}") from None