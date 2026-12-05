"""
Jobs de chat em memória. A geração roda em background no servidor e o navegador
busca o texto por polling, o que tolera quedas de conexão (ex.: WebKit no iOS).
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field

from app.services import ollama

logger = logging.getLogger(__name__)

TTL_SEGUNDOS = 600

_jobs: dict[str, "Job"] = {}
_tarefas: set[asyncio.Task] = set()


@dataclass
class Job:
    texto: str = ""
    concluido: bool = False
    criado: float = field(default_factory=time.monotonic)


def _limpar_antigos() -> None:
    agora = time.monotonic()
    for jid in [j for j, job in _jobs.items() if agora - job.criado > TTL_SEGUNDOS]:
        del _jobs[jid]


def criar_job_pronto(texto: str) -> str:
    """Job já concluído (ex.: erro imediato)."""
    _limpar_antigos()
    jid = uuid.uuid4().hex
    _jobs[jid] = Job(texto=texto, concluido=True)
    return jid


def iniciar_job(mensagens: list[dict]) -> str:
    _limpar_antigos()
    jid = uuid.uuid4().hex
    job = Job()
    _jobs[jid] = job
    tarefa = asyncio.create_task(_rodar(job, mensagens))
    _tarefas.add(tarefa)
    tarefa.add_done_callback(_tarefas.discard)
    return jid


async def _rodar(job: Job, mensagens: list[dict]) -> None:
    try:
        async for trecho in ollama.chat_stream(mensagens):
            job.texto += trecho
    except ollama.OllamaIndisponivel as exc:
        job.texto += f"\n\n⚠️ Assistente indisponível: {exc}"
    except Exception:
        logger.exception("Erro inesperado no chat")
        job.texto += "\n\n⚠️ Erro interno no assistente (veja os logs do app)."
    finally:
        job.concluido = True


def consultar(jid: str, desde: int = 0) -> dict:
    job = _jobs.get(jid)
    if job is None:
        return {"texto": "⚠️ Resposta expirada ou não encontrada.", "total": 0, "concluido": True}
    return {"texto": job.texto[desde:], "total": len(job.texto), "concluido": job.concluido}
