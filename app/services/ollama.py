"""
Cliente mínimo para o Ollama local (HTTP via httpx).
Um único semáforo garante 1 inferência por vez (servidor com pouca CPU/RAM).
"""

import asyncio
import json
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


async def chat_json(
    mensagens: list[dict],
    schema: dict,
    modelo: str | None = None,
    num_predict: int = 40,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Chamada não-streaming com saída restrita a um JSON schema. Retorna o texto bruto."""
    s = get_settings()
    if not s.OLLAMA_ENABLED:
        raise OllamaIndisponivel("Ollama desabilitado")
    payload = {
        "model": modelo or s.OLLAMA_MODEL,
        "messages": mensagens,
        "stream": False,
        "format": schema,
        "keep_alive": s.OLLAMA_KEEP_ALIVE,
        "options": {"temperature": 0, "num_predict": num_predict, "num_ctx": 1024},
    }
    try:
        async with get_semaforo():
            async with _cliente(transport, timeout=max(s.OLLAMA_TIMEOUT, 60.0)) as client:
                resp = await client.post("/api/chat", json=payload)
                resp.raise_for_status()
                return resp.json()["message"]["content"]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise OllamaIndisponivel(str(exc)) from exc


async def chat_stream(
    mensagens: list[dict],
    modelo: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[str]:
    """Chamada streaming; gera pedaços de texto. Levanta OllamaIndisponivel em falhas."""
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
            "num_ctx": 2048,
        },
    }
    sem = get_semaforo()
    if sem.locked():
        raise OllamaIndisponivel("Modelo ocupado, tente novamente em instantes")
    try:
        async with sem:
            async with _cliente(transport, timeout=max(s.OLLAMA_TIMEOUT, 180.0)) as client:
                async with client.stream("POST", "/api/chat", json=payload) as resp:
                    resp.raise_for_status()
                    async for linha in resp.aiter_lines():
                        if not linha:
                            continue
                        dado = json.loads(linha)
                        trecho = dado.get("message", {}).get("content", "")
                        if trecho:
                            yield trecho
                        if dado.get("done"):
                            break
    except (httpx.HTTPError, ValueError) as exc:
        raise OllamaIndisponivel(str(exc)) from exc
