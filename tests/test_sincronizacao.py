"""Sincronização periódica Pluggy + categorização por IA (Pluggy e Ollama mockados via httpx.MockTransport)."""

import asyncio
import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.categoria import Categoria, NaturezaCategoria, TipoCategoria
from app.models.config_sync import ConfigSync
from app.models.conta import Conta
from app.models.transacao import StatusTransacao, Transacao
from app.services import agendador, pluggy
from app.services.agendador import (
    ConfigInvalida,
    calcular_proxima_execucao_sync,
    parse_horarios_sync,
)
from tests.conftest import async_session_test

UTC = timezone.utc
CONTA_A = "00000000-0000-4000-8000-00000000000a"
CONTA_B = "00000000-0000-4000-8000-00000000000b"
ITEM = "00000000-0000-4000-8000-000000000002"


@pytest.fixture(autouse=True)
def _estado_agendador(monkeypatch):
    monkeypatch.setattr(agendador, "_rodando", None)
    monkeypatch.setattr(agendador, "progresso_categorizacao", None)
    monkeypatch.setattr(agendador, "_cancelar_categorizacao", False)
    monkeypatch.setattr(agendador, "ultima_categorizacao", None)


@pytest.fixture
def pluggy_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")


@pytest.fixture
def pluggy_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "")
    monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "")


@pytest.fixture
def ollama_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "OLLAMA_ENABLED", True)


class TestErroPluggy:
    def _status(self, status, **kwargs):
        request = httpx.Request("POST", "https://api.pluggy.ai/auth?x=1")
        return httpx.HTTPStatusError("erro", request=request, response=httpx.Response(status, request=request, **kwargs))

    def test_status_com_mensagem_da_pluggy(self):
        exc = self._status(401, json={"message": "Invalid credentials", "code": 401})
        assert str(pluggy._erro_pluggy(exc)) == "Pluggy respondeu HTTP 401 em /auth: Invalid credentials"

    def test_status_sem_json(self):
        assert str(pluggy._erro_pluggy(self._status(502, text="<html>"))) == "Pluggy respondeu HTTP 502 em /auth"

    def test_falha_de_rede_e_resposta_invalida(self):
        rede = pluggy._erro_pluggy(httpx.ConnectError("Name or service not known"))
        assert str(rede) == "Falha de comunicação com a Pluggy (ConnectError: Name or service not known)"
        assert str(pluggy._erro_pluggy(KeyError("apiKey"))) == "Resposta inesperada da Pluggy (KeyError: 'apiKey')"


def _txn(tid, account, amount, dia, status="POSTED", categoria=None, descricao=None):
    dados = {
        "id": tid, "accountId": account, "description": descricao or tid, "amount": amount,
        "date": dia.isoformat() + "T12:00:00Z", "currencyCode": "BRL", "status": status,
        "type": "DEBIT" if amount < 0 else "CREDIT",
    }
    if categoria:
        dados["category"] = categoria
    return dados


def _mock_http(monkeypatch, transacoes: dict, saldos: dict, escolha=None, falhar=(), requisicoes=None):
    """Um único MockTransport para Pluggy (api.pluggy.ai) e Ollama (/v1/systemone)."""

    def responder(request: httpx.Request) -> httpx.Response:
        if requisicoes is not None:
            requisicoes.append(request)
        caminho = request.url.path
        if caminho == "/v1/systemone":
            corpo = json.loads(request.content)
            nome = next(iter(corpo["questions"]))
            alvo = escolha(corpo) if callable(escolha) else escolha
            return httpx.Response(200, json={"answers": {nome: {
                "type": "choice", "choice": alvo, "probabilities": {alvo: 0.9}, "confidence": 0.9}}})
        if caminho == "/auth":
            return httpx.Response(200, json={"apiKey": "test-api-key"})
        if caminho == f"/items/{ITEM}":
            return httpx.Response(200, json={"status": "UPDATED", "executionStatus": "SUCCESS",
                                              "lastUpdatedAt": "2026-01-01T00:00:00Z", "connector": {"name": "Banco"}})
        if caminho == "/accounts":
            return httpx.Response(200, json={"totalPages": 1, "results": [
                {"id": a, "name": a, "type": "BANK", "currencyCode": "BRL", "balance": v} for a, v in saldos.items()
            ]})
        if caminho.startswith("/accounts/"):
            account = caminho.rsplit("/", 1)[1]
            if account in falhar:
                return httpx.Response(500)
            return httpx.Response(200, json={"id": account, "itemId": ITEM, "type": "BANK", "currencyCode": "BRL",
                                              "balance": saldos[account], "updatedAt": "2026-01-01T00:00:00Z"})
        assert caminho == "/v2/transactions"
        account = request.url.params["accountId"]
        return httpx.Response(200, json={"results": transacoes.get(account, []), "next": None})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        pluggy.httpx, "AsyncClient",
        lambda **kw: real(**{**kw, "transport": kw.get("transport") or httpx.MockTransport(responder)}),
    )


async def _cenario():
    hoje = date.today()
    async with async_session_test() as db:
        moradia = Categoria(nome="Moradia", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.FIXA)
        transporte = Categoria(nome="Transporte", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.VARIAVEL)
        conta = Conta(nome="Banco A", saldo_inicial=0, pluggy_account_id=CONTA_A,
                      pluggy_importacao_data=hoje - timedelta(days=5), pluggy_historico_inicio=hoje - timedelta(days=30))
        sem_import = Conta(nome="Banco B", saldo_inicial=0, pluggy_account_id=CONTA_B)
        db.add_all([moradia, transporte, conta, sem_import])
        await db.flush()
        db.add_all([
            Transacao(conta_id=conta.id, descricao="Antiga", valor_previsto=-100, valor_realizado=-100,
                      data_vencimento=hoje - timedelta(days=6), data_pagamento=hoje - timedelta(days=6),
                      status=StatusTransacao.EXECUTADA, pluggy_transaction_id="txn-old"),
            Transacao(conta_id=conta.id, descricao="Aluguel", valor_previsto=-1000, categoria_id=moradia.id,
                      data_vencimento=hoje - timedelta(days=2), status=StatusTransacao.PROJETADA),
        ])
        await db.commit()
        return conta.id, sem_import.id, moradia.id, transporte.id


class TestHorarios:
    def test_parse_ordena_e_remove_repetidos(self):
        assert parse_horarios_sync("19:00, 7:00;07:00") == [time(7), time(19)]

    @pytest.mark.parametrize("texto", ["", " , ", "25:00", "7h", "07:5", "ab:cd"])
    def test_parse_invalido(self, texto):
        with pytest.raises(ConfigInvalida):
            parse_horarios_sync(texto)

    @pytest.mark.parametrize("agora, esperado", [
        # 06:00 BRT → 07:00 BRT do mesmo dia (10:00 UTC)
        (datetime(2026, 1, 10, 9, 0, tzinfo=UTC), datetime(2026, 1, 10, 10, 0, tzinfo=UTC)),
        # exatamente 07:00 BRT → dia seguinte
        (datetime(2026, 1, 10, 10, 0, tzinfo=UTC), datetime(2026, 1, 11, 10, 0, tzinfo=UTC)),
        # 23:30 BRT do dia 10 (já 02:30 UTC do dia 11) → 07:00 BRT do dia 11
        (datetime(2026, 1, 11, 2, 30, tzinfo=UTC), datetime(2026, 1, 11, 10, 0, tzinfo=UTC)),
    ])
    def test_proxima_padrao_7h_brt(self, agora, esperado):
        assert calcular_proxima_execucao_sync(True, "horarios", "07:00", 24, agora) == esperado

    def test_proxima_com_varios_horarios(self):
        agora = datetime(2026, 1, 10, 11, 0, tzinfo=UTC)  # 08:00 BRT
        assert calcular_proxima_execucao_sync(True, "horarios", "07:00, 19:00", 24, agora) == datetime(2026, 1, 10, 22, 0, tzinfo=UTC)

    def test_proxima_intervalo(self):
        agora = datetime(2026, 1, 10, 3, 0, tzinfo=UTC)
        ultima = datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
        assert calcular_proxima_execucao_sync(True, "intervalo", "07:00", 6, agora, ultima) == datetime(2026, 1, 10, 6, 0, tzinfo=UTC)
        assert calcular_proxima_execucao_sync(True, "intervalo", "07:00", 6, agora) == agora + timedelta(hours=6)
        # atrasada (servidor ficou fora do ar) → roda já
        assert calcular_proxima_execucao_sync(True, "intervalo", "07:00", 1, agora, ultima) == agora

    def test_inativa(self):
        assert calcular_proxima_execucao_sync(False, "horarios", "07:00", 24, datetime.now(UTC)) is None


