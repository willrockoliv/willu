"""Sugestões de projeção da IA: candidatos do histórico, memória de decisões, curadoria do modelo e tools do chat."""

import json
from datetime import date, datetime, timezone

import pytest

from app.models.conta import Conta
from app.models.projecao import FrequenciaProjecao, StatusSugestao, SugestaoProjecao
from app.models.transacao import StatusTransacao, Transacao
from app.services import chat_tools
from app.services.sugestoes_projecao import (
    aplicar_curadoria_sync, candidatos_sync, filtrar_por_memoria_sync, gerar_sugestoes, inicio_restante_sync,
)
from tests.test_chat_tools import ollama_mock  # noqa: F401

HOJE = date(2026, 12, 15)


def _t(dia: date, valor: float, descricao: str, natureza: str | None = "Esporádica", conta_id: int = 1, **extra) -> dict:
    return {"data": dia, "valor": valor, "descricao": descricao, "conta_id": conta_id, "conta": "Nubank",
            "categoria_id": 5 if natureza else None, "categoria_nome": "Outros" if natureza else None,
            "natureza": natureza, "transferencia": False, "virtual": False, **extra}


class TestCandidatos:
    def test_anual(self):
        candidatos = candidatos_sync([_t(date(2025, 1, 21), -1742.0, "IPVA"), _t(date(2026, 1, 19), -1792.0, "IPVA")], HOJE)
        assert [(c["tipo"], c["chave"], c["valor"], c["frequencia"], c["data_inicio"]) for c in candidatos] == [
            ("anual", "anual:1:ipva", -1792.0, "Anual", date(2027, 1, 19)),
        ]
        assert "jan/2025, jan/2026" in candidatos[0]["justificativa"]

    def test_mensal_em_categoria_nao_projetada(self):
        historico = [_t(date(2026, m, 18), -55.9, "Netflix", None) for m in (9, 10, 11)]
        [candidato] = candidatos_sync(historico, HOJE)
        assert (candidato["tipo"], candidato["data_inicio"], candidato["categoria_id"]) == ("mensal", date(2026, 12, 18), None)
        assert "sem categoria" in candidato["justificativa"]

    @pytest.mark.parametrize("historico", [
        [_t(date(2026, m, 18), -55.9, "Netflix", "Fixa") for m in (9, 10, 11)],
        [_t(date(2026, m, 18), -55.9, "Netflix", transferencia=True) for m in (9, 10, 11)],
        [_t(date(2026, m, d), -30.0, "iFood") for m in (9, 10, 11) for d in (3, 10, 17)],
        [_t(date(2026, m, 18), v, "Uber") for m, v in ((9, -20.0), (10, -80.0), (11, -35.0))],
        [_t(date(2025, 1, 20), -2400.0, "IPVA", "Variável"), _t(date(2026, 1, 20), -2400.0, "IPVA", "Variável")],
    ], ids=["fixa_ja_projetada", "transferencia", "compras_frequentes", "valor_instavel", "anual_ja_na_media"])
    def test_sem_candidato(self, historico):
        assert candidatos_sync(historico, HOJE) == []

    def test_parcelas_sem_serie(self):
        historico = [_t(date(2026, 11, 20), -250.0, "Notebook 3/10", parcela_atual=3, total_parcelas=10)]
        [candidato] = candidatos_sync(historico, HOJE)
        assert (candidato["tipo"], candidato["descricao"], candidato["repeticoes"], candidato["data_inicio"]) == (
            "parcelas", "Notebook", 7, date(2026, 12, 20),
        )


@pytest.mark.parametrize("data, frequencia, repeticoes, esperado", [
    (date(2026, 12, 20), "Mensal", 7, (date(2026, 12, 20), 7)),
    (date(2026, 10, 20), "Mensal", 7, (date(2026, 12, 20), 5)),
    (date(2026, 5, 20), "Mensal", 3, (None, 0)),
    (date(2026, 1, 19), "Anual", None, (date(2027, 1, 19), None)),
    (date(2026, 12, 1), "Única", None, (None, 0)),
], ids=["futura", "parcelas_atrasadas_encurtam", "parcelas_acabaram", "anual_avanca", "unica_passou"])
def test_inicio_restante_ao_aprovar(data, frequencia, repeticoes, esperado):
    assert inicio_restante_sync(data, frequencia, repeticoes, HOJE) == esperado


class TestMemoria:
    CANDIDATO = {"chave": "anual:1:ipva", "conta_id": 1, "descricao": "IPVA", "valor": -1850.0}

    def _decisao(self, motivo=None, valor=-1800.0, decidido_em=date(2026, 12, 1), status="Reprovada"):
        return {"chave": "anual:1:ipva", "status": status, "motivo_codigo": motivo, "motivo": "Motivo",
                "valor": valor, "decidido_em": decidido_em, "titulo": "IPVA"}

    def test_sem_memoria_aceita(self):
        assert filtrar_por_memoria_sync([self.CANDIDATO], [], set(), HOJE) == ([self.CANDIDATO], [])

    @pytest.mark.parametrize("decisao, aceito", [
        ({"status": "Pendente"}, False),
        ({"status": "Aprovada"}, False),
        ({"motivo": "valor_errado"}, False),
        ({"motivo": "valor_errado", "valor": -1000.0}, True),
        ({"motivo": "ja_projetado", "decidido_em": date(2026, 5, 1)}, True),
        ({"motivo": "nao_repete", "valor": -1000.0, "decidido_em": date(2025, 1, 1)}, False),
        ({"motivo": "cancelado", "decidido_em": date(2025, 1, 1)}, False),
    ])
    def test_decisoes_anteriores(self, decisao, aceito):
        aceitos, bloqueados = filtrar_por_memoria_sync([self.CANDIDATO], [self._decisao(**decisao)], set(), HOJE)
        assert bool(aceitos) is aceito
        assert bool(bloqueados) is (not aceito and decisao.get("status", "Reprovada") == "Reprovada")

    def test_ja_incluida_manualmente(self):
        aceitos, _ = filtrar_por_memoria_sync([self.CANDIDATO], [], {(1, "ipva")}, HOJE)
        assert aceitos == []


