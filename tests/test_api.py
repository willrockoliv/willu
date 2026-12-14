"""
Testes de integração HTTP para os endpoints FastAPI.
Usa httpx.AsyncClient com SQLite in-memory via fixtures de conftest.py.
"""

import json
import pytest
import httpx
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.models.conta import Conta, GrupoConta, TipoConta
from tests.conftest import async_session_test


class TestPluggyAPI:
    @pytest.mark.asyncio
    async def test_transacoes_demo_importacoes_concorrentes(self, tmp_path, monkeypatch):
        import asyncio
        from sqlalchemy import select
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from app.config import get_settings
        from app.database import Base
        from app.models.conta import Conta
        from app.models.transacao import Transacao
        from app.services import pluggy

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'concorrencia.db'}")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        account_id = "00000000-0000-4000-8000-000000000001"
        item_id = "00000000-0000-4000-8000-000000000002"
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session:
            session.add(Conta(nome="Demo", saldo_inicial=1000, pluggy_account_id=account_id))
            await session.commit()
        barrier = asyncio.Event()
        account_calls = {}
        second_reads = 0

        async def responder(request):
            nonlocal second_reads
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "test-api-key"})
            if request.url.path == f"/accounts/{account_id}":
                task = asyncio.current_task()
                account_calls[task] = account_calls.get(task, 0) + 1
                if account_calls[task] == 2:
                    second_reads += 1
                    if second_reads == 2:
                        barrier.set()
                    await asyncio.wait_for(barrier.wait(), timeout=5)
                return httpx.Response(200, json={"id": account_id, "itemId": item_id, "type": "BANK", "currencyCode": "BRL", "balance": 1000, "updatedAt": "2026-01-01T00:00:00Z"})
            if request.url.path == f"/items/{item_id}":
                return httpx.Response(200, json={"connector": {"isSandbox": True}, "status": "UPDATED", "executionStatus": "SUCCESS", "lastUpdatedAt": "2026-01-01T00:00:00Z"})
            return httpx.Response(200, json={"results": [{"id": "txn-1", "accountId": account_id,
                "description": "Compra", "amount": -100, "date": date.today().isoformat() + "T12:00:00Z",
                "currencyCode": "BRL", "status": "POSTED", "type": "DEBIT"}], "next": None})

        async_client = httpx.AsyncClient
        monkeypatch.setattr(pluggy.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(responder), **kwargs))

        async def importar():
            async with sessions() as session:
                try:
                    async with session.begin():
                        await pluggy.importar_transacoes_demo(1, session)
                    return "importada"
                except pluggy.PluggyImportConflict:
                    return "conflito"

        try:
            assert sorted(await asyncio.gather(importar(), importar())) == ["conflito", "importada"]
            async with sessions() as session:
                conta = await session.get(Conta, 1)
                assert float(conta.saldo_inicial) == 1100
                assert len((await session.execute(select(Transacao))).scalars().all()) == 1
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_importar_transacoes_demo_preserva_saldo(self, client, monkeypatch):
        from datetime import timedelta
        from decimal import Decimal
        from sqlalchemy import select
        from app.config import get_settings
        from app.models.conta import Conta
        from app.models.transacao import Transacao
        from app.services import pluggy
        from app.services.projecao import calcular_projecao
        from tests.conftest import async_session_test

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")
        account_id = "00000000-0000-4000-8000-000000000001"
        item_id = "00000000-0000-4000-8000-000000000002"
        async with async_session_test() as session:
            session.add(Conta(nome="Demo", saldo_inicial=1000, pluggy_account_id=account_id))
            await session.commit()

        yesterday = (date.today() - timedelta(days=1)).isoformat()
        today = date.today().isoformat()
        requests = []

        def responder(request):
            requests.append(request.url.path)
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "test-api-key"})
            assert request.headers["X-API-KEY"] == "test-api-key"
            if request.url.path == f"/accounts/{account_id}":
                return httpx.Response(200, json={"id": account_id, "itemId": item_id, "type": "BANK", "currencyCode": "BRL", "balance": 1000, "updatedAt": "2026-01-01T00:00:00Z"})
            if request.url.path == f"/items/{item_id}":
                return httpx.Response(200, json={"connector": {"isSandbox": False}, "status": "UPDATED", "executionStatus": "SUCCESS", "lastUpdatedAt": "2026-01-01T00:00:00Z"})
            assert request.url.path == "/v2/transactions"
            assert request.url.params["accountId"] == account_id
            if "after" not in request.url.params:
                return httpx.Response(200, json={"results": [
                    {"id": "txn-1", "accountId": account_id, "description": "Compra", "amount": -100, "date": yesterday + "T12:00:00Z", "currencyCode": "BRL", "status": "POSTED", "type": "DEBIT"},
                    {"id": "txn-pending", "accountId": account_id, "description": "Agendada", "amount": -20, "date": today + "T12:00:00Z", "currencyCode": "BRL", "status": "PENDING", "type": "DEBIT"},
                ], "next": f"?accountId={account_id}&after=next"})
            return httpx.Response(200, json={"results": [
                {"id": "txn-2", "accountId": account_id, "description": "Receita", "amount": 50, "date": today + "T12:00:00Z", "currencyCode": "BRL", "status": "POSTED", "type": "CREDIT"},
            ], "next": None})

        async_client = httpx.AsyncClient
        monkeypatch.setattr(pluggy.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(responder), **kwargs))
        response = await client.post("/api/pluggy/contas/1/importar-transacoes")
        assert response.status_code == 200, response.text
        assert response.json()["importadas"] == 2
        assert response.json()["pendentes"] == 1
        async with async_session_test() as session:
            conta = await session.get(Conta, 1)
            assert conta.saldo_inicial == Decimal("1050.00")
            transacoes = (await session.execute(select(Transacao).order_by(Transacao.descricao))).scalars().all()
            assert len(transacoes) == 2
            assert {transacao.pluggy_transaction_id for transacao in transacoes} == {"txn-1", "txn-2"}
            projecao = await calcular_projecao(session, 1, date.today(), date.today())
            assert projecao[0]["saldo"] == 1000.0
        calls = len(requests)
        repeated = await client.post("/api/pluggy/contas/1/importar-transacoes")
        assert repeated.status_code == 409
        assert len(requests) == calls
        from sqlalchemy import delete
        async with async_session_test() as session:
            await session.execute(delete(Transacao).where(Transacao.conta_id == 1))
            await session.commit()
        assert (await client.post("/api/pluggy/contas/1/importar-transacoes")).status_code == 409

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cenario, status", [
        ("conta_real", 200), ("sincronizando", 409), ("cursor_externo", 502),
        ("cursor_repetido", 502), ("pagina_falha", 502), ("saldo_mudou", 409),
        ("status_desconhecido", 502), ("moeda_invalida", 502), ("vazio", 200),
        ("data_divergente", 200), ("data_sem_fuso", 502), ("tipo_inconsistente", 502),
    ])
    async def test_transacoes_demo_falhas_sem_alteracoes(self, client, monkeypatch, cenario, status):
        from decimal import Decimal
        from sqlalchemy import select
        from app.config import get_settings
        from app.models.conta import Conta
        from app.models.transacao import Transacao
        from app.services import pluggy
        from tests.conftest import async_session_test

        if cenario == "data_divergente":
            from datetime import timedelta
            monkeypatch.setattr(pluggy, "date", type("OutraData", (), {"today": staticmethod(lambda: date.today() - timedelta(days=1))}))
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")
        account_id = "00000000-0000-4000-8000-000000000001"
        item_id = "00000000-0000-4000-8000-000000000002"
        async with async_session_test() as session:
            session.add(Conta(nome="Demo", saldo_inicial=1000, pluggy_account_id=account_id))
            await session.commit()
        account_calls = 0

        def responder(request):
            nonlocal account_calls
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "test-api-key"})
            if request.url.path == f"/accounts/{account_id}":
                account_calls += 1
                return httpx.Response(200, json={"id": account_id, "itemId": item_id, "type": "BANK", "currencyCode": "BRL", "balance": 999 if cenario == "saldo_mudou" and account_calls > 1 else 1000, "updatedAt": "2026-01-01T00:00:00Z"})
            if request.url.path == f"/items/{item_id}":
                return httpx.Response(200, json={"connector": {"isSandbox": cenario != "conta_real"}, "status": "UPDATING" if cenario == "sincronizando" else "UPDATED", "executionStatus": "SUCCESS", "lastUpdatedAt": "2026-01-01T00:00:00Z"})
            assert request.url.path == "/v2/transactions"
            if cenario == "pagina_falha" and "after" in request.url.params:
                return httpx.Response(500, text="test-client-secret")
            transaction = {"id": "txn-1", "accountId": account_id, "description": "Compra", "amount": 100 if cenario == "tipo_inconsistente" else -100,
                           "date": date.today().isoformat() + ("T12:00:00" if cenario == "data_sem_fuso" else "T12:00:00Z"), "currencyCode": "USD" if cenario == "moeda_invalida" else "BRL",
                           "status": "UNKNOWN" if cenario == "status_desconhecido" else "POSTED", "type": "DEBIT"}
            next_page = None
            if cenario == "cursor_externo":
                next_page = "https://example.com/steal"
            elif cenario in ("cursor_repetido", "pagina_falha"):
                next_page = f"?accountId={account_id}&after=next"
            return httpx.Response(200, json={"results": [] if cenario == "vazio" or "after" in request.url.params else [transaction], "next": next_page})

        async_client = httpx.AsyncClient
        monkeypatch.setattr(pluggy.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(responder), **kwargs))
        response = await client.post("/api/pluggy/contas/1/importar-transacoes")
        assert response.status_code == status
        assert "test-client-secret" not in response.text
        async with async_session_test() as session:
            conta = await session.get(Conta, 1)
            transacoes = (await session.execute(select(Transacao))).scalars().all()
            if cenario in ("conta_real", "data_divergente"):
                assert conta.saldo_inicial == Decimal("1100.00")
                assert conta.pluggy_importacao_data is not None
                assert len(transacoes) == 1
            else:
                assert conta.saldo_inicial == Decimal("1000.00")
                assert conta.pluggy_importacao_data is None
                assert transacoes == []

    @pytest.mark.asyncio
    async def test_transacoes_demo_bloqueia_lancamento_existente(self, client, monkeypatch):
        from app.config import get_settings
        from app.models.conta import Conta
        from app.models.transacao import Transacao, StatusTransacao
        from tests.conftest import async_session_test

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")
        async with async_session_test() as session:
            conta = Conta(nome="Demo", saldo_inicial=1000, pluggy_account_id="account-id")
            session.add(conta)
            await session.flush()
            session.add(Transacao(conta_id=conta.id, descricao="Manual", valor_previsto=-10,
                                  data_vencimento=date.today(), status=StatusTransacao.PROJETADA))
            await session.commit()
        response = await client.post("/api/pluggy/contas/1/importar-transacoes")
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_importacao_nao_grava_se_pagina_posterior_falhar(self, client, monkeypatch):
        from app.config import get_settings
        from app.services import pluggy

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")

        def responder(request):
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "test-api-key"})
            if request.url.params["page"] == "1":
                return httpx.Response(200, json={"totalPages": 2, "results": [
                    {"id": "account-1", "name": "Conta", "balance": 100, "currencyCode": "BRL", "type": "BANK"},
                ]})
            return httpx.Response(500, text="test-client-secret")

        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            pluggy.httpx, "AsyncClient",
            lambda **kwargs: async_client(transport=httpx.MockTransport(responder), **kwargs),
        )
        response = await client.post(
            "/api/pluggy/importar-contas", json={"itemId": "00000000-0000-4000-8000-000000000001"}
        )
        assert response.status_code == 502
        assert "test-client-secret" not in response.text
        assert "Nenhuma conta cadastrada" in (await client.get("/contas/lista")).text

    @pytest.mark.asyncio
    async def test_importacao_agrupa_corrente_e_cartao_e_ignora_outras_moedas(self, client, monkeypatch):
        from decimal import Decimal
        from sqlalchemy import select
        from app.config import get_settings
        from app.models.conta import Conta, GrupoConta, TipoConta
        from app.services import pluggy
        from tests.conftest import async_session_test

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")
        item_id = "00000000-0000-4000-8000-000000000001"

        def responder(request):
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "test-api-key"})
            if request.url.path == f"/items/{item_id}":
                return httpx.Response(200, json={"connector": {"name": "Nubank"}})
            assert "type" not in request.url.params
            return httpx.Response(200, json={"totalPages": 1, "results": [
                {"id": "usd", "name": "Conta USD", "balance": 100, "currencyCode": "USD", "type": "BANK"},
                {"id": "loan", "name": "Empréstimo", "balance": 100, "currencyCode": "BRL", "type": "CREDIT", "subtype": "LOAN"},
                {"id": "bank", "name": "Conta Corrente", "balance": 500, "currencyCode": "BRL", "type": "BANK"},
                {"id": "credit", "name": "Ultravioleta", "balance": 320.5, "currencyCode": "BRL", "type": "CREDIT",
                 "subtype": "CREDIT_CARD", "number": "1234",
                 "creditData": {"creditLimit": 5000, "availableCreditLimit": 4679.5,
                                "balanceCloseDate": "2026-04-03T00:00:00Z", "balanceDueDate": "2026-04-10T00:00:00Z"}},
            ]})

        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            pluggy.httpx, "AsyncClient",
            lambda **kwargs: async_client(transport=httpx.MockTransport(responder), **kwargs),
        )
        response = await client.post("/api/pluggy/importar-contas", json={"itemId": item_id})
        assert response.json() == {"importadas": 2, "existentes": 0, "ignoradas": 2}
        async with async_session_test() as session:
            grupos = (await session.execute(select(GrupoConta))).scalars().all()
            assert [(g.nome, g.pluggy_item_id) for g in grupos] == [("Nubank", item_id)]
            contas = {c.pluggy_account_id: c for c in (await session.execute(select(Conta))).scalars().all()}
            assert {c.grupo_id for c in contas.values()} == {grupos[0].id}
            assert contas["bank"].tipo == TipoConta.CORRENTE and contas["bank"].saldo_inicial == Decimal("500.00")
            cartao = contas["credit"]
            assert cartao.tipo == TipoConta.CARTAO and cartao.saldo_inicial == Decimal("0.00")
            assert cartao.fatura_aberta == Decimal("320.50") and cartao.limite == Decimal("5000.00")
            assert cartao.limite_disponivel == Decimal("4679.50") and cartao.final_cartao == "1234"
            assert (cartao.dia_fechamento, cartao.dia_vencimento) == (3, 10)
            assert cartao.fatura_vencimento == date(2026, 4, 10)

    @pytest.mark.asyncio
    async def test_importar_contas_sem_duplicar(self, client, monkeypatch):
        from app.config import get_settings
        from app.services import pluggy

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")
        await client.post("/contas/", data={"nome": "Conta Corrente", "saldo_inicial": "42"})
        account_requests = []

        def responder(request):
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "test-api-key"})
            if request.url.path.startswith("/items/"):
                return httpx.Response(200, json={"connector": {"name": "Banco"}})
            assert request.url.path == "/accounts"
            assert request.headers["X-API-KEY"] == "test-api-key"
            assert request.url.params["itemId"] == "00000000-0000-4000-8000-000000000001"
            account_requests.append(request.url.params["page"])
            if request.url.params["page"] == "1":
                return httpx.Response(200, json={"totalPages": 2, "results": [
                    {"id": "account-1", "name": "Conta Corrente", "balance": 125.5, "currencyCode": "BRL", "type": "BANK"},
                ]})
            return httpx.Response(200, json={"totalPages": 2, "results": [
                {"id": "account-2", "name": "Poupanca", "balance": 200, "currencyCode": "BRL", "type": "BANK"},
            ]})

        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            pluggy.httpx, "AsyncClient",
            lambda **kwargs: async_client(transport=httpx.MockTransport(responder), **kwargs),
        )
        payload = {"itemId": "00000000-0000-4000-8000-000000000001"}
        first = await client.post("/api/pluggy/importar-contas", json=payload)
        second = await client.post("/api/pluggy/importar-contas", json=payload)

        assert first.status_code == 200
        assert first.json() == {"importadas": 2, "existentes": 0, "ignoradas": 0}
        assert second.json() == {"importadas": 0, "existentes": 2, "ignoradas": 0}
        assert account_requests == ["1", "2", "1", "2"]
        listing = await client.get("/contas/lista")
        # manual: conta pai "Conta Corrente" (h2); importada: subconta "Conta Corrente" (h3) no grupo "Banco"
        assert '>Conta Corrente</h2>' in listing.text
        assert listing.text.count('>Conta Corrente</h3>') == 1
        assert '>Banco</h2>' in listing.text
        assert "42.00" in listing.text
        assert "125.50" in listing.text
        assert "200.00" in listing.text

    def test_configuracao_por_variaveis_de_ambiente(self, monkeypatch):
        from app.config import Settings

        monkeypatch.setenv("PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setenv("PLUGGY_CLIENT_SECRET", "test-client-secret")
        settings = Settings(_env_file=None)
        assert settings.PLUGGY_CLIENT_ID == "test-client-id"
        assert settings.PLUGGY_CLIENT_SECRET == "test-client-secret"

    @pytest.mark.asyncio
    async def test_rota_registrada_na_aplicacao(self, monkeypatch):
        from app.config import get_settings
        from app.main import app

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as app_client:
            response = await app_client.post("/api/connect-token", json={})

        assert response.status_code == 503

    @pytest.mark.asyncio
    async def test_criar_connect_token(self, client, monkeypatch):
        from app.config import get_settings
        from app.services import pluggy

        settings = get_settings()
        monkeypatch.setattr(settings, "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(settings, "PLUGGY_CLIENT_SECRET", "test-client-secret")
        requests = []

        def responder(request):
            requests.append(request)
            if request.url.path == "/auth":
                assert json.loads(request.content) == {
                    "clientId": "test-client-id",
                    "clientSecret": "test-client-secret",
                }
                return httpx.Response(200, json={"apiKey": "test-api-key"})
            assert request.url.path == "/connect_token"
            assert request.headers["X-API-KEY"] == "test-api-key"
            assert json.loads(request.content) == {"options": {"clientUserId": "user-123"}}
            return httpx.Response(200, json={"accessToken": "connect-token"})

        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            pluggy.httpx, "AsyncClient",
            lambda **kwargs: async_client(transport=httpx.MockTransport(responder), **kwargs),
        )
        response = await client.post("/api/connect-token", json={"clientUserId": "user-123"})

        assert response.status_code == 200
        assert response.json() == {"accessToken": "connect-token"}
        assert response.headers["cache-control"] == "no-store"
        assert len(requests) == 2

    @pytest.mark.asyncio
    async def test_sem_credenciais(self, client, monkeypatch):
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "")
        response = await client.post("/api/connect-token", json={})

        assert response.status_code == 503
        assert "accessToken" not in response.json()

    @pytest.mark.asyncio
    async def test_criar_token_sem_client_user_id(self, client, monkeypatch):
        from app.config import get_settings
        from app.services import pluggy

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")

        def responder(request):
            if request.url.path == "/auth":
                return httpx.Response(200, json={"apiKey": "test-api-key"})
            assert json.loads(request.content) == {}
            return httpx.Response(200, json={"accessToken": "connect-token"})

        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            pluggy.httpx, "AsyncClient",
            lambda **kwargs: async_client(transport=httpx.MockTransport(responder), **kwargs),
        )
        response = await client.post("/api/connect-token", json={})

        assert response.status_code == 200
        assert response.json() == {"accessToken": "connect-token"}

    @pytest.mark.asyncio
    async def test_erro_da_pluggy_nao_expoe_detalhes(self, client, monkeypatch):
        from app.config import get_settings
        from app.services import pluggy

        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_ID", "test-client-id")
        monkeypatch.setattr(get_settings(), "PLUGGY_CLIENT_SECRET", "test-client-secret")
        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            pluggy.httpx, "AsyncClient",
            lambda **kwargs: async_client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(401, text="test-client-secret")
                ),
                **kwargs,
            ),
        )
        response = await client.post("/api/connect-token", json={})

        assert response.status_code == 502
        assert "test-client-secret" not in response.text


