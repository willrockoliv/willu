"""Testes das tools do chat financeiro e do loop de tool calling (Ollama mockado)."""

import json
from datetime import date

import httpx
import pytest

from app.config import get_settings
from app.services import chat_financeiro, chat_tools, ollama
from app.services.chat_tools import (
    MAX_LINHAS,
    consultar_transacoes_sync,
    filtros_sync,
    listar_contas_sync,
    periodo_sync,
    resumo_mensal_sync,
    resumo_por_categoria_sync,
)

CONTAS = ["Nubank › Conta corrente", "Nubank › Cartão de crédito", "Itaú"]
CATEGORIAS = ["Alimentação", "Transporte", "Salário"]
INICIO, FIM = date(2026, 11, 1), date(2026, 11, 30)


def _t(dia, descricao, valor, conta="Itaú", categoria=None, status="Executada", transferencia=False,
       descricao_banco=None, mes=11, natureza=None):
    return {"data": date(2026, mes, dia), "descricao": descricao, "descricao_banco": descricao_banco,
            "conta": conta, "categoria": categoria, "natureza": natureza, "valor": valor, "status": status,
            "transferencia": transferencia}


TRANSACOES = [
    _t(2, "Salário", 5000, categoria="Salário", natureza="Fixa"),
    _t(3, "UBER *TRIP", -30, conta="Nubank › Cartão de crédito", categoria="Transporte", natureza="Variável"),
    _t(5, "PAG*MERCADOXYZ", -200, categoria="Alimentação", descricao_banco="SUPERMERCADO BOM PRECO",
       natureza="Variável"),
    _t(8, "99 POP", -20, conta="Nubank › Cartão de crédito", categoria="Transporte", natureza="Variável"),
    _t(10, "Pagamento fatura", -500, conta="Nubank › Conta corrente", transferencia=True),
    _t(25, "Aluguel", -1500, status="Projetada"),
    _t(28, "PIX desconhecido", -10),
    _t(3, "Fora do período", -999, mes=10),
]


def _filtros(**args):
    return filtros_sync(args, CONTAS, CATEGORIAS)


class TestPeriodo:
    def test_valido(self):
        assert periodo_sync({"data_inicio": "2026-11-01", "data_fim": "2026-11-30"}) == (INICIO, FIM)

    @pytest.mark.parametrize("args, trecho", [
        ({"data_fim": "2026-11-30"}, "obrigatório ausente: data_inicio"),
        ({"data_inicio": "2026-11-01"}, "obrigatório ausente: data_fim"),
        ({"data_inicio": "01/11/2026", "data_fim": "2026-11-30"}, "AAAA-MM-DD"),
        ({"data_inicio": "2026-12-01", "data_fim": "2026-11-30"}, "anterior ou igual"),
        ({"data_inicio": "2020-01-01", "data_fim": "2026-11-30"}, "2 anos"),
    ])
    def test_invalido(self, args, trecho):
        with pytest.raises(ValueError, match=trecho):
            periodo_sync(args)


class TestFiltros:
    def test_conta_por_trecho_sem_acento(self):
        assert _filtros(conta="nubank")["contas"] == {CONTAS[0], CONTAS[1]}
        assert _filtros(conta="itau")["contas"] == {"Itaú"}

    def test_nome_exato_tem_prioridade(self):
        assert _filtros(conta="Nubank › Conta corrente")["contas"] == {CONTAS[0]}

    def test_conta_inexistente_lista_opcoes(self):
        with pytest.raises(ValueError, match="Conta 'Bradesco' não encontrada. Opções: Nubank"):
            _filtros(conta="Bradesco")

    def test_categoria(self):
        assert _filtros(categoria="alimentacao")["categorias"] == {"Alimentação"}
        assert _filtros(categoria="Sem categoria")["categorias"] == {None}
        with pytest.raises(ValueError, match="Categoria 'Lazer'"):
            _filtros(categoria="Lazer")

    @pytest.mark.parametrize("regex, trecho", [
        ("[abc", "inválida"),
        ("a" * 101, "no máximo"),
        ("(a+)+$", "aninhados"),
        ("(\\w*)*x", "aninhados"),
    ])
    def test_regex_rejeitada(self, regex, trecho):
        with pytest.raises(ValueError, match=trecho):
            _filtros(descricao_regex=regex)

    def test_status(self):
        assert _filtros(status="executada")["status"] == "Executada"
        with pytest.raises(ValueError, match="status deve ser"):
            _filtros(status="paga")

    @pytest.mark.parametrize("valor, esperado", [(True, True), ("true", True), (False, False), (None, False)])
    def test_incluir_transferencias(self, valor, esperado):
        assert _filtros(incluir_transferencias=valor)["transferencias"] is esperado

    def test_vazios_sao_ignorados(self):
        assert _filtros(conta="", categoria=" ", descricao_regex=None) == {"transferencias": False}


