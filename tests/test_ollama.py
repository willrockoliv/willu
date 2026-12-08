"""Testes do classificador LLM e do chat financeiro (Ollama mockado via httpx.MockTransport)."""

import asyncio
import json
from datetime import date

import httpx
import pytest

from app.config import get_settings
from app.schemas.conciliacao import LinhaExtrato, SugestaoConciliacao
from app.services import ollama
from app.services.chat_financeiro import (
    MAX_HISTORICO,
    montar_contexto_sync,
    montar_mensagens_sync,
)
from app.services.classificador_llm import (
    ClassificadorLLM,
    montar_prompt_sync,
    parse_resposta_sync,
)

CATS = [
    {"id": 1, "nome": "Mercado", "tipo": "Despesa"},
    {"id": 2, "nome": "Transporte", "tipo": "Despesa"},
    {"id": 3, "nome": "Salário", "tipo": "Receita"},
]


@pytest.fixture
def ollama_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "OLLAMA_ENABLED", True)


def _linha(desc="PAG MERCADO XYZ", valor=-50.0):
    return LinhaExtrato(data=date(2026, 1, 10), descricao=desc, valor=valor)


def _transport(content=None, status=200, chamadas=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if chamadas is not None:
            chamadas.append(request)
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, json={"message": {"content": content}})

    return httpx.MockTransport(handler)


class TestPromptEParse:
    def test_prompt_filtra_categorias_pelo_sinal(self):
        msgs = montar_prompt_sync(_linha(valor=-10), CATS)
        texto = msgs[1]["content"]
        assert "1|Mercado" in texto and "3|Salário" not in texto

    def test_parse_valido(self):
        assert parse_resposta_sync('{"categoria_id": 1}', CATS, -10)["nome"] == "Mercado"

    @pytest.mark.parametrize("texto", ["lixo", '{"categoria_id": 99}', '{"categoria_id": 0}', "{}"])
    def test_parse_invalido(self, texto):
        assert parse_resposta_sync(texto, CATS, -10) is None

    def test_parse_tipo_incompativel(self):
        assert parse_resposta_sync('{"categoria_id": 3}', CATS, -10) is None


class TestClassificador:
    async def test_desabilitado_nao_chama(self):
        chamadas = []
        c = ClassificadorLLM(CATS, transport=_transport('{"categoria_id": 1}', chamadas=chamadas))
        assert await c.classificar(_linha()) is None
        assert chamadas == []

    async def test_aplica_em_nova(self, ollama_on):
        c = ClassificadorLLM(CATS, transport=_transport('{"categoria_id": 1}'))
        s = await c.aplicar(SugestaoConciliacao(linha_extrato=_linha(), origem="nova"))
        assert (s.origem, s.categoria_id, s.categoria_nome) == ("llm", 1, "Mercado")

    async def test_nao_altera_outras_origens(self, ollama_on):
        c = ClassificadorLLM(CATS, transport=_transport('{"categoria_id": 1}'))
        s = await c.aplicar(SugestaoConciliacao(linha_extrato=_linha(), origem="fuzzy"))
        assert s.origem == "fuzzy"

    async def test_cache_por_descricao(self, ollama_on):
        chamadas = []
        c = ClassificadorLLM(CATS, transport=_transport('{"categoria_id": 1}', chamadas=chamadas))
        await c.classificar(_linha())
        await c.classificar(_linha("pag mercado xyz"))
        assert len(chamadas) == 1

    async def test_falha_ativa_circuit_breaker(self, ollama_on):
        chamadas = []
        c = ClassificadorLLM(CATS, transport=_transport(status=500, chamadas=chamadas))
        assert await c.classificar(_linha("A")) is None
        assert await c.classificar(_linha("B")) is None
        assert c.quebrado and len(chamadas) == 1