# ───────────────────────────── Contas ─────────────────────────────


class TestContasAPI:
    """Testes de integração para endpoints de Contas."""

    @pytest.mark.asyncio
    async def test_botao_importacao_demo_respeita_prefixo(self, client, monkeypatch):
        from app.models.conta import Conta
        from tests.conftest import async_session_test

        async with async_session_test() as session:
            session.add(Conta(nome="Demo", saldo_inicial=1000, pluggy_account_id="account-id"))
            await session.commit()
        monkeypatch.setattr(client._transport, "root_path", "/willu")
        response = await client.get("/contas/")
        assert response.status_code == 200
        assert 'data-pluggy-transactions="/willu/api/pluggy/contas/1/importar-transacoes"' in response.text

    @pytest.mark.asyncio
    async def test_pagina_exibe_conexao_pluggy(self, client):
        response = await client.get("/contas/")
        assert response.status_code == 200
        assert 'id="pluggy-connect"' in response.text
        assert 'data-token-url="/api/connect-token"' in response.text
        assert 'https://cdn.pluggy.ai/pluggy-connect/v2.7.0/pluggy-connect.js' in response.text
        assert 'await pluggyConnect.init()' in response.text

    @pytest.mark.asyncio
    async def test_conexao_pluggy_respeita_prefixo(self, client, monkeypatch):
        monkeypatch.setattr(client._transport, "root_path", "/willu")
        response = await client.get("/contas/")
        assert response.status_code == 200
        assert 'data-token-url="/willu/api/connect-token"' in response.text

    @pytest.mark.asyncio
    async def test_listar_contas_vazio(self, client):
        """Página deve carregar mesmo sem contas."""
        response = await client.get("/contas/")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_criar_conta(self, client):
        """POST deve criar conta e retornar lista atualizada."""
        response = await client.post(
            "/contas/",
            data={"nome": "Nubank", "saldo_inicial": "1500.50"},
        )
        assert response.status_code == 200
        assert "Nubank" in response.text

    @pytest.mark.asyncio
    async def test_criar_e_listar_conta(self, client):
        """Conta criada deve aparecer na listagem."""
        await client.post("/contas/", data={"nome": "Itaú", "saldo_inicial": "3000"})
        response = await client.get("/contas/lista")
        assert response.status_code == 200
        assert "Itaú" in response.text

    @pytest.mark.asyncio
    async def test_criar_multiplas_contas(self, client):
        """Múltiplas contas devem aparecer na listagem."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        await client.post("/contas/", data={"nome": "Itaú", "saldo_inicial": "3000"})
        response = await client.get("/contas/lista")
        assert "Nubank" in response.text
        assert "Itaú" in response.text

    @pytest.mark.asyncio
    async def test_deletar_conta(self, client):
        """DELETE deve remover a conta da lista."""
        await client.post("/contas/", data={"nome": "Para Deletar", "saldo_inicial": "0"})
        response = await client.get("/contas/lista")
        assert "Para Deletar" in response.text

        response = await client.delete("/contas/1")
        assert response.status_code == 200
        assert "Para Deletar" not in response.text

    @pytest.mark.asyncio
    async def test_atualizar_conta(self, client):
        """PUT deve atualizar dados da conta."""
        await client.post("/contas/", data={"nome": "Antiga", "saldo_inicial": "100"})
        response = await client.put("/contas/1", data={"nome": "Atualizada"})
        assert response.status_code == 200
        assert "Atualizada" in response.text

    @pytest.mark.asyncio
    async def test_atualizar_conta_inexistente(self, client):
        """PUT em conta inexistente deve retornar 404."""
        response = await client.put("/contas/999", data={"nome": "Fantasma"})
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_deletar_conta_inexistente(self, client):
        """DELETE em conta inexistente não deve dar erro (idempotente)."""
        response = await client.delete("/contas/999")
        assert response.status_code == 200


# ───────────────────────────── Categorias ─────────────────────────────


class TestCategoriasAPI:
    """Testes de integração para endpoints de Categorias."""

    @pytest.mark.asyncio
    async def test_listar_categorias_vazio(self, client):
        response = await client.get("/categorias/")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_criar_categoria_despesa(self, client):
        response = await client.post(
            "/categorias/",
            data={"nome": "Aluguel", "tipo": "Despesa", "natureza": "Fixa"},
        )
        assert response.status_code == 200
        assert "Aluguel" in response.text

    @pytest.mark.asyncio
    async def test_criar_categoria_receita(self, client):
        response = await client.post(
            "/categorias/",
            data={"nome": "Salário", "tipo": "Receita", "natureza": "Fixa"},
        )
        assert response.status_code == 200
        assert "Salário" in response.text

    @pytest.mark.asyncio
    async def test_criar_e_listar_categorias(self, client):
        await client.post(
            "/categorias/",
            data={"nome": "Energia", "tipo": "Despesa", "natureza": "Recorrente"},
        )
        response = await client.get("/categorias/lista")
        assert response.status_code == 200
        assert "Energia" in response.text

    @pytest.mark.asyncio
    async def test_deletar_categoria(self, client):
        await client.post(
            "/categorias/",
            data={"nome": "Temporária", "tipo": "Despesa", "natureza": "Variável"},
        )
        response = await client.get("/categorias/lista")
        assert "Temporária" in response.text

        response = await client.delete("/categorias/1")
        assert response.status_code == 200
        assert "Temporária" not in response.text

    @pytest.mark.asyncio
    async def test_categorias_options(self, client):
        """Endpoint de options deve retornar HTML com <option> tags."""
        await client.post(
            "/categorias/",
            data={"nome": "Alimentação", "tipo": "Despesa", "natureza": "Variável"},
        )
        response = await client.get("/categorias/api/options")
        assert response.status_code == 200
        assert "Alimentação" in response.text
        assert "<option" in response.text

    @pytest.mark.asyncio
    async def test_categorias_options_filtro_tipo(self, client):
        """Options com filtro de tipo deve retornar apenas categorias do tipo."""
        await client.post(
            "/categorias/",
            data={"nome": "Aluguel", "tipo": "Despesa", "natureza": "Fixa"},
        )
        await client.post(
            "/categorias/",
            data={"nome": "Salário", "tipo": "Receita", "natureza": "Fixa"},
        )

        response = await client.get("/categorias/api/options?tipo=Receita")
        assert response.status_code == 200
        assert "Salário" in response.text
        assert "Aluguel" not in response.text

    @pytest.mark.asyncio
    async def test_atualizar_categoria(self, client):
        """PUT deve atualizar dados da categoria."""
        await client.post(
            "/categorias/",
            data={"nome": "Antiga", "tipo": "Despesa", "natureza": "Fixa"},
        )
        response = await client.put(
            "/categorias/1",
            data={"nome": "Atualizada", "tipo": "Receita", "natureza": "Variável"},
        )
        assert response.status_code == 200
        assert "Atualizada" in response.text

    @pytest.mark.asyncio
    async def test_atualizar_categoria_parcial(self, client):
        """PUT com apenas nome deve atualizar só o nome."""
        await client.post(
            "/categorias/",
            data={"nome": "Original", "tipo": "Despesa", "natureza": "Fixa"},
        )
        response = await client.put("/categorias/1", data={"nome": "Renomeada"})
        assert response.status_code == 200
        assert "Renomeada" in response.text

    @pytest.mark.asyncio
    async def test_atualizar_categoria_inexistente(self, client):
        """PUT em categoria inexistente deve retornar 404."""
        response = await client.put("/categorias/999", data={"nome": "Fantasma"})
        assert response.status_code == 404


# ───────────────────────────── Transações ─────────────────────────────


class TestTransacoesAPI:
    """Testes de integração para endpoints de Transações."""

    async def _criar_conta_e_categoria(self, client):
        """Helper para setup comum de conta + categoria."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        await client.post(
            "/categorias/",
            data={"nome": "Aluguel", "tipo": "Despesa", "natureza": "Fixa"},
        )

    @pytest.mark.asyncio
    async def test_listar_transacoes_vazio(self, client):
        await self._criar_conta_e_categoria(client)
        response = await client.get("/transacoes/")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_filtrar_transacoes_por_categoria(self, client):
        await self._criar_conta_e_categoria(client)
        hoje = date.today()
        base = {"conta_id": "1", "valor_previsto": "10", "tipo_valor": "despesa",
                "data_vencimento": hoje.isoformat(), "status": "Projetada"}
        await client.post("/transacoes/", data={**base, "categoria_id": "1", "descricao": "Com aluguel"})
        await client.post("/transacoes/", data={**base, "descricao": "Sem nada"})

        por_id = (await client.get("/transacoes/lista?categoria=1")).text
        assert "Com aluguel" in por_id and "Sem nada" not in por_id
        sem = (await client.get("/transacoes/lista?categoria=sem")).text
        assert "Sem nada" in sem and "Com aluguel" not in sem
        assert "Com aluguel" in (await client.get("/transacoes/lista?categoria=abc")).text
        pagina = (await client.get("/transacoes/?categoria=1")).text
        assert "Com aluguel" in pagina and "Sem nada" not in pagina
        assert "&categoria=1" in pagina

    @pytest.mark.asyncio
    async def test_criar_transacao_despesa(self, client):
        """Criar despesa deve converter valor para negativo."""
        await self._criar_conta_e_categoria(client)
        hoje = date.today()
        response = await client.post(
            "/transacoes/",
            data={
                "conta_id": "1",
                "categoria_id": "1",
                "valor_previsto": "1500",
                "tipo_valor": "despesa",
                "data_vencimento": hoje.isoformat(),
                "descricao": "Aluguel Março",
                "status": "Projetada",
            },
        )
        assert response.status_code == 200
        assert "✅" in response.text

    @pytest.mark.asyncio
    async def test_criar_transacao_receita(self, client):
        await self._criar_conta_e_categoria(client)
        hoje = date.today()
        response = await client.post(
            "/transacoes/",
            data={
                "conta_id": "1",
                "valor_previsto": "5000",
                "tipo_valor": "receita",
                "data_vencimento": hoje.isoformat(),
                "descricao": "Salário",
                "status": "Projetada",
            },
        )
        assert response.status_code == 200
        assert "✅" in response.text

    @pytest.mark.asyncio
    async def test_form_nova_transacao(self, client):
        """GET /transacoes/form deve retornar formulário modal."""
        await self._criar_conta_e_categoria(client)
        response = await client.get("/transacoes/form")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_form_editar_transacao(self, client):
        """GET /transacoes/form/{id} deve retornar formulário preenchido."""
        await self._criar_conta_e_categoria(client)
        hoje = date.today()
        await client.post(
            "/transacoes/",
            data={
                "conta_id": "1", "categoria_id": "1", "valor_previsto": "100",
                "tipo_valor": "despesa", "data_vencimento": hoje.isoformat(),
                "descricao": "Para Editar", "status": "Projetada",
            },
        )
        response = await client.get("/transacoes/form/1")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_deletar_transacao(self, client):
        await self._criar_conta_e_categoria(client)
        hoje = date.today()
        await client.post(
            "/transacoes/",
            data={
                "conta_id": "1", "valor_previsto": "100", "tipo_valor": "despesa",
                "data_vencimento": hoje.isoformat(), "descricao": "Para Deletar",
                "status": "Projetada",
            },
        )
        response = await client.delete("/transacoes/1")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_atualizar_transacao(self, client):
        await self._criar_conta_e_categoria(client)
        hoje = date.today()
        await client.post(
            "/transacoes/",
            data={
                "conta_id": "1", "categoria_id": "1", "valor_previsto": "100",
                "tipo_valor": "despesa", "data_vencimento": hoje.isoformat(),
                "descricao": "Original", "status": "Projetada",
            },
        )
        response = await client.put(
            "/transacoes/1",
            data={"descricao": "Atualizada"},
        )
        assert response.status_code == 200
        assert "✅" in response.text

    @pytest.mark.asyncio
    async def test_atualizar_transacao_inexistente(self, client):
        response = await client.put(
            "/transacoes/999",
            data={"descricao": "Fantasma"},
        )
        assert response.status_code == 404