class TestConsultarTransacoes:
    def test_somente_periodo_exclui_transferencias(self):
        r = consultar_transacoes_sync(TRANSACOES, INICIO, FIM, _filtros())
        descricoes = [t["descricao"] for t in r["transacoes"]]
        assert "Pagamento fatura" not in descricoes and "Fora do período" not in descricoes
        assert r["quantidade"] == 6
        assert (r["receitas"], r["despesas"], r["saldo"]) == (5000, 1760, 3240)
        assert r["periodo"] == {"inicio": "2026-11-01", "fim": "2026-11-30"}
        assert "aviso" not in r

    def test_incluir_transferencias(self):
        r = consultar_transacoes_sync(TRANSACOES, INICIO, FIM, _filtros(incluir_transferencias=True))
        fatura = next(t for t in r["transacoes"] if t["descricao"] == "Pagamento fatura")
        assert fatura["transferencia"] is True and r["quantidade"] == 7

    def test_regex_na_descricao_e_na_descricao_do_banco(self):
        r = consultar_transacoes_sync(TRANSACOES, INICIO, FIM, _filtros(descricao_regex="uber|^99"))
        assert [t["descricao"] for t in r["transacoes"]] == ["UBER *TRIP", "99 POP"]
        r = consultar_transacoes_sync(TRANSACOES, INICIO, FIM, _filtros(descricao_regex="supermercado"))
        assert [t["descricao"] for t in r["transacoes"]] == ["PAG*MERCADOXYZ"]

    def test_filtros_combinados(self):
        r = consultar_transacoes_sync(
            TRANSACOES, INICIO, FIM, _filtros(conta="nubank", categoria="Transporte", descricao_regex="pop")
        )
        assert [t["descricao"] for t in r["transacoes"]] == ["99 POP"] and r["despesas"] == 20

    def test_sem_categoria_e_status(self):
        r = consultar_transacoes_sync(TRANSACOES, INICIO, FIM, _filtros(categoria="Sem categoria"))
        assert {t["descricao"] for t in r["transacoes"]} == {"Aluguel", "PIX desconhecido"}
        assert r["transacoes"][0]["categoria"] == "Sem categoria"
        r = consultar_transacoes_sync(TRANSACOES, INICIO, FIM, _filtros(status="Projetada"))
        assert [t["descricao"] for t in r["transacoes"]] == ["Aluguel"]

    def test_ordem_por_valor(self):
        r = consultar_transacoes_sync(TRANSACOES, INICIO, FIM, _filtros(), ordem="valor")
        assert [t["descricao"] for t in r["transacoes"][:2]] == ["Salário", "Aluguel"]

    def test_truncado_mantem_totais_de_todas(self):
        muitas = [_t(1 + i % 28, f"Compra {i}", -1) for i in range(MAX_LINHAS + 10)]
        r = consultar_transacoes_sync(muitas, INICIO, FIM, _filtros())
        assert len(r["transacoes"]) == MAX_LINHAS
        assert r["quantidade"] == MAX_LINHAS + 10 and r["despesas"] == MAX_LINHAS + 10
        assert f"Mostrando {MAX_LINHAS} de {MAX_LINHAS + 10}" in r["aviso"]