class TestCuradoria:
    CANDIDATOS = [{"titulo": f"C{i}", "justificativa": f"J{i}"} for i in range(1, 8)]

    @pytest.mark.parametrize("resposta", ["não é json", '{"outra": []}', ""])
    def test_resposta_invalida(self, resposta):
        assert aplicar_curadoria_sync(self.CANDIDATOS, resposta) is None

    def test_valida_ids_e_limita(self):
        itens = [{"id": 2, "titulo": " IPVA 2027 ", "justificativa": ""}, {"id": 2}, {"id": 99}, {"id": "x"}]
        itens += [{"id": i} for i in (1, 3, 4, 5, 6, 7)]
        escolhidos = aplicar_curadoria_sync(self.CANDIDATOS, "ok: " + json.dumps({"sugestoes": itens}))
        assert [(c["titulo"], c["justificativa"]) for c in escolhidos] == [
            ("IPVA 2027", "J2"), ("C1", "J1"), ("C3", "J3"), ("C4", "J4"), ("C5", "J5"),
        ]


async def _seed_ipva(db):
    db.add(Conta(id=1, nome="Nubank", saldo_inicial=0))
    for dia, valor in ((date(2025, 1, 21), -1742), (date(2026, 1, 19), -1792)):
        db.add(Transacao(conta_id=1, descricao="IPVA", valor_previsto=valor, valor_realizado=valor,
                         data_vencimento=dia, data_pagamento=dia, status=StatusTransacao.EXECUTADA))
    await db.commit()


class TestGerarSugestoes:
    async def test_modelo_escolhe_titula_e_recebe_memoria(self, db_session, ollama_mock):
        corpos, respostas = ollama_mock
        await _seed_ipva(db_session)
        db_session.add(SugestaoProjecao(
            chave="mensal:1:uber", tipo="mensal", conta_id=1, descricao="Uber", titulo="Uber", justificativa="",
            valor=-320, frequencia=FrequenciaProjecao.MENSAL, data_inicio=date(2026, 6, 1), evidencias=[],
            status=StatusSugestao.REPROVADA, motivo_codigo="ja_projetado", decidido_em=datetime(2026, 12, 1, tzinfo=timezone.utc),
        ))
        await db_session.commit()
        resposta = {"sugestoes": [{"id": 1, "titulo": "IPVA 2027", "justificativa": "Pago todo janeiro."}]}
        respostas.append([{"message": {"content": json.dumps(resposta)}, "done": True}])

        resultado = await gerar_sugestoes(db_session, None, HOJE)
        [nova] = resultado["novas"]
        assert (nova.titulo, nova.justificativa, nova.status, resultado["analisou_ia"]) == (
            "IPVA 2027", "Pago todo janeiro.", StatusSugestao.PENDENTE, True,
        )
        assert corpos[0]["format"] == "json"
        dados = json.loads(corpos[0]["messages"][1]["content"])
        assert dados["decisoes_anteriores"][0]["motivo"] == "Já está projetado"
        assert dados["candidatos"][0]["valor"] == -1792.0

        assert (await gerar_sugestoes(db_session, None, HOJE))["novas"] == []

    async def test_sem_ollama_usa_candidatos_com_aviso(self, db_session):
        await _seed_ipva(db_session)
        resultado = await gerar_sugestoes(db_session, [1], HOJE)
        assert [s.titulo for s in resultado["novas"]] == ["IPVA"]
        assert resultado["analisou_ia"] is False and "sem análise" in resultado["aviso"]


class TestToolsDoChat:
    async def test_sugerir_projecoes_e_consultar_decisoes(self, db_session):
        await _seed_ipva(db_session)
        r = json.loads(await chat_tools.executar(db_session, "sugerir_projecoes", {"conta": "nubank"}, HOJE))
        assert [s["titulo"] for s in r["novas_sugestoes"]] == ["IPVA"] and r["pendentes_total"] == 1
        assert "../?painel=projecoes" in r["observacao"]

        sugestao = await db_session.get(SugestaoProjecao, 1)
        sugestao.status, sugestao.motivo_codigo = StatusSugestao.REPROVADA, "nao_repete"
        await db_session.commit()
        r = json.loads(await chat_tools.executar(db_session, "sugerir_projecoes", {}, HOJE))
        assert r["novas_sugestoes"] == [] and r["nao_sugeridas_por_decisoes_anteriores"] == [
            {"titulo": "IPVA", "motivo": "Não se repete"},
        ]
        r = json.loads(await chat_tools.executar(db_session, "consultar_decisoes_projecao", {}, HOJE))
        assert [(d["titulo"], d["decisao"], d["motivo"]) for d in r["decisoes"]] == [("IPVA", "Reprovada", "Não se repete")]