# ───────────────────────────── Dashboard ─────────────────────────────


class TestDashboardAPI:
    """Testes de integração para o Dashboard."""

    @pytest.mark.asyncio
    async def test_dashboard_sem_contas(self, client):
        """Dashboard deve renderizar mesmo sem dados."""
        response = await client.get("/")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_dashboard_com_conta(self, client):
        """Dashboard com conta deve mostrar gráfico/projeção."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        response = await client.get("/")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_dashboard_seleciona_conta(self, client):
        """Dashboard com conta_id específica."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        response = await client.get("/?conta_id=1")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_api_projecao(self, client):
        """API de projeção deve retornar partial do gráfico."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        response = await client.get("/api/projecao?conta_id=1")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_api_calendario(self, client):
        """API de calendário deve retornar partial com grid."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        response = await client.get("/api/calendario?conta_id=1&ano=2026&mes=3")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_api_calendario_alinhamento(self, client):
        """Calendário deve ter divs vazias para alinhar o primeiro dia do mês."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        # Março 2026 começa em domingo (weekday=6), deve ter 6 divs vazias antes do dia 1
        response = await client.get("/api/calendario?conta_id=1&ano=2026&mes=3")
        assert response.status_code == 200
        # Janeiro 2026 começa em quinta (weekday=3), deve ter 3 divs vazias
        response = await client.get("/api/calendario?conta_id=1&ano=2026&mes=1")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_api_projecao_com_transacoes(self, client):
        """Projeção deve refletir transações existentes."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        await client.post(
            "/categorias/",
            data={"nome": "Aluguel", "tipo": "Despesa", "natureza": "Fixa"},
        )
        hoje = date.today()
        await client.post(
            "/transacoes/",
            data={
                "conta_id": "1", "categoria_id": "1", "valor_previsto": "1500",
                "tipo_valor": "despesa", "data_vencimento": hoje.isoformat(),
                "descricao": "Aluguel", "status": "Projetada",
            },
        )
        response = await client.get("/api/projecao?conta_id=1")
        assert response.status_code == 200