class TestSincronizacaoPluggy:
    @pytest.mark.parametrize("tipo,valor_esperado", [("despesa", Decimal("50.00")), ("receita", Decimal("-50.00"))])
    async def test_regra_aplicada_ao_criar_transacao_manual(self, client, tipo, valor_esperado):
        hoje = date.today()
        async with async_session_test() as db:
            origem = Conta(nome="Origem", saldo_inicial=0)
            destino = Conta(nome="Compartilhada", saldo_inicial=0)
            db.add_all([origem, destino])
            await db.flush()
            origem_id, destino_id = origem.id, destino.id
            await db.commit()
        await client.post("/transacoes/regras-transferencia", data={
            "descricao": "Depósito compartilhado", "origem_id": origem_id, "destino_id": destino_id,
        })
        resposta = await client.post("/transacoes/", data={
            "conta_id": origem_id, "descricao": "depósito compartilhado", "tipo_valor": tipo,
            "valor_previsto": "50", "data_vencimento": hoje.isoformat(),
            "data_pagamento": hoje.isoformat(), "status": "Executada",
        })
        assert resposta.status_code == 200
        async with async_session_test() as db:
            origem_transacao = (await db.execute(select(Transacao).where(Transacao.conta_id == origem_id))).scalar_one()
            par = (await db.execute(select(Transacao).where(Transacao.conta_id == destino_id))).scalar_one()
            assert par.valor_realizado == valor_esperado
            assert par.transferencia and origem_transacao.transferencia

    async def test_regra_aplicada_ao_salvar_transacao_manual_existente(self, client):
        hoje = date.today()
        async with async_session_test() as db:
            origem = Conta(nome="Origem", saldo_inicial=0)
            destino = Conta(nome="Compartilhada", saldo_inicial=0)
            db.add_all([origem, destino])
            await db.flush()
            transacao = Transacao(conta_id=origem.id, descricao="Envio", valor_previsto=-50,
                                  valor_realizado=-50, data_vencimento=hoje, data_pagamento=hoje,
                                  status=StatusTransacao.EXECUTADA)
            db.add(transacao)
            await db.flush()
            origem_id, destino_id, transacao_id = origem.id, destino.id, transacao.id
            await db.commit()
        await client.post("/transacoes/regras-transferencia", data={
            "descricao": "Envio", "origem_id": origem_id, "destino_id": destino_id,
        })
        for _ in range(2):
            assert (await client.put(f"/transacoes/{transacao_id}", data={"descricao": "Envio"})).status_code == 200
        async with async_session_test() as db:
            pares = (await db.execute(select(Transacao).where(Transacao.conta_id == destino_id))).scalars().all()
            assert len(pares) == 1 and pares[0].valor_realizado == Decimal("50.00")

    async def test_regra_transferencia_aplica_historico_sem_duplicar(self, client):
        hoje = date.today()
        async with async_session_test() as db:
            origem = Conta(nome="Origem", saldo_inicial=0)
            destino = Conta(nome="Compartilhada", saldo_inicial=0)
            db.add_all([origem, destino])
            await db.flush()
            db.add_all([
                Transacao(conta_id=origem.id, descricao="Depósito", descricao_banco="Saldo compartilhado",
                          valor_previsto=valor, valor_realizado=valor, data_vencimento=hoje,
                          data_pagamento=hoje, status=StatusTransacao.EXECUTADA,
                          pluggy_transaction_id=f"compartilhado-{indice}")
                for indice, valor in enumerate((-100, 25))
            ])
            await db.commit()
            origem_id, destino_id = origem.id, destino.id

        dados = {"descricao": "Saldo compartilhado", "origem_id": origem_id, "destino_id": destino_id}
        resposta = await client.post("/transacoes/regras-transferencia", data=dados)
        assert resposta.status_code == 200
        async with async_session_test() as db:
            destino_transacoes = (await db.execute(select(Transacao).where(Transacao.conta_id == destino_id))).scalars().all()
            assert sorted(t.valor_realizado for t in destino_transacoes) == [Decimal("-25.00"), Decimal("100.00")]
            assert all(t.transferencia for t in destino_transacoes)

        await client.post("/transacoes/regras-transferencia", data=dados)
        async with async_session_test() as db:
            destino_transacoes = (await db.execute(select(Transacao).where(Transacao.conta_id == destino_id))).scalars().all()
            assert len(destino_transacoes) == 2

    async def test_regra_aplicada_na_sincronizacao_e_na_conciliacao(self, client, monkeypatch, pluggy_on):
        origem_id, _, _, _ = await _cenario()
        hoje = date.today()
        async with async_session_test() as db:
            destino = Conta(nome="Compartilhada", saldo_inicial=0)
            db.add(destino)
            await db.flush()
            destino_id = destino.id
            await db.commit()
        resposta = await client.post("/transacoes/regras-transferencia", data={
            "descricao": "PIX ALUGUEL", "origem_id": origem_id, "destino_id": destino_id,
        })
        assert resposta.status_code == 200 and "PIX ALUGUEL" in resposta.text
        _mock_http(monkeypatch, {CONTA_A: [
            _txn("conciliada", CONTA_A, -1000, hoje - timedelta(days=1), descricao="PIX ALUGUEL"),
            _txn("credito", CONTA_A, 25, hoje, descricao="PIX ALUGUEL"),
            _txn("outra", CONTA_A, -10, hoje, descricao="PIX ALUGUEL outro"),
        ]}, {CONTA_A: 500})
        for _ in range(2):
            async with async_session_test() as db:
                await pluggy.sincronizar_conta(origem_id, db)
                await db.commit()
        async with async_session_test() as db:
            origens = (await db.execute(select(Transacao).where(Transacao.pluggy_transaction_id.in_(["conciliada", "credito"])))).scalars().all()
            destinos = (await db.execute(select(Transacao).where(Transacao.conta_id == destino_id))).scalars().all()
            assert sorted(t.valor_realizado for t in destinos) == [Decimal("-25.00"), Decimal("1000.00")]
            assert all(t.transferencia and t.categoria_id is None for t in origens + destinos)
            assert (await db.get(Conta, origem_id)).saldo_inicial == Decimal("1585.00")

    async def test_regra_aplicada_na_primeira_importacao(self, client, monkeypatch, pluggy_on):
        hoje = date.today()
        async with async_session_test() as db:
            origem = Conta(nome="Banco", saldo_inicial=0, pluggy_account_id=CONTA_A)
            destino = Conta(nome="Compartilhada", saldo_inicial=0)
            db.add_all([origem, destino])
            await db.flush()
            origem_id, destino_id = origem.id, destino.id
            await db.commit()
        await client.post("/transacoes/regras-transferencia", data={
            "descricao": "Envio", "origem_id": origem_id, "destino_id": destino_id,
        })
        _mock_http(monkeypatch, {CONTA_A: [_txn("primeira", CONTA_A, -50, hoje, descricao="Envio")]}, {CONTA_A: 500})
        async with async_session_test() as db:
            await pluggy.importar_transacoes_demo(origem_id, db)
            await db.commit()
        async with async_session_test() as db:
            par = (await db.execute(select(Transacao).where(Transacao.conta_id == destino_id))).scalar_one()
            assert par.valor_realizado == Decimal("50.00") and par.transferencia

    async def test_contrapartida_acompanha_edicao_e_exclusao_da_origem(self, client):
        hoje = date.today()
        async with async_session_test() as db:
            origem = Conta(nome="Origem", saldo_inicial=0)
            destino = Conta(nome="Destino", saldo_inicial=0)
            db.add_all([origem, destino])
            await db.flush()
            transacao = Transacao(conta_id=origem.id, descricao="Original", descricao_banco="Compartilhado",
                                  valor_previsto=-10, valor_realizado=-10, data_vencimento=hoje,
                                  data_pagamento=hoje, status=StatusTransacao.EXECUTADA, pluggy_transaction_id="txn-par")
            db.add(transacao)
            await db.flush()
            origem_id, destino_id, transacao_id = origem.id, destino.id, transacao.id
            await db.commit()
        await client.post("/transacoes/regras-transferencia", data={
            "descricao": "Compartilhado", "origem_id": origem_id, "destino_id": destino_id,
        })
        async with async_session_test() as db:
            par = (await db.execute(select(Transacao).where(Transacao.conta_id == destino_id))).scalar_one()
            par_id = par.id
        assert (await client.delete(f"/transacoes/{par_id}")).status_code == 400
        assert (await client.put(f"/transacoes/{par_id}", data={"descricao": "Alteração"})).status_code == 400
        assert (await client.put(f"/transacoes/{transacao_id}", data={
            "descricao": "Alterada", "valor_previsto": "-20", "valor_realizado": "-20", "transferencia": "0",
        })).status_code == 200
        async with async_session_test() as db:
            par = await db.get(Transacao, par_id)
            assert (par.descricao, par.valor_realizado) == ("Alterada", Decimal("20.00"))
            assert (await db.get(Transacao, transacao_id)).transferencia
        await client.delete(f"/transacoes/{transacao_id}")
        async with async_session_test() as db:
            assert await db.get(Transacao, par_id) is None

    async def test_regra_valida_contas_e_exclusao_preserva_transacoes(self, client):
        hoje = date.today()
        async with async_session_test() as db:
            origem = Conta(nome="Banco", saldo_inicial=0, pluggy_account_id=CONTA_A)
            destino = Conta(nome="Compartilhada", saldo_inicial=0)
            outra_conectada = Conta(nome="Outro banco", saldo_inicial=0, pluggy_account_id=CONTA_B)
            db.add_all([origem, destino, outra_conectada])
            await db.flush()
            db.add(Transacao(conta_id=origem.id, descricao="Envio", descricao_banco="Envio",
                             valor_previsto=-10, valor_realizado=-10, data_vencimento=hoje,
                             data_pagamento=hoje, status=StatusTransacao.EXECUTADA, pluggy_transaction_id="txn-envio"))
            await db.flush()
            origem_id, destino_id, conectada_id = origem.id, destino.id, outra_conectada.id
            await db.commit()
        dados = {"descricao": "Envio", "origem_id": origem_id, "destino_id": origem_id}
        assert "contas de origem e destino diferentes" in (await client.post("/transacoes/regras-transferencia", data=dados)).text
        dados["destino_id"] = conectada_id
        assert "conta corrente manual" in (await client.post("/transacoes/regras-transferencia", data=dados)).text
        dados["destino_id"] = destino_id
        await client.post("/transacoes/regras-transferencia", data=dados)
        assert "Remova as regras" in (await client.delete(f"/contas/{destino_id}")).text
        from app.models.regra_transferencia import RegraTransferencia
        async with async_session_test() as db:
            regra = (await db.execute(select(RegraTransferencia))).scalar_one()
            regra_id = regra.id
        await client.delete(f"/transacoes/regras-transferencia/{regra_id}")
        async with async_session_test() as db:
            assert (await db.execute(select(Transacao).where(Transacao.conta_id == destino_id))).scalar_one().valor_realizado == Decimal("10.00")
        assert "transações de origem" in (await client.delete(f"/contas/{destino_id}")).text

    async def test_sincroniza_concilia_categoriza_e_ajusta_saldo(self, client, monkeypatch, pluggy_on, ollama_on):
        conta_id, sem_import_id, moradia_id, transporte_id = await _cenario()
        hoje = date.today()
        requisicoes = []
        _mock_http(monkeypatch, {CONTA_A: [
            _txn("txn-old", CONTA_A, -100, hoje - timedelta(days=6), categoria="Transfers"),
            _txn("txn-aluguel", CONTA_A, -1000, hoje - timedelta(days=1), descricao="PIX ALUGUEL"),
            _txn("txn-uber", CONTA_A, -25, hoje, categoria="Taxi and ride-hailing", descricao="UBER *TRIP"),
            _txn("txn-pendente", CONTA_A, -10, hoje, status="PENDING"),
            _txn("txn-futura", CONTA_A, -10, hoje + timedelta(days=3)),
        ]}, {CONTA_A: 500}, escolha=f"c{transporte_id}", requisicoes=requisicoes)

        resumo = await agendador.sincronizar_todas(async_session_test)

        assert (resumo["novas"], resumo["conciliadas"], resumo["categorizadas"], resumo["erros"]) == (1, 1, 1, 0)
        assert [c["conta_id"] for c in resumo["contas"]] == [conta_id]  # conta sem importação inicial é ignorada
        assert (resumo["contas"][0]["pendentes"], resumo["contas"][0]["futuras"]) == (1, 1)
        listagens = [r for r in requisicoes if r.url.path == "/v2/transactions"]
        assert listagens[0].url.params["dateFrom"] == (hoje - timedelta(days=15)).isoformat()
        decisao = json.loads(next(r for r in requisicoes if r.url.path == "/v1/systemone").content)
        assert decisao["state"]["categoria_do_banco"] == "Taxi and ride-hailing"

        async with async_session_test() as db:
            transacoes = {t.pluggy_transaction_id: t for t in (await db.execute(select(Transacao))).scalars().all()}
            assert set(transacoes) == {"txn-old", "txn-aluguel", "txn-uber"}
            aluguel = transacoes["txn-aluguel"]
            assert (aluguel.descricao, aluguel.status, aluguel.categoria_id) == ("Aluguel", StatusTransacao.EXECUTADA, moradia_id)
            assert aluguel.categoria_confianca is None and aluguel.data_pagamento == hoje - timedelta(days=1)
            uber = transacoes["txn-uber"]
            assert (uber.categoria_id, uber.categoria_confianca) == (transporte_id, Decimal("0.900"))
            # Categoria da Pluggy persistida (nova e já existente na janela) para a categorização posterior
            assert (uber.categoria_banco, transacoes["txn-old"].categoria_banco) == ("Taxi and ride-hailing", "Transfers")
            conta = await db.get(Conta, conta_id)
            assert conta.saldo_inicial == Decimal("1625.00")  # 500 − (−100 −1000 −25)
            assert conta.pluggy_ultima_sync is not None
            assert (await db.get(Conta, sem_import_id)).pluggy_ultima_sync is None

        requisicoes.clear()
        resumo = await agendador.sincronizar_todas(async_session_test)
        assert (resumo["novas"], resumo["conciliadas"]) == (0, 0)
        listagem = next(r for r in requisicoes if r.url.path == "/v2/transactions")
        assert listagem.url.params["dateFrom"] == (datetime.now(UTC).date() - timedelta(days=10)).isoformat()
        assert not any(r.url.path == "/v1/systemone" for r in requisicoes)

    async def test_sem_ia_transacoes_ficam_sem_categoria(self, client, monkeypatch, pluggy_on):
        await _cenario()
        _mock_http(monkeypatch, {CONTA_A: [_txn("txn-uber", CONTA_A, -25, date.today())]}, {CONTA_A: 500})
        resumo = await agendador.sincronizar_todas(async_session_test)
        assert (resumo["novas"], resumo["categorizadas"], resumo["sem_categoria"], resumo["ia_indisponivel"]) == (1, 0, 1, True)

    async def test_erro_em_uma_conta_nao_derruba_as_outras(self, client, monkeypatch, pluggy_on):
        conta_id, sem_import_id, *_ = await _cenario()
        async with async_session_test() as db:
            (await db.get(Conta, sem_import_id)).pluggy_importacao_data = date.today()
            await db.commit()
        _mock_http(monkeypatch, {CONTA_A: [_txn("txn-uber", CONTA_A, -25, date.today())]},
                   {CONTA_A: 500, CONTA_B: 0}, falhar={CONTA_B})

        resumo = await agendador.executar_sync(async_session_test)

        assert (resumo["novas"], resumo["erros"]) == (1, 1)
        assert resumo["contas"][1] == {"conta_id": sem_import_id, "erro": f"Pluggy respondeu HTTP 500 em /accounts/{CONTA_B}"}
        async with async_session_test() as db:
            config = await db.get(ConfigSync, 1)
            assert config.ultimo_status == "parcial"
            assert json.loads(config.ultimo_resumo)["novas"] == 1
            assert config.ultima_execucao is not None and config.proxima_execucao is not None
            assert (await db.get(Conta, sem_import_id)).pluggy_ultima_sync is None

    async def test_pluggy_nao_configurada(self, client, pluggy_off):
        resumo = await agendador.executar_sync(async_session_test)
        assert resumo["motivo"] == "Pluggy não configurada"
        async with async_session_test() as db:
            assert (await db.get(ConfigSync, 1)).ultimo_status == "ignorado"

    async def test_categorizar_pendentes(self, client, monkeypatch, ollama_on):
        conta_id, _, moradia_id, transporte_id = await _cenario()
        async with async_session_test() as db:
            db.add(Transacao(conta_id=conta_id, descricao="UBER", valor_previsto=-30,
                             data_vencimento=date.today(), status=StatusTransacao.EXECUTADA))
            await db.commit()
        _mock_http(monkeypatch, {}, {}, escolha=f"c{transporte_id}")

        vistos = []
        original = agendador.categorizar_transacoes

        async def espiao(db, itens, **kw):
            def ao_processar(categorizada):
                kw["ao_processar"](categorizada)
                vistos.append(dict(agendador.progresso_categorizacao))
            return await original(db, itens, ao_processar=ao_processar)

        monkeypatch.setattr(agendador, "categorizar_transacoes", espiao)
        resumo = await agendador.categorizar_pendentes(async_session_test)

        assert (resumo["categorizadas"], resumo["sem_categoria"]) == (2, 0)
        assert [(v["total"], v["processadas"], v["categorizadas"]) for v in vistos] == [(2, 1, 1), (2, 2, 2)]
        assert agendador.progresso_categorizacao is None
        assert agendador.ultima_categorizacao is resumo
        async with async_session_test() as db:
            transacoes = (await db.execute(select(Transacao))).scalars().all()
            assert all(t.categoria_id is not None for t in transacoes)
            aluguel = next(t for t in transacoes if t.descricao == "Aluguel")
            assert (aluguel.categoria_id, aluguel.categoria_confianca) == (moradia_id, None)


    async def test_categorizar_pendentes_respeita_periodo(self, client, monkeypatch, ollama_on):
        conta_id, _, _, transporte_id = await _cenario()
        hoje = date.today()
        async with async_session_test() as db:
            db.add_all([
                Transacao(conta_id=conta_id, descricao="VELHA", valor_previsto=-30,
                          data_vencimento=hoje - timedelta(days=60), status=StatusTransacao.EXECUTADA),
                Transacao(conta_id=conta_id, descricao="RECENTE", valor_previsto=-30,
                          data_vencimento=hoje, status=StatusTransacao.EXECUTADA),
            ])
            await db.commit()
        _mock_http(monkeypatch, {}, {}, escolha=f"c{transporte_id}")

        resumo = await agendador.categorizar_pendentes(
            async_session_test, data_inicio=hoje - timedelta(days=10), data_fim=hoje
        )

        assert resumo["categorizadas"] == 2  # "Antiga" (6 dias) e RECENTE; VELHA fica de fora
        assert resumo["periodo"] == {"inicio": (hoje - timedelta(days=10)).isoformat(), "fim": hoje.isoformat()}
        async with async_session_test() as db:
            velha = (await db.execute(select(Transacao).where(Transacao.descricao == "VELHA"))).scalar_one()
            assert velha.categoria_id is None

    async def test_reclassificar_refaz_so_as_da_ia(self, client, monkeypatch, ollama_on):
        conta_id, _, moradia_id, transporte_id = await _cenario()
        async with async_session_test() as db:
            db.add_all([
                Transacao(conta_id=conta_id, descricao="UBER", valor_previsto=-30, categoria_id=moradia_id,
                          categoria_confianca=0.5, data_vencimento=date.today(), status=StatusTransacao.EXECUTADA),
                Transacao(conta_id=conta_id, descricao="TAXI", valor_previsto=-30, categoria_banco="Taxi",
                          data_vencimento=date.today(), status=StatusTransacao.EXECUTADA),
            ])
            await db.commit()
        requisicoes = []
        _mock_http(monkeypatch, {}, {}, escolha=f"c{transporte_id}", requisicoes=requisicoes)

        resumo = await agendador.categorizar_pendentes(async_session_test, reclassificar=True)

        assert (resumo["categorizadas"], resumo["reclassificacao"]) == (3, True)  # UBER, TAXI e "Antiga"
        estados = [json.loads(r.content)["state"] for r in requisicoes if r.url.path == "/v1/systemone"]
        assert next(e for e in estados if e["descricao"] == "TAXI")["categoria_do_banco"] == "Taxi"
        async with async_session_test() as db:
            transacoes = {t.descricao: t for t in (await db.execute(select(Transacao))).scalars().all()}
            assert transacoes["UBER"].categoria_id == transporte_id
            assert (transacoes["Aluguel"].categoria_id, transacoes["Aluguel"].categoria_confianca) == (moradia_id, None)