class TestResumos:
    def test_por_categoria_e_natureza_com_media_mensal(self):
        r = resumo_por_categoria_sync(TRANSACOES, date(2026, 10, 1), FIM, _filtros(incluir_transferencias=True))
        assert r["meses_no_periodo"] == 2 and r["despesas"] == 2759
        assert r["despesas_por_categoria"][0] == {
            "categoria": "Sem categoria", "natureza": None, "total": 2509, "media_mensal": 1254.5,
            "percentual": 90.9, "quantidade": 3,
        }
        assert {"categoria": "Transporte", "natureza": "Variável", "total": 50, "media_mensal": 25,
                "percentual": 1.8, "quantidade": 2} in r["despesas_por_categoria"]
        assert r["despesas_por_natureza"][1] == {
            "natureza": "Variável", "total": 250, "media_mensal": 125, "percentual": 9.1, "quantidade": 3,
        }
        assert r["receitas_por_natureza"] == [
            {"natureza": "Fixa", "total": 5000, "media_mensal": 2500, "percentual": 100.0, "quantidade": 1}
        ]

    def test_mensal_inclui_meses_vazios(self):
        r = resumo_mensal_sync(TRANSACOES, date(2026, 9, 15), FIM, _filtros(status="Executada"))
        assert [m["mes"] for m in r["meses"]] == ["2026-09", "2026-10", "2026-11"]
        assert r["meses"][0] == {"mes": "2026-09", "quantidade": 0, "receitas": 0, "despesas": 0, "saldo": 0}
        assert r["meses"][1]["despesas"] == 999
        assert r["meses"][2] == {"mes": "2026-11", "quantidade": 5, "receitas": 5000, "despesas": 260, "saldo": 4740}
        assert r["total"]["despesas"] == 1259

    def test_listar_contas(self):
        r = listar_contas_sync(
            [{"nome": "Itaú", "saldo_inicial": 1050, "executado": -50},
             {"nome": "Nubank", "saldo_inicial": None, "executado": None}],
            [{"nome": "Nubank › Cartão", "fatura": 350, "vencimento": date(2026, 12, 20),
              "limite": 2000, "limite_disponivel": 1650}],
        )
        assert r["contas_correntes"] == [{"conta": "Itaú", "saldo": 1000}, {"conta": "Nubank", "saldo": 0}]
        assert r["saldo_total"] == 1000
        assert r["cartoes_de_credito"][0]["fatura_em_aberto"] == 350
        assert r["cartoes_de_credito"][0]["vencimento"] == "2026-12-20"


# ── Execução no banco e loop de tool calling ──


async def _seed(db):
    from app.models.categoria import Categoria, NaturezaCategoria, TipoCategoria
    from app.models.conta import Conta
    from app.models.transacao import StatusTransacao, Transacao

    conta = Conta(nome="Itaú", saldo_inicial=1000)
    cat = Categoria(nome="Transporte", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.VARIAVEL)
    db.add_all([conta, cat])
    await db.flush()
    base = {"conta_id": conta.id, "status": StatusTransacao.EXECUTADA}
    db.add_all([
        Transacao(**base, descricao="UBER", categoria_id=cat.id, valor_previsto=-30, valor_realizado=-30,
                  data_vencimento=date(2026, 11, 3), data_pagamento=date(2026, 11, 3)),
        # Competência pela data de pagamento (vencimento fora do período)
        Transacao(**base, descricao="99 POP", categoria_id=cat.id, valor_previsto=-20, valor_realizado=-20,
                  data_vencimento=date(2026, 10, 30), data_pagamento=date(2026, 11, 1)),
        Transacao(conta_id=conta.id, descricao="Aluguel", valor_previsto=-1500,
                  data_vencimento=date(2026, 12, 5), status=StatusTransacao.PROJETADA),
    ])
    await db.flush()


