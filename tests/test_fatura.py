"""Testes unitários do serviço de fatura do cartão (ciclos, projeção de faturas no caixa e resumo)."""

from datetime import date

from app.services.fatura import (
    CartaoInfo,
    ItemCartao,
    ciclo_da_fatura,
    projetar_faturas_sync,
    resumo_cartao_sync,
)


class TestCicloDaFatura:
    def test_compra_antes_do_fechamento_cai_na_fatura_do_mes(self):
        assert ciclo_da_fatura(date(2026, 3, 2), 3, 10) == (date(2026, 3, 3), date(2026, 3, 10))

    def test_compra_no_dia_do_fechamento_vai_para_proxima(self):
        assert ciclo_da_fatura(date(2026, 3, 3), 3, 10) == (date(2026, 4, 3), date(2026, 4, 10))

    def test_vencimento_no_mes_seguinte_ao_fechamento(self):
        assert ciclo_da_fatura(date(2026, 3, 20), 25, 5) == (date(2026, 3, 25), date(2026, 4, 5))

    def test_virada_de_ano_e_dia_inexistente(self):
        assert ciclo_da_fatura(date(2026, 12, 31), 31, 7) == (date(2027, 1, 31), date(2027, 2, 7))
        assert ciclo_da_fatura(date(2026, 2, 10), 31, 7) == (date(2026, 2, 28), date(2026, 3, 7))


class TestProjetarFaturas:
    HOJE = date(2026, 3, 15)

    def test_fatura_aberta_pluggy_vira_saida_no_vencimento(self):
        cartao = CartaoInfo(
            dia_fechamento=3, dia_vencimento=10, fatura_aberta=800.0,
            fatura_fechamento=date(2026, 4, 3), fatura_vencimento=date(2026, 4, 10),
        )
        itens = [ItemCartao(date(2026, 3, 5), -1000.0), ItemCartao(date(2026, 3, 8), 200.0, transferencia=True)]
        saidas = projetar_faturas_sync(cartao, itens, self.HOJE)
        assert saidas == [{"data": date(2026, 4, 10), "valor": -800.0, "fechamento": date(2026, 4, 3)}]

    def test_parcelas_futuras_vao_para_vencimento_do_ciclo(self):
        cartao = CartaoInfo(
            dia_fechamento=3, dia_vencimento=10, fatura_aberta=100.0,
            fatura_fechamento=date(2026, 4, 3), fatura_vencimento=date(2026, 4, 10),
        )
        itens = [
            ItemCartao(date(2026, 3, 20), -50.0),  # coberto pela fatura aberta
            ItemCartao(date(2026, 4, 5), -30.0),
            ItemCartao(date(2026, 4, 20), -20.0),
            ItemCartao(date(2026, 5, 5), -40.0),
        ]
        saidas = projetar_faturas_sync(cartao, itens, self.HOJE)
        assert [(s["data"], s["valor"]) for s in saidas] == [
            (date(2026, 4, 10), -100.0),
            (date(2026, 5, 10), -50.0),
            (date(2026, 6, 10), -40.0),
        ]

    def test_pagamento_antecipado_abate_fatura_futura(self):
        cartao = CartaoInfo(
            dia_fechamento=3, dia_vencimento=10, fatura_aberta=0.0,
            fatura_fechamento=date(2026, 4, 3), fatura_vencimento=date(2026, 4, 10),
        )
        itens = [ItemCartao(date(2026, 4, 5), -300.0), ItemCartao(date(2026, 4, 6), 100.0, transferencia=True)]
        saidas = projetar_faturas_sync(cartao, itens, self.HOJE)
        assert [(s["data"], s["valor"]) for s in saidas] == [(date(2026, 5, 10), -200.0)]

    def test_cartao_manual_soma_ciclos_ainda_nao_vencidos(self):
        cartao = CartaoInfo(dia_fechamento=3, dia_vencimento=10)
        itens = [
            ItemCartao(date(2026, 2, 1), -999.0),  # fatura de 10/02 já venceu
            ItemCartao(date(2026, 3, 1), -100.0),  # fecha 03/03, vence 10/03 (< hoje) → já paga
            ItemCartao(date(2026, 3, 10), -60.0),  # vence 10/04
            ItemCartao(date(2026, 3, 12), -40.0),
        ]
        saidas = projetar_faturas_sync(cartao, itens, self.HOJE)
        assert [(s["data"], s["valor"]) for s in saidas] == [(date(2026, 4, 10), -100.0)]

    def test_fatura_vencida_nao_paga_sai_hoje(self):
        cartao = CartaoInfo(
            dia_fechamento=3, dia_vencimento=10, fatura_aberta=500.0,
            fatura_fechamento=date(2026, 3, 3), fatura_vencimento=date(2026, 3, 10),
        )
        saidas = projetar_faturas_sync(cartao, [], self.HOJE)
        assert saidas[0]["data"] == self.HOJE and saidas[0]["valor"] == -500.0

    def test_ciclo_com_saldo_credor_nao_gera_saida(self):
        cartao = CartaoInfo(dia_fechamento=3, dia_vencimento=10)
        itens = [ItemCartao(date(2026, 3, 20), 50.0)]
        assert projetar_faturas_sync(cartao, itens, self.HOJE) == []


    def test_projetado_antes_do_fechamento_soma_na_fatura_atual(self):
        cartao = CartaoInfo(
            dia_fechamento=3, dia_vencimento=10, fatura_aberta=300.0,
            fatura_fechamento=date(2026, 4, 3), fatura_vencimento=date(2026, 4, 10),
        )
        itens = [
            ItemCartao(date(2026, 3, 12), -120.0),  # real, já na fatura da Pluggy
            ItemCartao(date(2026, 3, 20), -40.0, projetado=True),  # assinatura ainda por vir
        ]
        saidas = projetar_faturas_sync(cartao, itens, self.HOJE)
        assert [(s["data"], s["valor"]) for s in saidas] == [(date(2026, 4, 10), -340.0)]

    def test_cartao_manual_pagamento_apos_fechamento_quita_fatura_fechada(self):
        cartao = CartaoInfo(dia_fechamento=3, dia_vencimento=10)
        itens = [
            ItemCartao(date(2026, 3, 1), -500.0),  # fecha 03/03, vence 10/03
            ItemCartao(date(2026, 3, 5), -100.0),  # vence 10/04
            ItemCartao(date(2026, 3, 6), 500.0, transferencia=True),
        ]
        saidas = projetar_faturas_sync(cartao, itens, date(2026, 3, 8))
        assert [(s["data"], s["valor"]) for s in saidas] == [(date(2026, 4, 10), -100.0)]