class TestCancelarCategorizacao:
    async def test_cancelar_para_apos_a_transacao_atual_e_mantem_o_feito(self, client, monkeypatch, ollama_on):
        conta_id, _, _, transporte_id = await _cenario()
        async with async_session_test() as db:
            db.add_all([Transacao(conta_id=conta_id, descricao=f"UBER {i}", valor_previsto=-30,
                                  data_vencimento=date.today(), status=StatusTransacao.EXECUTADA) for i in range(3)])
            await db.commit()
        _mock_http(monkeypatch, {}, {}, escolha=f"c{transporte_id}")
        original = agendador.categorizar_transacoes

        async def cancela_no_primeiro(db, itens, ao_processar, deve_parar, **kwargs):
            def processar(categorizada):
                ao_processar(categorizada)
                assert agendador.solicitar_cancelamento_categorizacao()
            return await original(db, itens, ao_processar=processar, deve_parar=deve_parar, **kwargs)

        monkeypatch.setattr(agendador, "categorizar_transacoes", cancela_no_primeiro)
        monkeypatch.setattr(agendador, "_rodando", "categorizacao")
        resumo = await agendador.categorizar_pendentes(async_session_test)

        assert (resumo["categorizadas"], resumo["cancelada"], resumo["restantes"]) == (1, True, 3)
        assert agendador.progresso_categorizacao is None and agendador._cancelar_categorizacao is False
        async with async_session_test() as db:
            sem = (await db.execute(select(Transacao).where(Transacao.categoria_id.is_(None)))).scalars().all()
            assert len(sem) == 3

    async def test_cancelar_sem_categorizacao_em_andamento(self, client):
        html = (await client.post("/sincronizacao/categorizar/cancelar")).text
        assert "Nenhuma categorização em andamento." in html

    async def test_cancelar_mostra_estado_cancelando(self, client, monkeypatch):
        monkeypatch.setattr(agendador, "_rodando", "categorizacao")
        monkeypatch.setattr(agendador, "progresso_categorizacao", {
            "total": 8, "processadas": 2, "categorizadas": 2, "sem_categoria": 0, "iniciado_em": datetime.now(UTC)})
        assert "/sincronizacao/categorizar/cancelar" in (await client.get("/sincronizacao/painel")).text

        html = (await client.post("/sincronizacao/categorizar/cancelar")).text
        assert agendador._cancelar_categorizacao is True
        assert "Cancelamento solicitado" in html and "Cancelando…" in html
        assert "/sincronizacao/categorizar/cancelar" not in html