class TestExecutar:
    async def test_consultar_transacoes(self, db_session):
        await _seed(db_session)
        r = json.loads(await chat_tools.executar(db_session, "consultar_transacoes", {
            "data_inicio": "2026-11-01", "data_fim": "2026-11-30", "categoria": "transporte",
        }, date(2026, 12, 14)))
        assert r["quantidade"] == 2 and r["despesas"] == 50
        assert {t["conta"] for t in r["transacoes"]} == {"Itaú"}

    async def test_argumentos_em_string_json(self, db_session):
        await _seed(db_session)
        args = json.dumps({"data_inicio": "2026-12-01", "data_fim": "2026-12-31", "status": "Projetada"})
        r = json.loads(await chat_tools.executar(db_session, "resumo_mensal", args, date(2026, 12, 14)))
        assert r["meses"] == [{"mes": "2026-12", "quantidade": 1, "receitas": 0, "despesas": 1500, "saldo": -1500}]

    async def test_listar_contas_e_categorias(self, db_session):
        await _seed(db_session)
        r = json.loads(await chat_tools.executar(db_session, "listar_contas", {}, date(2026, 12, 14)))
        assert r["contas_correntes"][0]["saldo"] == 950
        r = json.loads(await chat_tools.executar(db_session, "listar_categorias", {}, date(2026, 12, 14)))
        assert r["categorias"] == [{"nome": "Transporte", "tipo": "Despesa", "natureza": "Variável"}]

    @pytest.mark.parametrize("nome, args, trecho", [
        ("apagar_tudo", {}, "Ferramenta desconhecida"),
        ("consultar_transacoes", "nao-json", "objeto JSON"),
        ("consultar_transacoes", {"data_inicio": "2026-11-01"}, "data_fim"),
        ("consultar_transacoes", {"data_inicio": "2026-11-01", "data_fim": "2026-11-30", "conta": "Inter"}, "Opções: Itaú"),
    ])
    async def test_erros_voltam_ao_modelo(self, db_session, nome, args, trecho):
        await _seed(db_session)
        r = json.loads(await chat_tools.executar(db_session, nome, args, date(2026, 12, 14)))
        assert trecho in r["erro"]


