import asyncio
import contextlib
import logging

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager

from app.config import get_settings
from app.database import engine, Base
from app.routers import dashboard, contas, categorias, transacoes, importacao, chat, pluggy, sincronizacao, projecoes
from app.services.agendador import loop_agendador


settings = get_settings()

app_logger = logging.getLogger("app")
app_logger.setLevel(logging.DEBUG if settings.DEBUG else logging.INFO)
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter("%(levelname)s: %(name)s: %(message)s"))
app_logger.addHandler(handler)
app_logger.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Criar tabelas no startup (dev only — em produção use Alembic)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # Sincronização periódica Pluggy (rodar com 1 único worker para não duplicar execuções)
    agendador = asyncio.create_task(loop_agendador()) if settings.SYNC_SCHEDULER_ENABLED else None
    yield
    if agendador:
        agendador.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await agendador


app = FastAPI(title=settings.APP_TITLE, lifespan=lifespan)

# Routers
app.include_router(dashboard.router)
app.include_router(contas.router)
app.include_router(categorias.router)
app.include_router(transacoes.router)
app.include_router(importacao.router)
app.include_router(chat.router)
app.include_router(pluggy.router)
app.include_router(sincronizacao.router)
app.include_router(projecoes.router)