class TestProgressoCategorizacao:
    INICIO = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)

    def _progresso(self, total, processadas):
        return {"total": total, "processadas": processadas, "categorizadas": processadas, "sem_categoria": 0,
                "iniciado_em": self.INICIO}

    def test_percentual_e_tempo_restante_pela_media(self):
        resumo = agendador.resumo_progresso_sync(self._progresso(40, 10), self.INICIO + timedelta(seconds=30))
        assert (resumo["percentual"], resumo["restantes"], resumo["eta"]) == (25, 30, "1 min 30 s")

    def test_sem_processadas_nao_estima_e_total_zero_e_100(self):
        assert agendador.resumo_progresso_sync(self._progresso(5, 0), self.INICIO)["eta"] is None
        assert agendador.resumo_progresso_sync(self._progresso(0, 0), self.INICIO)["percentual"] == 100
        assert agendador.resumo_progresso_sync(None, self.INICIO) is None

    async def test_painel_mostra_barra_de_progresso(self, client, monkeypatch):
        monkeypatch.setattr(agendador, "_rodando", "categorizacao")
        monkeypatch.setattr(agendador, "progresso_categorizacao", {
            "total": 8, "processadas": 2, "categorizadas": 1, "sem_categoria": 1,
            "iniciado_em": datetime.now(UTC) - timedelta(seconds=10)})
        html = (await client.get("/sincronizacao/painel?acompanhando=1")).text
        assert 'role="progressbar"' in html and 'aria-valuenow="2"' in html and "25%" in html
        assert "<strong>2</strong> de <strong>8</strong>" in html and 'hx-trigger="every 2s"' in html