@pytest.fixture
def ollama_mock(monkeypatch):
    """Ollama habilitado respondendo com `respostas[i]` (lista de chunks) na i-ésima chamada."""
    monkeypatch.setattr(get_settings(), "OLLAMA_ENABLED", True)
    corpos: list[dict] = []
    respostas: list[list[dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        corpos.append(json.loads(request.content))
        chunks = respostas[min(len(corpos), len(respostas)) - 1]
        return httpx.Response(200, text="\n".join(json.dumps(c) for c in chunks))

    original = ollama._cliente
    monkeypatch.setattr(ollama, "_cliente", lambda transport=None, timeout=None: original(httpx.MockTransport(handler)))
    return corpos, respostas


def _chamada(nome, **args):
    return {"message": {"content": "", "tool_calls": [{"function": {"name": nome, "arguments": args}}]}, "done": True}


def _sessao(db):
    class _Ctx:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *exc):
            return False

    return lambda: _Ctx()


class TestResponder:
    async def _eventos(self, db, mensagens=None):
        return [e async for e in chat_financeiro.responder(
            mensagens or [{"role": "user", "content": "oi"}], date(2026, 12, 14), _sessao(db)
        )]

    async def test_executa_tool_e_responde(self, db_session, ollama_mock):
        corpos, respostas = ollama_mock
        await _seed(db_session)
        respostas += [
            [{"message": {"content": "", "thinking": "preciso consultar"}, "done": False},
             _chamada("consultar_transacoes", data_inicio="2026-11-01", data_fim="2026-11-30")],
            [{"message": {"content": "Gastou R$ 50,00."}, "done": True}],
        ]
        eventos = await self._eventos(db_session)
        assert ("status", "Consultando transações (2026-11-01 a 2026-11-30)…") in eventos
        assert "".join(v for t, v in eventos if t == "texto") == "Gastou R$ 50,00."
        assert corpos[0]["tools"] == chat_tools.TOOLS
        assert corpos[0]["options"]["num_ctx"] == get_settings().OLLAMA_CHAT_NUM_CTX
        assistente, tool = corpos[1]["messages"][-2:]
        assert assistente["role"] == "assistant" and assistente["tool_calls"][0]["function"]["name"] == "consultar_transacoes"
        assert tool["role"] == "tool" and json.loads(tool["content"])["despesas"] == 50

    async def test_ultima_rodada_sem_tools_forca_resposta(self, db_session, ollama_mock):
        corpos, respostas = ollama_mock
        respostas += [_chamada("listar_categorias")] * (chat_financeiro.MAX_ITERACOES - 1)
        respostas += [[{"message": {"content": "Fim."}, "done": True}]]
        respostas[:] = [r if isinstance(r, list) else [r] for r in respostas]
        eventos = await self._eventos(db_session)
        assert len(corpos) == chat_financeiro.MAX_ITERACOES
        assert all("tools" in c for c in corpos[:-1]) and "tools" not in corpos[-1]
        assert "".join(v for t, v in eventos if t == "texto") == "Fim."

    async def test_erro_do_ollama_no_stream(self, db_session, ollama_mock):
        _, respostas = ollama_mock
        respostas.append([{"error": "model does not support tools"}])
        with pytest.raises(ollama.OllamaIndisponivel, match="does not support tools"):
            await self._eventos(db_session)

    async def test_tool_call_escrita_em_xml_e_executada_sem_aparecer(self, db_session, ollama_mock):
        corpos, respostas = ollama_mock
        await _seed(db_session)
        xml = '<?xml version="1.0"?>\n<resumo_mensal data_inicio="2026-11-01" data_fim="2026-11-30"/>'
        respostas += [
            [{"message": {"content": xml[:10]}, "done": False}, {"message": {"content": xml[10:]}, "done": True}],
            [{"message": {"content": "Em novembro você gastou R$ 50,00."}, "done": True}],
        ]
        eventos = await self._eventos(db_session)
        assert "".join(v for t, v in eventos if t == "texto") == "Em novembro você gastou R$ 50,00."
        tool = corpos[1]["messages"][-1]
        assert tool["tool_name"] == "resumo_mensal" and json.loads(tool["content"])["total"]["despesas"] == 50

    async def test_texto_com_marcacao_sem_tool_e_exibido(self, db_session, ollama_mock):
        _, respostas = ollama_mock
        respostas.append([{"message": {"content": "`R$ 10` foi o total."}, "done": True}])
        eventos = await self._eventos(db_session)
        assert "".join(v for t, v in eventos if t == "texto") == "`R$ 10` foi o total."

    async def test_resposta_cortada_avisa(self, db_session, ollama_mock):
        _, respostas = ollama_mock
        respostas.append([{"message": {"content": "Lista: 1, 2"}, "done": True, "done_reason": "length"}])
        texto = "".join(v for t, v in await self._eventos(db_session) if t == "texto")
        assert texto == "Lista: 1, 2" + chat_financeiro.AVISO_CORTADA


class TestChamadasNoTexto:
    def test_xml_com_atributos_e_filhos(self):
        texto = ('<consultar_transacoes data_inicio="2026-11-01" data_fim="2026-11-30">'
                 "<descricao_regex>uber</descricao_regex></consultar_transacoes>")
        assert chat_tools.chamadas_no_texto_sync(texto) == [{"function": {"name": "consultar_transacoes", "arguments": {
            "data_inicio": "2026-11-01", "data_fim": "2026-11-30", "descricao_regex": "uber"}}}]

    def test_json_em_bloco_de_codigo(self):
        texto = '```json\n{"name": "listar_contas", "arguments": {}}\n```'
        assert chat_tools.chamadas_no_texto_sync(texto) == [{"function": {"name": "listar_contas", "arguments": {}}}]

    @pytest.mark.parametrize("texto", [
        "Você gastou R$ 10.", '{"function": "get_expense", "arguments": {}}', "<apagar_tudo/>", "{quebrado",
    ])
    def test_sem_chamada_conhecida(self, texto):
        assert chat_tools.chamadas_no_texto_sync(texto) == []


class TestJobs:
    # Síncrono: patchar time.monotonic com um event loop rodando afetaria o asyncio
    def test_ttl_conta_a_partir_da_conclusao(self, monkeypatch):
        from app.services import chat_jobs

        agora = [1000.0]
        monkeypatch.setattr(chat_jobs.time, "monotonic", lambda: agora[0])
        monkeypatch.setattr(chat_jobs, "_jobs", {})
        andamento = chat_jobs.Job()
        chat_jobs._jobs["andamento"] = andamento
        pronto = chat_jobs.criar_job_pronto("ok")
        agora[0] += chat_jobs.TTL_SEGUNDOS + 1
        chat_jobs._limpar_antigos()
        assert "andamento" in chat_jobs._jobs and pronto not in chat_jobs._jobs
        assert chat_jobs.consultar("andamento")["status"] == ""