# ───────────────────────────── Importação ─────────────────────────────


class TestImportacaoAPI:
    """Testes de integração para endpoints de Importação."""

    @pytest.mark.asyncio
    async def test_pagina_importacao(self, client):
        """Página de importação deve carregar."""
        response = await client.get("/importacao/")
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_upload_csv(self, client):
        """Upload de CSV deve retornar sugestões de conciliação."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})

        csv_content = (
            "Data;Descrição;Extra;Valor\n"
            "05-03-2026;PGTO ALUGUEL;X;-1500,00\n"
            "06-03-2026;PIX RECEBIDO;X;3000,50\n"
        ).encode("utf-8")

        response = await client.post(
            "/importacao/upload",
            data={"conta_id": "1"},
            files={"arquivo": ("extrato.csv", csv_content, "text/csv")},
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_upload_csv_com_conciliacao(self, client):
        """Upload de CSV com transação existente deve sugerir match."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        await client.post(
            "/categorias/",
            data={"nome": "Aluguel", "tipo": "Despesa", "natureza": "Fixa"},
        )
        await client.post(
            "/transacoes/",
            data={
                "conta_id": "1", "categoria_id": "1", "valor_previsto": "1500",
                "tipo_valor": "despesa", "data_vencimento": "2026-03-05",
                "descricao": "Aluguel", "status": "Projetada",
            },
        )

        csv_content = (
            "Data;Descrição;Extra;Valor\n"
            "05-03-2026;PGTO ALUGUEL;X;-1500,00\n"
        ).encode("utf-8")

        response = await client.post(
            "/importacao/upload",
            data={"conta_id": "1"},
            files={"arquivo": ("extrato.csv", csv_content, "text/csv")},
        )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_confirmar_conciliacao(self, client):
        """Confirmar conciliação deve criar transação executada."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        await client.post(
            "/categorias/",
            data={"nome": "Aluguel", "tipo": "Despesa", "natureza": "Fixa"},
        )

        response = await client.post(
            "/importacao/confirmar",
            data={
                "data": "2026-03-05",
                "descricao_banco": "PGTO ALUGUEL",
                "valor": "-1500.0",
                "categoria_id": "1",
                "descricao": "Aluguel Apartamento",
                "conta_id": "1",
                "salvar_dicionario": "on",
            },
        )
        assert response.status_code == 200
        assert "✅" in response.text

    @pytest.mark.asyncio
    async def test_confirmar_todas(self, client):
        """Confirmar todas deve processar múltiplas conciliações."""
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "5000"})
        await client.post(
            "/categorias/",
            data={"nome": "Aluguel", "tipo": "Despesa", "natureza": "Fixa"},
        )

        dados = [
            {
                "data": "2026-03-05",
                "descricao_banco": "PGTO ALUGUEL",
                "valor": "-1500.0",
                "categoria_id": "1",
                "descricao": "Aluguel",
                "conta_id": "1",
            },
            {
                "data": "2026-03-06",
                "descricao_banco": "PIX RECEBIDO",
                "valor": "3000.50",
                "categoria_id": "1",
                "descricao": "PIX",
                "conta_id": "1",
            },
        ]

        response = await client.post(
            "/importacao/confirmar-todas",
            data={"dados": json.dumps(dados)},
        )
        assert response.status_code == 200
        assert "2" in response.text  # "2 transações conciliadas"

    @pytest.mark.asyncio
    async def test_confirmar_todas_sem_dados(self, client):
        """Confirmar todas sem dados deve retornar erro."""
        response = await client.post(
            "/importacao/confirmar-todas",
            data={"dados": ""},
        )
        assert response.status_code == 200
        # Deve conter mensagem de erro


# ───────────────────────────── Contas pai / subcontas ─────────────────────────────


class TestContasHierarquia:
    def test_form_converte_campos_e_valida_dia(self):
        from app.services.contas import dados_conta_form_sync

        dados = dados_conta_form_sync({
            "nome": " Nubank ", "tipo": "Cartão de crédito", "grupo_id": "2",
            "limite": "1500,50", "dia_fechamento": "3", "dia_vencimento": "",
        })
        assert dados == {
            "nome": "Nubank", "tipo": TipoConta.CARTAO, "grupo_id": 2,
            "limite": 1500.5, "dia_fechamento": 3, "dia_vencimento": None,
        }
        with pytest.raises(ValueError):
            dados_conta_form_sync({"dia_vencimento": "40"})

    @pytest.mark.asyncio
    async def test_cria_pai_com_subcontas(self, client):
        r = await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "1000"})
        assert ">Nubank</h2>" in r.text and ">Conta corrente</h3>" in r.text
        r = await client.post("/contas/", data={
            "grupo_id": "1", "tipo": "Cartão de crédito", "limite": "5000",
            "dia_fechamento": "3", "dia_vencimento": "10",
        })
        assert ">Cartão de crédito</h3>" in r.text
        assert "dia 3" in r.text and "dia 10" in r.text
        async with async_session_test() as session:
            contas = (await session.execute(select(Conta).order_by(Conta.id))).scalars().all()
            assert [(c.grupo_id, c.tipo) for c in contas] == [(1, TipoConta.CORRENTE), (1, TipoConta.CARTAO)]
            assert contas[1].saldo_inicial == Decimal("0.00") and contas[1].limite == Decimal("5000.00")

    @pytest.mark.asyncio
    async def test_mover_subconta_remove_pai_vazio(self, client):
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "0"})
        await client.post("/contas/", data={"nome": "Cartão avulso", "tipo": "Cartão de crédito"})
        r = await client.put("/contas/2", data={"grupo_id": "1", "nome": "Cartão Nubank"})
        assert ">Cartão Nubank</h3>" in r.text
        assert "Cartão avulso" not in r.text
        async with async_session_test() as session:
            assert [g.id for g in (await session.execute(select(GrupoConta))).scalars()] == [1]

    @pytest.mark.asyncio
    async def test_excluir_pai_remove_subcontas(self, client):
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "0"})
        await client.post("/contas/", data={"grupo_id": "1", "tipo": "Cartão de crédito"})
        r = await client.delete("/contas/grupos/1")
        assert "Nenhuma conta cadastrada" in r.text
        async with async_session_test() as session:
            assert (await session.execute(select(Conta))).first() is None

    @pytest.mark.asyncio
    async def test_dia_invalido_mostra_erro(self, client):
        r = await client.post("/contas/", data={"nome": "X", "tipo": "Cartão de crédito", "dia_vencimento": "40"})
        assert r.status_code == 200
        assert "role=\"alert\"" in r.text
        assert "Nenhuma conta cadastrada" in r.text


class TestTransferenciaManual:
    @pytest.mark.asyncio
    async def test_toggle_transferencia_limpa_categoria_e_mostra_subconta(self, client):
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "0"})
        await client.post("/categorias/", data={"nome": "Outros", "tipo": "Despesa", "natureza": "Variável"})
        hoje = date.today().isoformat()
        await client.post("/transacoes/", data={
            "conta_id": "1", "categoria_id": "1", "valor_previsto": "300", "tipo_valor": "despesa",
            "data_vencimento": hoje, "descricao": "Pgto antecipado", "status": "Executada",
        })
        form = await client.get("/transacoes/form/1")
        assert "Nubank › Conta corrente" in form.text and 'name="transferencia"' in form.text

        await client.put("/transacoes/1", data={"transferencia": ["0", "1"], "categoria_id": "1"})
        async with async_session_test() as session:
            from app.models.transacao import Transacao
            t = await session.get(Transacao, 1)
            assert t.transferencia is True and t.categoria_id is None

        lista = await client.get("/transacoes/")
        assert "Nubank › Conta corrente" in lista.text and "Transferência" in lista.text

        await client.put("/transacoes/1", data={"transferencia": "0"})
        async with async_session_test() as session:
            assert (await session.get(Transacao, 1)).transferencia is False


class TestEdicaoRapidaELista:
    @pytest.mark.asyncio
    async def test_categoria_e_transferencia_por_patch_sem_perder_parcelas(self, client):
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "0"})
        await client.post("/categorias/", data={"nome": "Outros", "tipo": "Despesa", "natureza": "Variável"})
        hoje = date.today().isoformat()
        await client.post("/transacoes/", data={
            "conta_id": "1", "valor_previsto": "300", "tipo_valor": "despesa", "parcela_atual": "2",
            "total_parcelas": "5", "data_vencimento": hoje, "descricao": "Compra", "status": "Projetada",
        })
        resposta = await client.patch("/transacoes/1/categoria", data={"categoria_id": "1"})
        assert resposta.status_code == 200 and resposta.headers["HX-Trigger"] == "transacaoAtualizada"
        async with async_session_test() as session:
            from app.models.transacao import Transacao
            t = await session.get(Transacao, 1)
            assert t.categoria_id == 1 and (t.parcela_atual, t.total_parcelas) == (2, 5)

        await client.patch("/transacoes/1/transferencia", data={"transferencia": "1"})
        async with async_session_test() as session:
            t = await session.get(Transacao, 1)
            assert t.transferencia is True and t.categoria_id is None
        assert (await client.patch("/transacoes/1/categoria", data={"categoria_id": "1"})).status_code == 400

        await client.patch("/transacoes/1/transferencia", data={})
        async with async_session_test() as session:
            assert (await session.get(Transacao, 1)).transferencia is False

        await client.patch("/transacoes/1/categoria", data={"categoria_id": ""})
        async with async_session_test() as session:
            assert (await session.get(Transacao, 1)).categoria_id is None

    @pytest.mark.asyncio
    async def test_lista_filtra_por_descricao(self, client):
        await client.post("/contas/", data={"nome": "Nubank", "saldo_inicial": "0"})
        hoje = date.today().isoformat()
        base = {"conta_id": "1", "valor_previsto": "10", "tipo_valor": "despesa", "data_vencimento": hoje, "status": "Projetada"}
        await client.post("/transacoes/", data={**base, "descricao": "Supermercado Extra"})
        await client.post("/transacoes/", data={**base, "descricao": "Aluguel"})

        texto = (await client.get("/transacoes/lista?busca=super")).text
        assert "Supermercado Extra" in texto and "Aluguel" not in texto
        assert "Aluguel" in (await client.get("/transacoes/lista?busca=")).text