class TestLoopAgendador:
    async def _config(self, **campos):
        async with async_session_test() as db:
            config = await agendador.obter_config(db)
            for chave, valor in campos.items():
                setattr(config, chave, valor)
            await db.commit()

    @pytest.fixture
    def execucoes(self, monkeypatch):
        chamadas = []

        async def falso(sessionmaker=None):
            chamadas.append(sessionmaker)
            return {}

        monkeypatch.setattr(agendador, "executar_sync", falso)
        return chamadas

    async def test_calcula_proxima_sem_executar(self, client, execucoes):
        agora = datetime(2026, 1, 10, 9, 0, tzinfo=UTC)
        assert not await agendador.executar_se_devido(async_session_test, agora)
        async with async_session_test() as db:
            proxima = (await db.get(ConfigSync, 1)).proxima_execucao
        assert agendador._utc(proxima) == datetime(2026, 1, 10, 10, 0, tzinfo=UTC)
        assert execucoes == []

    async def test_executa_quando_vence(self, client, execucoes):
        agora = datetime(2026, 1, 10, 10, 0, 30, tzinfo=UTC)
        await self._config(proxima_execucao=datetime(2026, 1, 10, 10, 0, tzinfo=UTC))
        assert not await agendador.executar_se_devido(async_session_test, agora - timedelta(minutes=5))
        assert await agendador.executar_se_devido(async_session_test, agora)
        assert len(execucoes) == 1 and agendador.em_andamento() is None

    async def test_nao_executa_inativa_ou_em_andamento(self, client, execucoes, monkeypatch):
        vencida = datetime(2026, 1, 10, 10, 0, tzinfo=UTC)
        await self._config(proxima_execucao=vencida)
        monkeypatch.setattr(agendador, "_rodando", "categorizacao")
        assert not await agendador.executar_se_devido(async_session_test, vencida + timedelta(hours=1))
        monkeypatch.setattr(agendador, "_rodando", None)
        await self._config(ativo=False)
        assert not await agendador.executar_se_devido(async_session_test, vencida + timedelta(hours=1))
        async with async_session_test() as db:
            assert (await db.get(ConfigSync, 1)).proxima_execucao is None
        assert execucoes == []


class TestRotasSincronizacao:
    async def test_pagina_contas_carrega_painel(self, client, pluggy_off):
        assert 'hx-get="/sincronizacao/painel"' in (await client.get("/contas/")).text
        response = await client.get("/sincronizacao/painel")
        assert response.status_code == 200
        assert "Sincronização automática" in response.text
        assert 'value="07:00"' in response.text
        assert "Pluggy não configurada" in response.text

    async def test_salvar_config(self, client):
        response = await client.post("/sincronizacao/config", data={
            "ativo": "on", "modo": "horarios", "horarios": "19:00, 7:00", "intervalo_horas": "24"})
        assert response.status_code == 200
        assert "Configuração salva" in response.text and 'value="07:00, 19:00"' in response.text
        async with async_session_test() as db:
            config = await db.get(ConfigSync, 1)
            assert config.horarios == "07:00, 19:00" and config.proxima_execucao is not None

        response = await client.post("/sincronizacao/config", data={
            "modo": "intervalo", "horarios": "07:00", "intervalo_horas": "6"})
        assert "desativada" in response.text
        async with async_session_test() as db:
            config = await db.get(ConfigSync, 1)
            assert (config.ativo, config.modo.value, config.intervalo_horas, config.proxima_execucao) == (False, "intervalo", 6, None)

    @pytest.mark.parametrize("dados, mensagem", [
        ({"modo": "horarios", "horarios": "25:00", "intervalo_horas": "24"}, "Horário inválido"),
        ({"modo": "intervalo", "horarios": "07:00", "intervalo_horas": "0"}, "Intervalo deve ser entre 1 e 168"),
        ({"modo": "semanal", "horarios": "07:00", "intervalo_horas": "24"}, "Modo inválido"),
    ])
    async def test_config_invalida(self, client, dados, mensagem):
        response = await client.post("/sincronizacao/config", data={"ativo": "on", **dados})
        assert response.status_code == 200 and mensagem in response.text
        async with async_session_test() as db:
            config = await db.get(ConfigSync, 1)
            assert (config.modo.value, config.horarios, config.intervalo_horas) == ("horarios", "07:00", 24)

    async def test_executar(self, client, monkeypatch, pluggy_on):
        chamadas = []

        async def falso(sessionmaker=None):
            chamadas.append(1)
            return {}

        monkeypatch.setattr(agendador, "executar_sync", falso)
        response = await client.post("/sincronizacao/executar")
        assert "Sincronização iniciada" in response.text
        assert 'hx-trigger="every 5s"' in response.text
        await asyncio.gather(*agendador._tarefas)
        assert chamadas == [1] and agendador.em_andamento() is None
        final = await client.get("/sincronizacao/painel?acompanhando=1")
        assert final.headers["HX-Trigger"] == "contasAtualizadas"

    async def test_executar_bloqueado(self, client, monkeypatch, pluggy_on):
        monkeypatch.setattr(agendador, "_rodando", "categorizacao")
        response = await client.post("/sincronizacao/executar")
        assert "Já existe uma sincronização" in response.text

    async def test_executar_sem_pluggy(self, client, pluggy_off):
        assert "Pluggy não configurada no servidor" in (await client.post("/sincronizacao/executar")).text

    async def test_categorizar_sem_ia(self, client):
        assert "IA desabilitada" in (await client.post("/sincronizacao/categorizar")).text

    async def test_categorizar(self, client, monkeypatch, ollama_on):
        async def falso(sessionmaker=None):
            return {}

        monkeypatch.setattr(agendador, "categorizar_pendentes", falso)
        response = await client.post("/sincronizacao/categorizar")
        assert "Categorização iniciada" in response.text
        await asyncio.gather(*agendador._tarefas)

    async def test_reclassificar(self, client, monkeypatch, ollama_on):
        chamadas = []

        async def falso(sessionmaker=None, reclassificar=False):
            chamadas.append((reclassificar, agendador.em_andamento()))
            return {}

        monkeypatch.setattr(agendador, "categorizar_pendentes", falso)
        assert "/sincronizacao/reclassificar" in (await client.get("/sincronizacao/painel")).text
        response = await client.post("/sincronizacao/reclassificar")
        assert "Reclassificação iniciada" in response.text
        assert 'hx-trigger="every 2s"' in response.text
        await asyncio.gather(*agendador._tarefas)
        assert chamadas == [(True, "categorizacao")]

    async def test_categorizar_com_periodo(self, client, monkeypatch, ollama_on):
        chamadas = []

        async def falso(sessionmaker=None, data_inicio=None, data_fim=None):
            chamadas.append((data_inicio, data_fim))
            return {}

        monkeypatch.setattr(agendador, "categorizar_pendentes", falso)
        response = await client.post(
            "/sincronizacao/categorizar",
            data={"periodo": "personalizado", "data_inicio": "2025-01-01", "data_fim": "2025-01-31"},
        )
        assert "Categorização iniciada" in response.text
        await asyncio.gather(*agendador._tarefas)
        assert chamadas == [(date(2025, 1, 1), date(2025, 1, 31))]

    async def test_categorizar_periodo_invalido(self, client, ollama_on):
        response = await client.post(
            "/sincronizacao/categorizar",
            data={"periodo": "personalizado", "data_inicio": "2025-02-01", "data_fim": "2025-01-01"},
        )
        assert "Período inválido" in response.text
        assert agendador.em_andamento() is None

    async def test_reclassificar_sem_ia(self, client):
        assert "IA desabilitada" in (await client.post("/sincronizacao/reclassificar")).text