class TestChatContexto:
    def test_saldo_com_historico_importado(self):
        contas = [{"id": 1, "nome": "Demo", "saldo_inicial": 1050}]
        transacoes = [
            {"conta_id": 1, "descricao": "Compra", "categoria": None,
             "valor_previsto": -100, "valor_realizado": -100,
             "data_vencimento": date(2026, 1, 1), "data_pagamento": date(2026, 1, 1),
             "status": "Executada"},
            {"conta_id": 1, "descricao": "Receita", "categoria": None,
             "valor_previsto": 50, "valor_realizado": 50,
             "data_vencimento": date(2026, 1, 2), "data_pagamento": date(2026, 1, 2),
             "status": "Executada"},
        ]
        contexto = montar_contexto_sync(contas, transacoes, date(2026, 1, 2))
        assert "Demo: R$ 1.000,00" in contexto

    def test_contexto_saldo_e_resumo(self):
        contas = [{"id": 1, "nome": "Nubank", "saldo_inicial": 1000}]
        trans = [
            {"conta_id": 1, "descricao": "Mercado", "categoria": "Alimentação",
             "valor_previsto": -200, "valor_realizado": -200,
             "data_vencimento": date(2026, 1, 5), "data_pagamento": date(2026, 1, 5),
             "status": "Executada"},
            {"conta_id": 1, "descricao": "Aluguel", "categoria": "Moradia",
             "valor_previsto": -900, "valor_realizado": None,
             "data_vencimento": date(2026, 2, 5), "data_pagamento": None,
             "status": "Projetada"},
        ]
        ctx = montar_contexto_sync(contas, trans, date(2026, 1, 20))
        assert "Nubank: R$ 800,00" in ctx
        assert "Alimentação: R$ 200,00" in ctx
        assert "Aluguel" in ctx

    def test_historico_truncado_e_sanitizado(self):
        hist = [{"role": "user", "content": f"m{i}"} for i in range(20)]
        hist.append({"role": "system", "content": "injetado"})
        msgs = montar_mensagens_sync("ctx", hist, "pergunta")
        assert len(msgs) == MAX_HISTORICO + 2
        assert all(m["content"] != "injetado" for m in msgs)
        assert msgs[-1] == {"role": "user", "content": "pergunta"}


class TestChatRotas:
    async def test_pagina(self, client):
        r = await client.get("/chat/")
        assert r.status_code == 200 and "Chat financeiro" in r.text

    async def _resposta_final(self, client, job_id):
        for _ in range(50):
            d = (await client.get(f"/chat/resposta/{job_id}")).json()
            if d["concluido"]:
                return d["texto"]
            await asyncio.sleep(0.02)
        raise AssertionError("job não concluiu")

    async def test_enviar_desabilitado(self, client):
        job = (await client.post("/chat/enviar", json={"pergunta": "oi"})).json()["id"]
        assert "desabilitado" in await self._resposta_final(client, job)

    async def test_enviar_e_consultar(self, client, ollama_on, monkeypatch):
        linhas = "\n".join(json.dumps(d) for d in [
            {"message": {"content": "Olá"}, "done": False},
            {"message": {"content": " mundo"}, "done": True},
        ])
        original = ollama._cliente
        monkeypatch.setattr(
            ollama, "_cliente",
            lambda transport=None, timeout=None: original(httpx.MockTransport(lambda req: httpx.Response(200, text=linhas))),
        )
        job = (await client.post("/chat/enviar", json={"pergunta": "oi"})).json()["id"]
        assert await self._resposta_final(client, job) == "Olá mundo"
        parcial = (await client.get(f"/chat/resposta/{job}?desde=4")).json()
        assert parcial["texto"] == "mundo"

    async def test_enviar_ollama_fora(self, client, ollama_on, monkeypatch):
        original = ollama._cliente
        monkeypatch.setattr(
            ollama, "_cliente",
            lambda transport=None, timeout=None: original(httpx.MockTransport(lambda req: httpx.Response(500))),
        )
        job = (await client.post("/chat/enviar", json={"pergunta": "oi"})).json()["id"]
        assert "indisponível" in await self._resposta_final(client, job)

    async def test_job_inexistente(self, client):
        d = (await client.get("/chat/resposta/naoexiste")).json()
        assert d["concluido"] and "expirada" in d["texto"]