class TestResumoCartao:
    def test_resumo_ciclo_atual_com_pagamentos_antecipados(self):
        cartao = CartaoInfo(
            dia_fechamento=3, dia_vencimento=10, fatura_aberta=350.0,
            fatura_fechamento=date(2026, 4, 3), fatura_vencimento=date(2026, 4, 10),
            limite=1000.0, limite_disponivel=650.0,
        )
        itens = [
            ItemCartao(date(2026, 3, 2), -999.0),  # ciclo anterior
            ItemCartao(date(2026, 3, 4), -400.0),
            ItemCartao(date(2026, 3, 6), -250.0),
            ItemCartao(date(2026, 3, 7), 300.0, transferencia=True),
            ItemCartao(date(2026, 3, 9), 0.0),
            ItemCartao(date(2026, 4, 20), -70.0),  # parcela futura
        ]
        resumo = resumo_cartao_sync(cartao, itens, date(2026, 3, 15))
        assert resumo["fechamento"] == date(2026, 4, 3)
        assert resumo["vencimento"] == date(2026, 4, 10)
        assert resumo["gasto_ciclo"] == 650.0
        assert resumo["pago_antecipado"] == 300.0
        assert resumo["restante"] == 350.0
        assert resumo["limite_uso_pct"] == 35.0

    def test_resumo_cartao_manual_calcula_restante(self):
        cartao = CartaoInfo(dia_fechamento=3, dia_vencimento=10, limite=500.0)
        itens = [ItemCartao(date(2026, 3, 5), -200.0), ItemCartao(date(2026, 3, 6), 50.0, transferencia=True)]
        resumo = resumo_cartao_sync(cartao, itens, date(2026, 3, 15))
        assert resumo["gasto_ciclo"] == 200.0
        assert resumo["pago_antecipado"] == 50.0
        assert resumo["restante"] == 150.0
        assert resumo["limite_disponivel"] == 350.0

    def test_cartao_manual_entre_fechamento_e_vencimento_mostra_fatura_fechada(self):
        cartao = CartaoInfo(dia_fechamento=3, dia_vencimento=10)
        itens = [ItemCartao(date(2026, 12, 1), -500.0), ItemCartao(date(2026, 12, 4), -80.0)]
        resumo = resumo_cartao_sync(cartao, itens, date(2026, 12, 5))
        assert (resumo["fechamento"], resumo["vencimento"]) == (date(2026, 12, 3), date(2026, 12, 10))
        assert resumo["restante"] == 500.0

    def test_cartao_manual_fatura_fechada_quitada_passa_para_ciclo_aberto(self):
        cartao = CartaoInfo(dia_fechamento=3, dia_vencimento=10)
        itens = [
            ItemCartao(date(2026, 12, 1), -500.0),
            ItemCartao(date(2026, 12, 4), -80.0),
            ItemCartao(date(2026, 12, 4), 500.0, transferencia=True),
        ]
        resumo = resumo_cartao_sync(cartao, itens, date(2026, 12, 5))
        assert resumo["vencimento"] == date(2027, 1, 10)
        assert resumo["gasto_ciclo"] == 80.0 and resumo["restante"] == 80.0