class TestBadgeIA:
    async def test_badge_e_edicao_manual_limpa_confianca(self, client):
        async with async_session_test() as db:
            conta = Conta(nome="Banco", saldo_inicial=0)
            a = Categoria(nome="Mercado", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.VARIAVEL)
            b = Categoria(nome="Lazer", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.VARIAVEL)
            db.add_all([conta, a, b])
            await db.flush()
            t = Transacao(conta_id=conta.id, categoria_id=a.id, categoria_confianca=Decimal("0.870"),
                          descricao="PAG MERCADO", valor_previsto=-50, data_vencimento=date.today(),
                          status=StatusTransacao.EXECUTADA)
            db.add(t)
            await db.commit()
            ids = (t.id, a.id, b.id)

        assert "🤖 87%" in (await client.get("/transacoes/lista")).text
        await client.put(f"/transacoes/{ids[0]}", data={"categoria_id": str(ids[1])})
        async with async_session_test() as db:
            assert (await db.get(Transacao, ids[0])).categoria_confianca == Decimal("0.870")
        await client.put(f"/transacoes/{ids[0]}", data={"categoria_id": str(ids[2])})
        async with async_session_test() as db:
            t = await db.get(Transacao, ids[0])
            assert (t.categoria_id, t.categoria_confianca) == (ids[2], None)


CARTAO = "00000000-0000-4000-8000-00000000000c"


def _mock_cartao(monkeypatch, transacoes: dict, saldos: dict, account_extra: dict | None = None):
    """Pluggy com uma conta corrente (CONTA_A) e um cartão (CARTAO) no mesmo item."""

    def responder(request: httpx.Request) -> httpx.Response:
        caminho = request.url.path
        if caminho == "/auth":
            return httpx.Response(200, json={"apiKey": "test-api-key"})
        if caminho == f"/items/{ITEM}":
            return httpx.Response(200, json={"status": "UPDATED", "executionStatus": "SUCCESS",
                                              "lastUpdatedAt": "2026-01-01T00:00:00Z", "connector": {"name": "Nubank"}})
        if caminho == "/accounts":
            contas = [{"id": a, "name": "Cartão Nubank" if a == CARTAO else a, "currencyCode": "BRL", "balance": v,
                       **({"type": "CREDIT", "subtype": "CREDIT_CARD", **(account_extra or {})} if a == CARTAO
                          else {"type": "BANK"})} for a, v in saldos.items()]
            return httpx.Response(200, json={"totalPages": 1, "results": contas})
        if caminho.startswith("/accounts/"):
            account = caminho.rsplit("/", 1)[1]
            dados = {"id": account, "itemId": ITEM, "currencyCode": "BRL", "balance": saldos[account],
                     "updatedAt": "2026-01-01T00:00:00Z", "type": "BANK"}
            if account == CARTAO:
                dados.update({"type": "CREDIT", "subtype": "CREDIT_CARD", **(account_extra or {})})
            return httpx.Response(200, json=dados)
        assert caminho == "/v2/transactions"
        return httpx.Response(200, json={"results": transacoes.get(request.url.params["accountId"], []), "next": None})

    real = httpx.AsyncClient
    monkeypatch.setattr(pluggy.httpx, "AsyncClient", lambda **kw: real(**{**kw, "transport": httpx.MockTransport(responder)}))


def _txn_cartao(tid, amount, dia, status="POSTED", descricao=None, operation_type=None, parcela=None):
    dados = {
        "id": tid, "accountId": CARTAO, "description": descricao or tid, "amount": amount,
        "date": dia.isoformat() + "T12:00:00Z", "currencyCode": "BRL", "status": status,
        "type": "DEBIT" if amount > 0 else "CREDIT",
    }
    if operation_type:
        dados["operationType"] = operation_type
    if parcela:
        dados["creditCardMetadata"] = {"installmentNumber": parcela[0], "totalInstallments": parcela[1]}
    return dados


async def _contas_nubank():
    from app.models.conta import GrupoConta, TipoConta

    async with async_session_test() as db:
        grupo = GrupoConta(nome="Nubank")
        db.add(grupo)
        await db.flush()
        corrente = Conta(nome="Conta corrente", grupo_id=grupo.id, saldo_inicial=0, pluggy_account_id=CONTA_A)
        cartao = Conta(nome="Cartão", grupo_id=grupo.id, tipo=TipoConta.CARTAO, saldo_inicial=0, pluggy_account_id=CARTAO)
        db.add_all([corrente, cartao])
        await db.commit()
        return corrente.id, cartao.id


