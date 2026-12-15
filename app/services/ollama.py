"""
Cliente mínimo para o Ollama local (HTTP via httpx).
Um único semáforo garante 1 inferência por vez (servidor com pouca CPU/RAM).
"""

import asyncio
import json
from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx

from app.config import get_settings

_semaforo: asyncio.Semaphore | None = None
_semaforo_loop: asyncio.AbstractEventLoop | None = None


class OllamaIndisponivel(Exception):
    """Ollama desabilitado, fora do ar, ocupado ou com timeout."""


def get_semaforo() -> asyncio.Semaphore:
    """Semáforo global (recriado se o event loop mudar, ex.: entre testes)."""
    global _semaforo, _semaforo_loop
    loop = asyncio.get_running_loop()
    if _semaforo is None or _semaforo_loop is not loop:
        _semaforo = asyncio.Semaphore(1)
        _semaforo_loop = loop
    return _semaforo


def habilitado() -> bool:
    return get_settings().OLLAMA_ENABLED


def modelo_chat() -> str:
    s = get_settings()
    return s.OLLAMA_CHAT_MODEL or s.OLLAMA_MODEL


def _cliente(
    transport: httpx.AsyncBaseTransport | None = None, timeout: float | None = None
) -> httpx.AsyncClient:
    s = get_settings()
    return httpx.AsyncClient(
        base_url=s.OLLAMA_URL,
        timeout=httpx.Timeout(timeout or s.OLLAMA_TIMEOUT, connect=5.0),
        transport=transport,
    )


async def decidir(
    estado: dict | str,
    perguntas: dict[str, dict],
    modelo: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """
    Consulta um modelo de decisão (ex.: d1-omni) via POST /v1/systemone.
    Retorna o dict `answers` (chave = nome da pergunta).
    """
    s = get_settings()
    if not s.OLLAMA_ENABLED:
        raise OllamaIndisponivel("Ollama desabilitado")
    payload = {
        "model": modelo or s.OLLAMA_CLASSIF_MODEL,
        "state": estado,
        "questions": perguntas,
        "keep_alive": s.OLLAMA_KEEP_ALIVE,
    }
    try:
        async with get_semaforo():
            async with _cliente(transport, timeout=max(s.OLLAMA_TIMEOUT, 60.0)) as client:
                resp = await client.post("/v1/systemone", json=payload)
                resp.raise_for_status()
                respostas = resp.json()["answers"]
                if not isinstance(respostas, dict):
                    raise ValueError("Resposta inválida do /v1/systemone")
                return respostas
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        raise OllamaIndisponivel(str(exc)) from exc


@asynccontextmanager
async def reservar_chat() -> AsyncIterator[None]:
    """Reserva o modelo para uma resposta inteira (várias chamadas quando há tools)."""
    sem = get_semaforo()
    if sem.locked():
        raise OllamaIndisponivel("Modelo ocupado, tente novamente em instantes")
    async with sem:
        yield


async def chat_stream(
    mensagens: list[dict],
    tools: list[dict] | None = None,
    modelo: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    formato: str | dict | None = None,
) -> AsyncIterator[tuple[str, str | list]]:
    """
    Chamada streaming (sem semáforo: envolva com `reservar_chat`). Gera eventos
    ("texto", str), ("pensando", str), ("tool_calls", list) e ("cortado", "") quando o limite
    de tokens (num_predict) interrompe a resposta. `formato` ("json" ou JSON Schema) restringe a saída.
    Levanta OllamaIndisponivel em falhas.
    """
    s = get_settings()
    if not s.OLLAMA_ENABLED:
        raise OllamaIndisponivel("Ollama desabilitado")
    payload = {
        "model": modelo or modelo_chat(),
        "messages": mensagens,
        "stream": True,
        "keep_alive": s.OLLAMA_KEEP_ALIVE,
        "options": {
            "temperature": 0.3,
            "num_predict": s.OLLAMA_CHAT_NUM_PREDICT,
            "num_ctx": s.OLLAMA_CHAT_NUM_CTX,
        },
    }
    if tools:
        payload["tools"] = tools
    if formato:
        payload["format"] = formato
    try:
        async with _cliente(transport, timeout=max(s.OLLAMA_TIMEOUT, 180.0)) as client:
            async with client.stream("POST", "/api/chat", json=payload) as resp:
                resp.raise_for_status()
                async for linha in resp.aiter_lines():
                    if not linha:
                        continue
                    dado = json.loads(linha)
                    if dado.get("error"):
                        raise OllamaIndisponivel(str(dado["error"]))
                    mensagem = dado.get("message") or {}
                    if mensagem.get("thinking"):
                        yield "pensando", mensagem["thinking"]
                    if mensagem.get("content"):
                        yield "texto", mensagem["content"]
                    if mensagem.get("tool_calls"):
                        yield "tool_calls", mensagem["tool_calls"]
                    if dado.get("done"):
                        if dado.get("done_reason") == "length":
                            yield "cortado", ""
                        break
    except (httpx.HTTPError, ValueError) as exc:
        raise OllamaIndisponivel(str(exc)) from exc
