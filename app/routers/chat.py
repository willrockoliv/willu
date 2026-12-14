import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.services import chat_jobs, ollama
from app.services.chat_financeiro import carregar_sistema, montar_mensagens_sync

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["Chat"])
templates = Jinja2Templates(directory="app/templates")


@router.get("/", response_class=HTMLResponse)
async def pagina_chat(request: Request):
    return templates.TemplateResponse(
        request, "chat.html", {"habilitado": ollama.habilitado()}
    )


@router.post("/enviar")
async def enviar(request: Request, db: AsyncSession = Depends(get_db)):
    """Recebe {pergunta, historico}, inicia a geração em background e devolve {id}."""
    corpo = await request.json()
    pergunta = (corpo.get("pergunta") or "").strip()
    historico = corpo.get("historico") or []
    if not pergunta:
        return JSONResponse({"id": chat_jobs.criar_job_pronto("Digite uma pergunta.")})

    if not ollama.habilitado():
        return JSONResponse(
            {"id": chat_jobs.criar_job_pronto("⚠️ O assistente de IA está desabilitado (OLLAMA_ENABLED=false).")}
        )

    sistema = await carregar_sistema(db)
    logger.debug("Contexto carregado: %s", sistema)
    mensagens = montar_mensagens_sync(sistema, historico, pergunta)
    return JSONResponse({"id": chat_jobs.iniciar_job(mensagens)})


@router.get("/resposta/{job_id}")
async def resposta(job_id: str, desde: int = 0):
    """Retorna o texto gerado a partir do offset `desde` e se a resposta terminou."""
    return JSONResponse(chat_jobs.consultar(job_id, max(desde, 0)))