class TestCartaoPluggy:
    async def test_importa_cartao_inverte_sinal_pendentes_parcelas_e_pareia_pagamento(self, client, monkeypatch, pluggy_on):
        hoje = date.today()
        corrente_id, cartao_id = await _contas_nubank()
        _mock_cartao(monkeypatch, {
            CONTA_A: [
                _txn("pix-fatura", CONTA_A, -150, hoje - timedelta(days=3), descricao="Pix enviado Nu Pagamentos"),
                _txn("mercado", CONTA_A, -80, hoje - timedelta(days=2), descricao="Mercado"),
            ],
            CARTAO: [
                _txn_cartao("compra", 200, hoje - timedelta(days=5), descricao="Restaurante"),
                _txn_cartao("estorno", -20, hoje - timedelta(days=4), descricao="Estorno Uber"),
                _txn_cartao("pagto", -150, hoje - timedelta(days=2), descricao="Pagamento recebido",
                            operation_type="PAGAMENTO_FATURA"),
                _txn_cartao("pend", 35, hoje, status="PENDING", descricao="Padaria"),
                _txn_cartao("parc", 100, hoje + timedelta(days=30), status="PENDING", descricao="TV", parcela=(2, 10)),
            ],
        }, {CONTA_A: 1000, CARTAO: 215}, {"creditData": {"creditLimit": 2000, "availableCreditLimit": 1685}})

        r = await client.post(f"/api/pluggy/contas/{cartao_id}/importar-transacoes")
        assert r.status_code == 200, r.text
        assert r.json()["importadas"] == 5
        r = await client.post(f"/api/pluggy/contas/{corrente_id}/importar-transacoes")
        assert r.status_code == 200, r.text

        async with async_session_test() as db:
            cartao = await db.get(Conta, cartao_id)
            assert cartao.saldo_inicial == 0 and cartao.fatura_aberta == Decimal("215.00")
            assert cartao.limite == Decimal("2000.00")
            ts = {t.pluggy_transaction_id: t for t in (await db.execute(select(Transacao))).scalars().all()}
            assert ts["compra"].valor_realizado == Decimal("-200.00") and not ts["compra"].transferencia
            assert ts["estorno"].valor_realizado == Decimal("20.00") and not ts["estorno"].transferencia
            assert ts["pagto"].transferencia
            assert ts["pend"].pluggy_pendente and ts["pend"].status == StatusTransacao.EXECUTADA
            assert ts["parc"].status == StatusTransacao.PROJETADA
            assert (ts["parc"].parcela_atual, ts["parc"].total_parcelas) == (2, 10)
            assert ts["pix-fatura"].transferencia  # pareado pelo valor/data no mesmo grupo
            assert not ts["mercado"].transferencia

    async def test_sync_cartao_substitui_pendente_postada_herdando_categoria(self, client, monkeypatch, pluggy_on):
        hoje = date.today()
        _, cartao_id = await _contas_nubank()
        async with async_session_test() as db:
            cat = Categoria(nome="Alimentação", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.VARIAVEL)
            db.add(cat)
            await db.flush()
            cartao = await db.get(Conta, cartao_id)
            cartao.pluggy_importacao_data = hoje - timedelta(days=1)
            db.add(Transacao(conta_id=cartao_id, descricao="Padaria", descricao_banco="Padaria", valor_previsto=-35,
                             valor_realizado=-35, data_vencimento=hoje - timedelta(days=1),
                             data_pagamento=hoje - timedelta(days=1), status=StatusTransacao.EXECUTADA,
                             pluggy_transaction_id="pend-1", pluggy_pendente=True, categoria_id=cat.id))
            await db.commit()
            cat_id = cat.id

        _mock_cartao(monkeypatch, {CARTAO: [
            _txn_cartao("posted-1", 35, hoje - timedelta(days=1), descricao="Padaria"),
        ]}, {CARTAO: 35}, {"creditData": {"balanceDueDate": (hoje + timedelta(days=20)).isoformat() + "T00:00:00Z"}})
        async with async_session_test() as db:
            resumo, novas = await pluggy.sincronizar_conta(cartao_id, db)
            await db.commit()
        assert novas == []
        async with async_session_test() as db:
            ts = (await db.execute(select(Transacao))).scalars().all()
            assert [(t.pluggy_transaction_id, t.categoria_id, t.pluggy_pendente) for t in ts] == [("posted-1", cat_id, False)]
            cartao = await db.get(Conta, cartao_id)
            assert cartao.fatura_aberta == Decimal("35.00") and cartao.saldo_inicial == 0
            assert cartao.fatura_vencimento == hoje + timedelta(days=20)

    async def test_sync_cartao_pendente_nao_consome_projetada_do_usuario(self, client, monkeypatch, pluggy_on):
        hoje = date.today()
        _, cartao_id = await _contas_nubank()
        async with async_session_test() as db:
            cartao = await db.get(Conta, cartao_id)
            cartao.pluggy_importacao_data = hoje - timedelta(days=1)
            db.add(Transacao(conta_id=cartao_id, descricao="Streaming", valor_previsto=-40,
                             data_vencimento=hoje, status=StatusTransacao.PROJETADA))
            await db.commit()

        pluggy_txns = {CARTAO: [_txn_cartao("pend-1", 40, hoje, status="PENDING", descricao="NETFLIX")]}
        extra = {"creditData": {"balanceDueDate": (hoje + timedelta(days=20)).isoformat() + "T00:00:00Z"}}
        _mock_cartao(monkeypatch, pluggy_txns, {CARTAO: 40}, extra)
        async with async_session_test() as db:
            await pluggy.sincronizar_conta(cartao_id, db)
            await db.commit()

        pluggy_txns[CARTAO] = [_txn_cartao("posted-1", 40, hoje, descricao="NETFLIX")]
        async with async_session_test() as db:
            resumo, _ = await pluggy.sincronizar_conta(cartao_id, db)
            await db.commit()
        assert resumo["conciliadas"] == 1
        async with async_session_test() as db:
            ts = (await db.execute(select(Transacao))).scalars().all()
            assert [(t.descricao, t.pluggy_transaction_id, t.status, t.pluggy_pendente) for t in ts] == [
                ("Streaming", "posted-1", StatusTransacao.EXECUTADA, False)
            ]

    async def test_sync_descobre_cartao_novo_e_vincula_subconta_manual(self, client, monkeypatch, pluggy_on):
        from app.models.conta import GrupoConta, TipoConta

        hoje = date.today()
        async with async_session_test() as db:
            grupo = GrupoConta(nome="Nubank", pluggy_item_id=ITEM)
            db.add(grupo)
            await db.flush()
            corrente = Conta(nome="Nubank", grupo_id=grupo.id, saldo_inicial=0, pluggy_account_id=CONTA_A,
                             pluggy_importacao_data=hoje - timedelta(days=1))
            manual = Conta(nome="Cartão de crédito", grupo_id=grupo.id, tipo=TipoConta.CARTAO, saldo_inicial=0,
                           dia_fechamento=2, dia_vencimento=9)
            db.add_all([corrente, manual])
            await db.commit()
            manual_id = manual.id

        _mock_cartao(monkeypatch, {CARTAO: [_txn_cartao("c-1", 120, hoje - timedelta(days=3), descricao="MERCADO")]},
                     {CONTA_A: 0, CARTAO: 120}, {"creditData": {"creditLimit": 1000}})
        resumo = await agendador.sincronizar_todas(async_session_test)

        assert resumo["erros"] == 0 and resumo["contas_novas"] == 1
        assert resumo["contas"][0] == {"conta_id": manual_id, "conta": "Cartão de crédito",
                                       "importacao_inicial": True, "importadas": 1}
        assert [c["conta_id"] for c in resumo["contas"]].count(manual_id) == 1
        async with async_session_test() as db:
            contas = (await db.execute(select(Conta))).scalars().all()
            assert len(contas) == 2
            cartao = await db.get(Conta, manual_id)
            assert (cartao.pluggy_account_id, cartao.nome, cartao.dia_fechamento) == (CARTAO, "Cartão de crédito", 2)
            assert cartao.pluggy_importacao_data is not None and cartao.limite == Decimal("1000.00")
            ts = (await db.execute(select(Transacao).where(Transacao.conta_id == manual_id))).scalars().all()
            assert [(t.descricao, t.valor_previsto) for t in ts] == [("MERCADO", Decimal("-120.00"))]


