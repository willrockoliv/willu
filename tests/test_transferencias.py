"""Testes unitários da detecção de pagamentos de fatura (transferências entre contas próprias)."""

from datetime import date

from app.services.transferencias import (
    eh_pagamento_fatura_cartao,
    eh_pagamento_fatura_corrente,
    parear_pagamentos_sync,
)


class TestDeteccao:
    def test_lado_cartao_por_operation_type(self):
        assert eh_pagamento_fatura_cartao("Qualquer coisa", 100.0, "PAGAMENTO_FATURA")

    def test_lado_cartao_por_descricao(self):
        assert eh_pagamento_fatura_cartao("Pagamento recebido", 100.0, None)
        assert not eh_pagamento_fatura_cartao("Estorno Uber", 30.0, None)
        assert not eh_pagamento_fatura_cartao("Pagamento recebido", -30.0, None)

    def test_lado_corrente_por_palavras_chave(self):
        assert eh_pagamento_fatura_corrente("Pagamento de fatura", -150.0)
        assert eh_pagamento_fatura_corrente("PGTO FATURA CARTAO", -150.0)
        assert eh_pagamento_fatura_corrente("Pagto. fatura cartão Nubank", -150.0)
        assert not eh_pagamento_fatura_corrente("Pagamento de fatura", 150.0)
        assert not eh_pagamento_fatura_corrente("Pix enviado Fulano", -150.0)


class TestPareamento:
    def test_pareia_por_valor_e_data_proxima(self):
        cartao = [(1, date(2026, 3, 10), 200.0), (2, date(2026, 3, 12), 50.0)]
        corrente = [
            (10, date(2026, 3, 9), -200.0),
            (11, date(2026, 3, 1), -50.0),   # fora da janela de 3 dias
            (12, date(2026, 3, 14), -50.0),
            (13, date(2026, 3, 12), -51.0),  # valor diferente
        ]
        assert parear_pagamentos_sync(cartao, corrente) == {10, 12}

    def test_cada_pagamento_pareia_uma_vez_no_mais_proximo(self):
        cartao = [(1, date(2026, 3, 10), 100.0)]
        corrente = [(10, date(2026, 3, 8), -100.0), (11, date(2026, 3, 10), -100.0)]
        assert parear_pagamentos_sync(cartao, corrente) == {11}

    def test_varios_pagamentos_pequenos_mesmo_valor(self):
        cartao = [(1, date(2026, 3, 10), 30.0), (2, date(2026, 3, 11), 30.0)]
        corrente = [(10, date(2026, 3, 10), -30.0), (11, date(2026, 3, 11), -30.0), (12, date(2026, 3, 11), -30.0)]
        assert len(parear_pagamentos_sync(cartao, corrente)) == 2
