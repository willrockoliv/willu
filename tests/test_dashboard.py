"""Dashboard consolidado: seleção de contas, ranking de categorias e lista de transações."""

from datetime import date, timedelta

import pytest

from app.models import Categoria, Conta, GrupoConta, TipoConta, Transacao
from app.models.categoria import NaturezaCategoria, TipoCategoria
from app.models.transacao import StatusTransacao
from app.services.dashboard import query_filtro, ranking_categorias_sync, resolver_selecao_sync, saldo_livre_sync
from tests.conftest import async_session_test


class TestSelecaoContas:
    def test_vazio_seleciona_todas(self):
        assert resolver_selecao_sync([1, 2, 3], []) == [1, 2, 3]

    def test_ignora_ids_inexistentes_e_duplicados(self):
        assert resolver_selecao_sync([1, 2, 3], [3, 9, 3]) == [3]
        assert resolver_selecao_sync([1, 2], [9]) == [1, 2]

    def test_conta_id_legado(self):
        assert resolver_selecao_sync([1, 2], [], conta_id=2) == [2]

    def test_query_omite_contas_quando_todas(self):
        assert query_filtro([1, 2], True, data_inicio="2026-01-01") == "data_inicio=2026-01-01"
        assert query_filtro([1, 2], False) == "conta_ids=1&conta_ids=2"


class TestRankingCategorias:
    def test_ordena_desc_com_percentual_e_largura(self):
        ranking = ranking_categorias_sync([
            (1, "Mercado", -300.0),
            (2, "Lazer", -100.0),
            (1, "Mercado", -100.0),
            (None, None, -100.0),
            (3, "Salário", 5000.0),  # receitas não entram
        ])
        assert [(r["nome"], r["total"], r["pct"], r["largura"]) for r in ranking] == [
            ("Mercado", 400.0, 66.7, 100.0),
            ("Lazer", 100.0, 16.7, 25.0),
            ("Sem categoria", 100.0, 16.7, 25.0),
        ]
        assert ranking[2]["categoria_id"] is None

    def test_vazio(self):
        assert ranking_categorias_sync([]) == []


async def _seed():
    """Nubank (corrente + cartão) e Inter (corrente), com um pagamento de fatura (transferência)."""
    hoje = date.today()
    async with async_session_test() as db:
        nubank, inter = GrupoConta(nome="Nubank"), GrupoConta(nome="Inter")
        corrente = Conta(nome="Conta corrente", saldo_inicial=1000, grupo=nubank, tipo=TipoConta.CORRENTE)
        cartao = Conta(nome="Cartão de crédito", saldo_inicial=0, grupo=nubank, tipo=TipoConta.CARTAO,
                       dia_fechamento=3, dia_vencimento=10, limite=5000)
        inter_cc = Conta(nome="Conta corrente", saldo_inicial=500, grupo=inter, tipo=TipoConta.CORRENTE)
        mercado = Categoria(nome="Mercado", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.VARIAVEL)
        lazer = Categoria(nome="Lazer", tipo=TipoCategoria.DESPESA, natureza=NaturezaCategoria.ESPORADICA)
        db.add_all([nubank, inter, corrente, cartao, inter_cc, mercado, lazer])
        await db.flush()

        def t(conta, valor, desc, categoria=None, transferencia=False, dias=-1):
            return Transacao(
                conta_id=conta.id, categoria_id=categoria.id if categoria else None,
                valor_previsto=valor, valor_realizado=valor, status=StatusTransacao.EXECUTADA,
                data_vencimento=hoje + timedelta(days=dias), data_pagamento=hoje + timedelta(days=dias),
                descricao=desc, transferencia=transferencia,
            )

        db.add_all([
            t(cartao, -300, "Supermercado", mercado),
            t(corrente, -100, "Feira", mercado),
            t(inter_cc, -50, "Cinema", lazer),
            t(corrente, -400, "Pagamento de fatura", transferencia=True),
            t(cartao, 400, "Pagamento recebido", transferencia=True),
        ])
        await db.commit()
        return {"corrente": corrente.id, "cartao": cartao.id, "inter": inter_cc.id,
                "mercado": mercado.id, "lazer": lazer.id}


class TestSaldoLivre:
    def test_fatura_que_vence_hoje_nao_e_descontada_duas_vezes(self):
        hoje = date(2026, 3, 10)
        projecao = [{"data": "2026-03-10", "saldo": 200.0, "detalhes": [
            {"valor": -800.0, "fatura": True}, {"valor": -50.0, "fatura": False},
        ]}]
        assert saldo_livre_sync(projecao, hoje, 800.0) == 200.0
        assert saldo_livre_sync(projecao, hoje, 1000.0) == 0.0


class TestDashboardConsolidado:
    @pytest.mark.asyncio
    async def test_padrao_mostra_todas_as_contas(self, client):
        await _seed()
        r = await client.get("/")
        assert r.status_code == 200
        assert "Visão consolidada de todas as contas" in r.text
        assert "Saldo Livre" in r.text
        assert "💳 Nubank › Cartão de crédito" in r.text
        # ranking: Mercado = cartão 300 + corrente 100; transferência não entra
        assert "Mercado" in r.text and "R$ 400.00" in r.text
        assert "Lazer" in r.text
        assert "Sem categoria" not in r.text

    @pytest.mark.asyncio
    async def test_filtra_multiplas_contas(self, client):
        ids = await _seed()
        r = await client.get(f"/?conta_ids={ids['corrente']}&conta_ids={ids['inter']}")
        assert r.status_code == 200
        assert "2 subcontas selecionadas" in r.text
        assert "Lazer" in r.text
        assert "R$ 100.00" in r.text  # só a feira da corrente
        assert "Pago antecipado" not in r.text  # painel do cartão some sem cartão no filtro
        assert f"conta_ids={ids['corrente']}&amp;conta_ids={ids['inter']}" in r.text

    @pytest.mark.asyncio
    async def test_transacoes_paginadas_e_filtro_categoria(self, client):
        ids = await _seed()
        r = await client.get("/api/dashboard/transacoes")
        assert r.status_code == 200
        assert "5 transações" in r.text
        assert "Nubank › Cartão de crédito" in r.text
        assert "Transferência" in r.text

        r = await client.get(f"/api/dashboard/transacoes?categoria={ids['mercado']}")
        assert "2 transações" in r.text
        assert "Cinema" not in r.text

        r = await client.get(f"/api/dashboard/transacoes?conta_ids={ids['inter']}&categoria=sem")
        assert "0 transações" in r.text

    @pytest.mark.asyncio
    async def test_partials_aceitam_varias_contas(self, client):
        ids = await _seed()
        qs = f"conta_ids={ids['corrente']}&conta_ids={ids['cartao']}"
        assert (await client.get(f"/api/projecao?{qs}")).status_code == 200
        assert (await client.get(f"/api/projecao-lista?{qs}")).status_code == 200
        r = await client.get(f"/api/calendario?{qs}&ano=2026&mes=3")
        assert r.status_code == 200
        assert f"/api/calendario?{qs.replace('&', '&amp;')}" in r.text or f"/api/calendario?{qs}" in r.text