ITEM_ANTIGO = "00000000-0000-4000-8000-0000000000a1"
ITEM_NOVO = "00000000-0000-4000-8000-0000000000b1"
CONTA_NOVA = "00000000-0000-4000-8000-0000000000b2"
CARTAO_NOVO = "00000000-0000-4000-8000-0000000000b3"


class TestReconexaoBanco:
    """Banco reconectado (ex.: credenciais Pluggy trocadas): o item antigo some e as contas ganham ids novos."""

    async def _cenario(self, item_antigo_existe=False):
        from app.models.conta import GrupoConta, TipoConta

        hoje = date.today()
        async with async_session_test() as db:
            grupo = GrupoConta(nome="Banco", pluggy_item_id=ITEM_ANTIGO)
            db.add(grupo)
            await db.flush()
            corrente = Conta(nome="Conta corrente", grupo_id=grupo.id, saldo_inicial=0, pluggy_account_id=CONTA_A,
                             pluggy_importacao_data=hoje - timedelta(days=30),
                             pluggy_ultima_sync=datetime.now(UTC) - timedelta(days=1))
            cartao = Conta(nome="Cartão", grupo_id=grupo.id, tipo=TipoConta.CARTAO, saldo_inicial=0,
                           pluggy_account_id=CONTA_B, pluggy_importacao_data=hoje - timedelta(days=30),
                           final_cartao="1234")
            db.add_all([corrente, cartao])
            await db.flush()
            dia = hoje - timedelta(days=2)
            db.add(Transacao(conta_id=corrente.id, descricao="Aluguel", descricao_banco="PIX LOCADOR",
                             valor_previsto=-1500, valor_realizado=-1500, data_vencimento=dia, data_pagamento=dia,
                             status=StatusTransacao.EXECUTADA, pluggy_transaction_id="txn-antiga"))
            await db.commit()
            ids = grupo.id, corrente.id, cartao.id

        def responder(request: httpx.Request) -> httpx.Response:
            caminho = request.url.path
            if caminho == "/auth":
                return httpx.Response(200, json={"apiKey": "k"})
            if caminho == f"/items/{ITEM_ANTIGO}":
                if item_antigo_existe:
                    return httpx.Response(200, json={"connector": {"name": "Banco"}})
                return httpx.Response(404, json={"message": "item not found", "code": 404})
            if caminho == f"/items/{ITEM_NOVO}":
                return httpx.Response(200, json={"connector": {"name": "Banco"}})
            if caminho == "/accounts":
                return httpx.Response(200, json={"totalPages": 1, "results": [
                    {"id": CONTA_NOVA, "name": "Conta", "type": "BANK", "currencyCode": "BRL", "balance": 3500},
                    {"id": CARTAO_NOVO, "name": "Cartão", "type": "CREDIT", "currencyCode": "BRL", "balance": 0,
                     "number": "****1234"},
                ]})
            if caminho == f"/accounts/{CONTA_NOVA}":
                return httpx.Response(200, json={"id": CONTA_NOVA, "itemId": ITEM_NOVO, "type": "BANK",
                                                  "currencyCode": "BRL", "balance": 3500,
                                                  "updatedAt": "2026-01-01T00:00:00Z"})
            assert caminho == "/v2/transactions"
            return httpx.Response(200, json={"next": None, "results": [
                _txn("txn-nova-1", CONTA_NOVA, -1500, dia, descricao="PIX LOCADOR"),
                _txn("txn-nova-2", CONTA_NOVA, -40, hoje - timedelta(days=1), descricao="PADARIA"),
            ]})

        return ids, responder

    def _mock(self, monkeypatch, responder):
        real = httpx.AsyncClient
        monkeypatch.setattr(pluggy.httpx, "AsyncClient",
                            lambda **kw: real(**{**kw, "transport": httpx.MockTransport(responder)}))

    async def test_revincula_contas_e_adota_lancamentos_sem_duplicar(self, client, monkeypatch, pluggy_on):
        (grupo_id, corrente_id, cartao_id), responder = await self._cenario()
        self._mock(monkeypatch, responder)

        async with async_session_test() as db:
            resumo = await pluggy.importar_contas(ITEM_NOVO, db)
            await db.commit()
        assert resumo == {"importadas": 0, "existentes": 0, "ignoradas": 0, "conta_ids": [], "revinculadas": 2}

        async with async_session_test() as db:
            resumo, novas = await pluggy.sincronizar_conta(corrente_id, db)
            await db.commit()
        assert (resumo["novas"], resumo["adotadas"]) == (1, 1)
        assert [t.descricao for t, _ in novas] == ["PADARIA"]

        async with async_session_test() as db:
            from app.models.conta import GrupoConta

            assert (await db.get(GrupoConta, grupo_id)).pluggy_item_id == ITEM_NOVO
            assert (await db.get(Conta, corrente_id)).pluggy_account_id == CONTA_NOVA
            assert (await db.get(Conta, cartao_id)).pluggy_account_id == CARTAO_NOVO
            assert len((await db.execute(select(Conta))).scalars().all()) == 2
            ts = (await db.execute(select(Transacao).order_by(Transacao.id))).scalars().all()
            assert [(t.descricao, t.pluggy_transaction_id) for t in ts] == [
                ("Aluguel", "txn-nova-1"), ("PADARIA", "txn-nova-2"),
            ]
            assert (await db.get(Conta, corrente_id)).saldo_inicial == Decimal("5040.00")

    async def test_conexao_com_nome_diferente_nao_deixa_grupo_vazio(self, client, monkeypatch, pluggy_on):
        """Ex.: reconectado pelo MeuPluggy: o grupo vazio do item novo some e o item passa ao grupo das subcontas."""
        from app.models.conta import GrupoConta

        (grupo_id, corrente_id, cartao_id), responder = await self._cenario()
        async with async_session_test() as db:
            (await db.get(Conta, corrente_id)).pluggy_account_id = CONTA_NOVA
            (await db.get(Conta, cartao_id)).pluggy_account_id = CARTAO_NOVO
            db.add(GrupoConta(nome="MeuPluggy", pluggy_item_id=ITEM_NOVO))
            await db.commit()
        self._mock(monkeypatch, responder)

        async with async_session_test() as db:
            resumo = await pluggy.importar_contas(ITEM_NOVO, db)
            await db.commit()
        assert (resumo["importadas"], resumo["existentes"]) == (0, 2)
        async with async_session_test() as db:
            grupos = (await db.execute(select(GrupoConta))).scalars().all()
            assert [(g.id, g.nome, g.pluggy_item_id) for g in grupos] == [(grupo_id, "Banco", ITEM_NOVO)]

    async def test_item_antigo_ainda_existe_cria_contas_novas(self, client, monkeypatch, pluggy_on):
        (grupo_id, corrente_id, _), responder = await self._cenario(item_antigo_existe=True)
        self._mock(monkeypatch, responder)

        async with async_session_test() as db:
            resumo = await pluggy.importar_contas(ITEM_NOVO, db)
            await db.commit()
        assert resumo["importadas"] == 2 and "revinculadas" not in resumo
        async with async_session_test() as db:
            assert (await db.get(Conta, corrente_id)).pluggy_account_id == CONTA_A

    async def test_conta_inexistente_na_pluggy_orienta_reconectar(self, client, monkeypatch, pluggy_on):
        (_, corrente_id, _), _ = await self._cenario()

        def responder(request):
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "k"})
            return httpx.Response(404, json={"message": "Account not found"})

        self._mock(monkeypatch, responder)
        async with async_session_test() as db:
            with pytest.raises(pluggy.PluggyError, match="Account not found .*reconecte o banco em Contas"):
                await pluggy.sincronizar_conta(corrente_id, db)
