"""Testes do classificador LLM e do chat financeiro (Ollama mockado via httpx.MockTransport)."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import date

import httpx
import pytest

from app.config import get_settings
from app.schemas.conciliacao import LinhaExtrato, SugestaoConciliacao
from app.services import ollama
from app.services.chat_financeiro import (
    MAX_HISTORICO,
    montar_mensagens_sync,
    montar_sistema_sync,
)
from app.services.classificador_llm import (
    MAX_CATEGORIAS_POR_PERGUNTA,
    OPCAO_NENHUMA,
    ClassificadorLLM,
    categorias_do_tipo_sync,
    categorizar_transacoes,
    montar_estado_sync,
    montar_perguntas_sync,
    parse_decisao_sync,
)

CATS = [
    {"id": 1, "nome": "Mercado", "tipo": "Despesa"},
    {"id": 2, "nome": "Transporte", "tipo": "Despesa"},
    {"id": 3, "nome": "Salário", "tipo": "Receita"},
]


@pytest.mark.parametrize("debug", [True, False])
def test_logs_app_com_uvicorn(debug):
    codigo = """
import logging
from uvicorn.config import Config
Config("app.main:app")
import app.main
logger = logging.getLogger("app.routers.chat")
logger.debug("debug-probe")
logger.info("info-probe")
logger.warning("warning-probe")
"""
    ambiente = {**os.environ, "DEBUG": str(debug)}
    resultado = subprocess.run(
        [sys.executable, "-c", codigo], env=ambiente, capture_output=True, text=True, check=True
    )
    saida = resultado.stdout + resultado.stderr
    assert saida.count("debug-probe") == int(debug)
    assert saida.count("info-probe") == 1
    assert saida.count("warning-probe") == 1


@pytest.fixture
def ollama_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "OLLAMA_ENABLED", True)


def _linha(desc="PAG MERCADO XYZ", valor=-50.0):
    return LinhaExtrato(data=date(2026, 1, 10), descricao=desc, valor=valor)


def _resposta(escolha="c1", prob=0.9):
    return {"type": "choice", "choice": escolha, "probabilities": {escolha: prob}, "confidence": prob}


def _transport(escolha="c1", prob=0.9, status=200, chamadas=None, decisor=None):
    """Mock do /v1/systemone: responde `escolha` para todas as perguntas (ou usa `decisor(perguntas)`)."""

    def handler(request: httpx.Request) -> httpx.Response:
        corpo = json.loads(request.content)
        if chamadas is not None:
            chamadas.append(corpo)
        if status != 200:
            return httpx.Response(status)
        perguntas = corpo["questions"]
        if decisor:
            return httpx.Response(200, json={"answers": decisor(perguntas)})
        return httpx.Response(200, json={"answers": {n: _resposta(escolha, prob) for n in perguntas}})

    return httpx.MockTransport(handler)


class TestPerguntasEParse:
    def test_filtra_categorias_pelo_sinal(self):
        assert [c["id"] for c in categorias_do_tipo_sync(CATS, -10)] == [1, 2]
        assert [c["id"] for c in categorias_do_tipo_sync(CATS, 10)] == [3]

    def test_estado_com_dica_do_banco(self):
        estado = montar_estado_sync(" UBER *TRIP ", -23.5, "Transporte por app")
        assert estado == {
            "descricao": "UBER *TRIP", "valor": "R$ 23.50", "tipo": "Despesa",
            "categoria_do_banco": "Transporte por app",
        }
        assert "categoria_do_banco" not in montar_estado_sync("PIX", 10)

    def test_pergunta_choice_com_opcao_nenhuma(self):
        perguntas = montar_perguntas_sync(CATS[:2])
        assert list(perguntas) == ["bloco_0"]
        assert perguntas["bloco_0"]["type"] == "choice"
        assert perguntas["bloco_0"]["criteria"] == {"c1": "Mercado", "c2": "Transporte", OPCAO_NENHUMA: "Nenhuma das categorias listadas"}

    def test_mais_de_25_categorias_viram_blocos(self):
        cats = [{"id": i, "nome": f"C{i}", "tipo": "Despesa"} for i in range(1, 31)]
        perguntas = montar_perguntas_sync(cats)
        assert list(perguntas) == ["bloco_0", "bloco_1"]
        assert len(perguntas["bloco_0"]["criteria"]) == MAX_CATEGORIAS_POR_PERGUNTA + 1
        assert len(perguntas["bloco_1"]["criteria"]) == 6

    def test_parse_valido_usa_probabilidade_da_escolha(self):
        r = parse_decisao_sync({"choice": "c2", "probabilities": {"c2": 0.7, "c1": 0.2}, "confidence": 0.5}, CATS)
        assert (r.categoria["nome"], r.confianca) == ("Transporte", 0.7)

    @pytest.mark.parametrize("resposta", [
        None, "lixo", {}, {"choice": OPCAO_NENHUMA, "confidence": 0.9}, {"choice": "c99", "confidence": 0.9},
        {"choice": "cx", "confidence": 0.9}, {"choice": "c1"}, {"choice": "c1", "confidence": 1.5},
    ])
    def test_parse_invalido(self, resposta):
        assert parse_decisao_sync(resposta, CATS) is None


class TestClassificador:
    async def test_desabilitado_nao_chama(self):
        chamadas = []
        c = ClassificadorLLM(CATS, transport=_transport(chamadas=chamadas))
        assert await c.classificar("PAG MERCADO", -10) is None
        assert chamadas == []

    async def test_envia_modelo_estado_e_so_categorias_do_tipo(self, ollama_on):
        chamadas = []
        c = ClassificadorLLM(CATS, transport=_transport(chamadas=chamadas))
        r = await c.classificar("PAG MERCADO", -10, "Supermercado")
        assert (r.categoria["id"], r.confianca) == (1, 0.9)
        corpo = chamadas[0]
        assert corpo["model"] == get_settings().OLLAMA_CLASSIF_MODEL
        assert corpo["state"]["categoria_do_banco"] == "Supermercado"
        assert "c3" not in corpo["questions"]["bloco_0"]["criteria"]

    async def test_abaixo_da_confianca_minima(self, ollama_on):
        c = ClassificadorLLM(CATS, transport=_transport(prob=0.59), confianca_minima=0.6)
        assert await c.classificar("PAG MERCADO", -10) is None

    async def test_nenhuma(self, ollama_on):
        c = ClassificadorLLM(CATS, transport=_transport(escolha=OPCAO_NENHUMA))
        assert await c.classificar("PAG MERCADO", -10) is None

    async def test_torneio_com_mais_de_25_categorias(self, ollama_on):
        cats = [{"id": i, "nome": f"C{i}", "tipo": "Despesa"} for i in range(1, 31)]
        chamadas = []

        def decisor(perguntas):
            if "final" in perguntas:
                return {"final": _resposta("c28", 0.8)}
            return {"bloco_0": _resposta("c5", 0.9), "bloco_1": _resposta("c28", 0.95)}

        c = ClassificadorLLM(cats, transport=_transport(chamadas=chamadas, decisor=decisor))
        r = await c.classificar("X", -10)
        assert (r.categoria["id"], r.confianca) == (28, 0.8)
        assert len(chamadas) == 2
        assert set(chamadas[1]["questions"]["final"]["criteria"]) == {"c5", "c28", OPCAO_NENHUMA}

    async def test_aplica_em_nova(self, ollama_on):
        c = ClassificadorLLM(CATS, transport=_transport())
        s = await c.aplicar(SugestaoConciliacao(linha_extrato=_linha(), origem="nova"))
        assert (s.origem, s.categoria_id, s.categoria_nome, s.score) == ("llm", 1, "Mercado", 90.0)

    async def test_nao_altera_outras_origens(self, ollama_on):
        c = ClassificadorLLM(CATS, transport=_transport())
        s = await c.aplicar(SugestaoConciliacao(linha_extrato=_linha(), origem="fuzzy"))
        assert s.origem == "fuzzy"

    async def test_cache_por_descricao(self, ollama_on):
        chamadas = []
        c = ClassificadorLLM(CATS, transport=_transport(chamadas=chamadas))
        await c.classificar("PAG MERCADO XYZ", -10)
        await c.classificar("pag mercado xyz", -20)
        assert len(chamadas) == 1

    async def test_falha_ativa_circuit_breaker(self, ollama_on):
        chamadas = []
        c = ClassificadorLLM(CATS, transport=_transport(status=404, chamadas=chamadas))
        assert await c.classificar("A", -10) is None
        assert await c.classificar("B", -10) is None
        assert c.quebrado and len(chamadas) == 1


class TestCategorizarTransacoes:
    async def _dados(self, db):
        from app.models.categoria import Categoria, NaturezaCategoria, TipoCategoria
        from app.models.conta import Conta
        from app.models.transacao import StatusTransacao, Transacao

        conta = Conta(nome="Banco", saldo_inicial=0)
        cat = Categoria(nome="Mercado", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.VARIAVEL)
        db.add_all([conta, cat])
        await db.flush()
        nova = Transacao(conta_id=conta.id, descricao="PAG MERCADO", valor_previsto=-50,
                         data_vencimento=date(2026, 1, 10), status=StatusTransacao.EXECUTADA)
        ja_categorizada = Transacao(conta_id=conta.id, descricao="OUTRA", valor_previsto=-10, categoria_id=cat.id,
                                    data_vencimento=date(2026, 1, 10), status=StatusTransacao.EXECUTADA)
        db.add_all([nova, ja_categorizada])
        await db.flush()
        return cat, nova, ja_categorizada

    async def test_grava_categoria_e_confianca(self, db_session, ollama_on):
        cat, nova, ja = await self._dados(db_session)
        chamadas = []
        resumo = await categorizar_transacoes(
            db_session, [(nova, "Supermercado"), (ja, None)], transport=_transport(f"c{cat.id}", 0.85, chamadas=chamadas)
        )
        assert resumo == {"categorizadas": 1, "sem_categoria": 0, "ia_indisponivel": False}
        assert nova.categoria_id == cat.id and float(nova.categoria_confianca) == 0.85
        assert ja.categoria_confianca is None and len(chamadas) == 1

    async def test_ia_desligada(self, db_session):
        _, nova, _ = await self._dados(db_session)
        resumo = await categorizar_transacoes(db_session, [(nova, None)])
        assert resumo == {"categorizadas": 0, "sem_categoria": 1, "ia_indisponivel": True}
        assert nova.categoria_id is None

    async def test_ollama_fora(self, db_session, ollama_on):
        _, nova, _ = await self._dados(db_session)
        resumo = await categorizar_transacoes(db_session, [(nova, None)], transport=_transport(status=500))
        assert resumo == {"categorizadas": 0, "sem_categoria": 1, "ia_indisponivel": True}


class TestChatContexto:
    def test_sistema_com_data_contas_e_categorias(self):
        sistema = montar_sistema_sync(date(2026, 12, 14), ["Nubank › Conta corrente"], ["Mercado", "Salário"])
        assert "Hoje é 2026-12-14 (segunda-feira)" in sistema
        assert "mês passado 2026-11-01 a 2026-11-30" in sistema
        assert "últimos 3 meses completos 2026-09-01 a 2026-11-30" in sistema
        assert "este ano 2026-01-01 a 2026-12-14" in sistema
        assert "Contas: Nubank › Conta corrente" in sistema
        assert "Categorias: Mercado, Salário" in sistema

    def test_sistema_orienta_formatacao(self):
        sistema = montar_sistema_sync(date(2026, 1, 1), [], [])
        assert "Markdown" in sistema
        assert '```chart contendo JSON do Chart.js, ex.: {"type":"bar"' in sistema
        assert "```mermaid" in sistema

    def test_sistema_sem_cadastros(self):
        assert "Contas: nenhuma cadastrada" in montar_sistema_sync(date(2026, 1, 1), [], [])

    def test_historico_truncado_e_sanitizado(self):
        hist = [{"role": "user", "content": f"m{i}"} for i in range(20)]
        hist.append({"role": "system", "content": "injetado"})
        msgs = montar_mensagens_sync("ctx", hist, "pergunta")
        assert len(msgs) == MAX_HISTORICO + 2
        assert all(m["content"] != "injetado" for m in msgs)
        assert msgs[-1] == {"role": "user", "content": "pergunta"}

    def test_historico_sem_avisos_do_app(self):
        hist = [
            {"role": "assistant", "content": "Lista: 1, 2\n\n⚠️ Resposta cortada pelo limite"},
            {"role": "assistant", "content": "⚠️ Assistente indisponível: timeout"},
            {"role": "user", "content": "⚠️ do usuário fica"},
        ]
        msgs = montar_mensagens_sync("ctx", hist, "pergunta")
        assert msgs[1:3] == [
            {"role": "assistant", "content": "Lista: 1, 2"},
            {"role": "user", "content": "⚠️ do usuário fica"},
        ]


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

    async def test_enviar_registra_contexto(self, client, ollama_on, monkeypatch):
        from app.routers import chat

        registros = []
        monkeypatch.setattr(chat.logger, "debug", lambda *args: registros.append(args))
        monkeypatch.setattr(chat.chat_jobs, "iniciar_job", lambda mensagens: "job-teste")
        resposta = await client.post("/chat/enviar", json={"pergunta": "oi"})
        assert resposta.json() == {"id": "job-teste"}
        assert len(registros) == 1
        assert registros[0][0] == "Contexto carregado: %s"
        assert registros[0][1]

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

    async def test_enviar_com_tool_consulta_banco(self, client, ollama_on, monkeypatch):
        from app import database
        from app.models.conta import Conta
        from app.models.transacao import StatusTransacao, Transacao
        from tests.conftest import async_session_test

        async with async_session_test() as db:
            conta = Conta(nome="Nubank", saldo_inicial=0)
            db.add(conta)
            await db.flush()
            db.add(Transacao(conta_id=conta.id, descricao="UBER TRIP", valor_previsto=-42, valor_realizado=-42,
                             data_vencimento=date(2026, 11, 3), data_pagamento=date(2026, 11, 3),
                             status=StatusTransacao.EXECUTADA))
            await db.commit()
        monkeypatch.setattr(database, "async_session", async_session_test)

        corpos = []

        def handler(request: httpx.Request) -> httpx.Response:
            corpos.append(json.loads(request.content))
            if len(corpos) == 1:
                chamada = {"function": {"name": "consultar_transacoes", "arguments": {
                    "data_inicio": "2026-11-01", "data_fim": "2026-11-30", "descricao_regex": "uber"}}}
                linhas = [{"message": {"content": "", "tool_calls": [chamada]}, "done": True}]
            else:
                linhas = [{"message": {"content": "Você gastou R$ 42,00 com Uber."}, "done": True}]
            return httpx.Response(200, text="\n".join(json.dumps(d) for d in linhas))

        original = ollama._cliente
        monkeypatch.setattr(
            ollama, "_cliente", lambda transport=None, timeout=None: original(httpx.MockTransport(handler))
        )
        job = (await client.post("/chat/enviar", json={"pergunta": "quanto gastei com uber em novembro?"})).json()["id"]
        assert await self._resposta_final(client, job) == "Você gastou R$ 42,00 com Uber."
        assert "tools" in corpos[0] and "Contas: Nubank" in corpos[0]["messages"][0]["content"]
        resultado_tool = corpos[1]["messages"][-1]
        assert resultado_tool["role"] == "tool" and resultado_tool["tool_name"] == "consultar_transacoes"
        dados = json.loads(resultado_tool["content"])
        assert dados["quantidade"] == 1 and dados["despesas"] == 42.0
        assert dados["transacoes"][0]["descricao"] == "UBER TRIP"


# ── Dicas, memória manual, grupos por nome e natureza ──

from app.services.categorizacao_dicas import (  # noqa: E402
    chave_estabelecimento_sync,
    estabelecimento_sync,
    extrair_parcela_sync,
    montar_memoria_sync,
    pistas_sync,
    resolver_natureza_sync,
)

MORADIA = [
    {"id": 10, "nome": "Moradia", "tipo": "Despesa", "natureza": "Fixa"},
    {"id": 11, "nome": "Moradia", "tipo": "Despesa", "natureza": "Recorrente"},
    {"id": 12, "nome": "Moradia ", "tipo": "Despesa", "natureza": "Esporádica"},
]
CATS_NAT = MORADIA + [
    {"id": 20, "nome": "Alimentação", "tipo": "Despesa", "natureza": "Variável"},
    {"id": 21, "nome": "Saúde", "tipo": "Despesa", "natureza": "Variável"},
    {"id": 30, "nome": "Salário", "tipo": "Receita", "natureza": "Fixa"},
    {"id": 31, "nome": "Empréstimos", "tipo": "Receita", "natureza": "Esporádica"},
]


class TestDicas:
    @pytest.mark.parametrize("desc, esperado", [
        ("Cobasi 2/3", (2, 3)), ("VEROS HOSPITAL VETERIN 8/10", (8, 10)),
        ("Ifd*Tmj Alimentos", None), ("Algo 1/1", None), ("Algo 3/2", None),
    ])
    def test_parcela(self, desc, esperado):
        assert extrair_parcela_sync(desc) == esperado

    def test_chave_ignora_espacos_parcela_e_ids(self):
        assert chave_estabelecimento_sync("Dl *Uberrides") == chave_estabelecimento_sync("Dl*Uberrides") == "dl*uberrides"
        assert chave_estabelecimento_sync("Quintoandar 1/12") == chave_estabelecimento_sync("Quintoandar")
        assert chave_estabelecimento_sync("Dl*Spotify P4821") == "dl*spotify"
        assert chave_estabelecimento_sync("Ifd*G2 Smart Food Rest") == "ifd*smart food rest"

    def test_intermediador_e_pistas(self):
        assert estabelecimento_sync("Ifd*Tmj Alimentos 2/3") == ("ifd", "Tmj Alimentos")
        assert estabelecimento_sync("Uber Uber *Trip Help.U") is None
        pistas = pistas_sync("Ifd*Drogaria Sao Paulo")
        assert "iFood" in pistas[0] and "farmácia" in pistas[1]
        assert "aluguel" in pistas_sync("Quintoandar")[0]
        assert pistas_sync("IOF de volta de Hubspot Inc.") == ["tarifa, IOF ou juros bancários"]
        assert "Uber" in pistas_sync("Transferência enviada pelo Pix|UBER DO BRASIL")[1]

    def test_natureza(self):
        assert resolver_natureza_sync(MORADIA, parcelada=True)["id"] == 11
        assert resolver_natureza_sync(MORADIA, parcelada=False) is None  # Fixa x Esporádica: ambíguo
        assert resolver_natureza_sync(MORADIA, parcelada=False, naturezas_historico=["Fixa"])["id"] == 10
        assert resolver_natureza_sync(MORADIA[:2], parcelada=False)["id"] == 10

    def test_memoria_unanime_e_semelhantes(self):
        memoria = montar_memoria_sync([
            ("Quintoandar", 10, False), ("Quintoandar 1/12", 11, True),
            ("Transferência Recebida|Fulano", 30, False), ("Transferência Recebida|Fulano", 31, False),
            ("Ifd*Drogaria Sao Paulo", 21, False), ("Ifd*Tribo Gourmet", 20, False),
        ], CATS_NAT)
        assert {e.categoria["id"] for e in memoria.grupo_unanime("QUINTOANDAR 3/12", "Despesa")} == {10, 11}
        assert memoria.grupo_unanime("Transferência Recebida|Fulano", "Receita") == []  # conflito
        assert memoria.grupo_unanime("Quintoandar", "Receita") == []
        # Nada parecido por texto: usa exemplos do mesmo intermediador, um por categoria
        assert {e.categoria["nome"] for e in memoria.semelhantes("Ifd*Notte", "Despesa")} == {"Saúde", "Alimentação"}


class TestClassificadorGruposEMemoria:
    async def test_nomes_repetidos_viram_uma_opcao_e_parcela_define_recorrente(self, ollama_on):
        chamadas = []
        c = ClassificadorLLM(CATS_NAT, transport=_transport("c10", 0.8, chamadas=chamadas))
        r = await c.classificar("Quintoandar 2/12", -500)
        assert (r.categoria["id"], r.confianca, r.origem) == (11, 0.8, "ia")
        criterios = chamadas[0]["questions"]["bloco_0"]["criteria"]
        assert list(criterios.values()).count("Moradia") == 1 and "c11" not in criterios
        estado = chamadas[0]["state"]
        assert estado["parcelamento"] == "parcela 2 de 12" and "aluguel" in estado["pistas"]
        assert len(chamadas) == 1

    async def test_natureza_ambigua_pergunta_a_ia_sem_recorrente(self, ollama_on):
        chamadas = []

        def decisor(perguntas):
            if "natureza" in perguntas:
                return {"natureza": _resposta("c12", 0.7)}
            return {n: _resposta("c10", 0.9) for n in perguntas}

        c = ClassificadorLLM(CATS_NAT, transport=_transport(chamadas=chamadas, decisor=decisor))
        r = await c.classificar("Conserto portao", -300)
        assert (r.categoria["id"], r.confianca) == (12, 0.9)
        assert set(chamadas[1]["questions"]["natureza"]["criteria"]) == {"c10", "c12"}

    async def test_memoria_manual_dispensa_ia(self, ollama_on):
        chamadas = []
        memoria = montar_memoria_sync([("Quintoandar", 10, False)], CATS_NAT)
        c = ClassificadorLLM(CATS_NAT, transport=_transport(chamadas=chamadas), memoria=memoria)
        r = await c.classificar("QUINTOANDAR", -6000)
        assert (r.categoria["id"], r.confianca, r.origem) == (10, 1.0, "historico")
        assert (await c.classificar("Quintoandar 1/12", -500)).categoria["id"] == 11
        assert chamadas == []

    async def test_conflito_na_memoria_vai_para_ia_com_exemplos(self, ollama_on):
        chamadas = []
        memoria = montar_memoria_sync(
            [("Transferência Recebida|Fulano", 30, False), ("Transferência Recebida|Fulano", 31, False)], CATS_NAT)
        c = ClassificadorLLM(CATS_NAT, transport=_transport("c30", 0.9, chamadas=chamadas), memoria=memoria)
        assert (await c.classificar("Transferência Recebida|Fulano", 100)).categoria["id"] == 30
        exemplos = chamadas[0]["state"]["exemplos_do_usuario"]
        assert "→ Salário" in exemplos and "→ Empréstimos" in exemplos


class TestCategorizarComMemoriaEReclassificacao:
    async def _dados(self, db):
        from app.models.categoria import Categoria, NaturezaCategoria, TipoCategoria
        from app.models.conta import Conta, GrupoConta, TipoConta
        from app.models.transacao import StatusTransacao, Transacao

        grupo = GrupoConta(nome="Nubank")
        db.add(grupo)
        await db.flush()
        cartao = Conta(nome="Cartão", saldo_inicial=0, grupo_id=grupo.id, tipo=TipoConta.CARTAO)
        pets = Categoria(nome="Pets", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.VARIAVEL)
        pets_rec = Categoria(nome="Pets", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.RECORRENTE)
        lazer = Categoria(nome="Lazer", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.ESPORADICA)
        db.add_all([cartao, pets, pets_rec, lazer])
        await db.flush()

        def t(desc, **kw):
            return Transacao(conta_id=cartao.id, descricao=desc, valor_previsto=-50,
                             data_vencimento=date(2026, 1, 10), status=StatusTransacao.EXECUTADA, **kw)

        manual = t("Cobasi", categoria_id=pets.id)
        ia_errada = t("Cobasi 2/3", categoria_id=lazer.id, categoria_confianca=0.45)
        ia_sem_base = t("Loja X", categoria_id=lazer.id, categoria_confianca=0.61)
        pendente = t("Cinema Y", categoria_banco="Entertainment")
        db.add_all([manual, ia_errada, ia_sem_base, pendente])
        await db.flush()
        return {"pets": pets.id, "pets_rec": pets_rec.id, "lazer": lazer.id}, manual, ia_errada, ia_sem_base, pendente

    async def test_reclassifica_so_o_que_a_ia_fez_usando_manuais(self, db_session, ollama_on):
        ids, manual, ia_errada, ia_sem_base, pendente = await self._dados(db_session)
        chamadas = []
        itens = [(t, None) for t in (manual, ia_errada, ia_sem_base, pendente)]
        resumo = await categorizar_transacoes(
            db_session, itens, transport=_transport("nenhuma", chamadas=chamadas), sobrescrever_ia=True)

        assert (manual.categoria_id, manual.categoria_confianca) == (ids["pets"], None)
        # Memória manual "Cobasi" + parcela 2/3 → Pets Recorrente, sem IA
        assert (ia_errada.categoria_id, float(ia_errada.categoria_confianca)) == (ids["pets_rec"], 1.0)
        # IA não decidiu → categoria antiga da IA é removida
        assert (ia_sem_base.categoria_id, ia_sem_base.categoria_confianca) == (None, None)
        assert resumo["categorizadas"] == 1 and resumo["sem_categoria"] == 2
        estados = {c["state"]["descricao"]: c["state"] for c in chamadas}
        assert set(estados) == {"Loja X", "Cinema Y"}
        assert estados["Cinema Y"]["categoria_do_banco"] == "Entertainment"
        assert estados["Cinema Y"]["meio"] == "cartão de crédito"

    async def test_sem_sobrescrever_mantem_categorias_da_ia(self, db_session, ollama_on):
        ids, _, ia_errada, _, _ = await self._dados(db_session)
        await categorizar_transacoes(db_session, [(ia_errada, None)], transport=_transport("nenhuma"))
        assert ia_errada.categoria_id == ids["lazer"]
