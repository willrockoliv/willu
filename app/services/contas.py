"""
Contas pai (GrupoConta) e subcontas (conta corrente / cartão de crédito).

Regras:
- Criar conta sem pai cria o pai com o nome informado; a subconta recebe o nome do tipo.
- Contas pai que ficam sem subcontas (exclusão/movimentação) são removidas.
"""

from collections.abc import Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.conta import Conta, GrupoConta, TipoConta
from app.models.regra_transferencia import RegraTransferencia, TransferenciaAutomatica
from app.models.transacao import Transacao

CAMPOS_CARTAO = ("limite", "dia_fechamento", "dia_vencimento")


def _numero(valor, tipo=float):
    if valor is None or str(valor).strip() == "":
        return None
    return tipo(str(valor).replace(",", "."))


def _dia(valor) -> int | None:
    dia = _numero(valor, int)
    if dia is not None and not 1 <= dia <= 31:
        raise ValueError("Dia deve estar entre 1 e 31")
    return dia


def dados_conta_form_sync(form: Mapping) -> dict:
    """Converte o formulário em campos da subconta (apenas os presentes; vazio vira None)."""
    dados: dict = {}
    if form.get("nome"):
        dados["nome"] = str(form["nome"]).strip()
    if form.get("tipo"):
        dados["tipo"] = TipoConta(form["tipo"])
    if form.get("grupo_id"):
        dados["grupo_id"] = int(form["grupo_id"])
    if "saldo_inicial" in form and str(form["saldo_inicial"]).strip() != "":
        dados["saldo_inicial"] = _numero(form["saldo_inicial"])
    if "limite" in form:
        dados["limite"] = _numero(form["limite"])
    for campo in ("dia_fechamento", "dia_vencimento"):
        if campo in form:
            dados[campo] = _dia(form[campo])
    return dados


async def listar_grupos(db: AsyncSession) -> list[GrupoConta]:
    """Todas as contas pai (inclusive vazias) com subcontas carregadas."""
    return list((await db.execute(
        select(GrupoConta).options(selectinload(GrupoConta.contas)).order_by(GrupoConta.nome, GrupoConta.id)
    )).scalars().all())


async def _remover_grupo_se_vazio(db: AsyncSession, grupo_id: int | None) -> None:
    if grupo_id is None:
        return
    resta = (await db.execute(select(Conta.id).where(Conta.grupo_id == grupo_id).limit(1))).first()
    if not resta:
        grupo = await db.get(GrupoConta, grupo_id)
        if grupo:
            await db.delete(grupo)
            await db.flush()


async def criar_grupo(db: AsyncSession, nome: str) -> GrupoConta:
    grupo = GrupoConta(nome=nome.strip())
    db.add(grupo)
    await db.flush()
    return grupo


async def criar_conta(db: AsyncSession, dados: dict) -> Conta:
    """Cria subconta; sem `grupo_id`, cria o pai com `nome` e a subconta com o nome do tipo."""
    tipo = dados.get("tipo", TipoConta.CORRENTE)
    grupo_id = dados.get("grupo_id")
    if grupo_id is not None and await db.get(GrupoConta, grupo_id) is None:
        raise LookupError("Conta pai não encontrada")
    if grupo_id is None:
        grupo = await criar_grupo(db, dados["nome"])
        grupo_id, nome = grupo.id, tipo.value
    else:
        nome = dados.get("nome") or tipo.value
    conta = Conta(
        grupo_id=grupo_id,
        nome=nome,
        tipo=tipo,
        saldo_inicial=0.0 if tipo == TipoConta.CARTAO else dados.get("saldo_inicial") or 0.0,
        **({k: dados.get(k) for k in CAMPOS_CARTAO} if tipo == TipoConta.CARTAO else {}),
    )
    db.add(conta)
    await db.flush()
    return conta


async def atualizar_conta(db: AsyncSession, conta: Conta, dados: dict) -> Conta:
    """Atualiza nome/saldo/dados do cartão e move de pai (removendo o pai antigo se ficar vazio)."""
    grupo_antigo = conta.grupo_id
    novo_grupo = dados.get("grupo_id")
    if novo_grupo is not None and novo_grupo != grupo_antigo:
        if await db.get(GrupoConta, novo_grupo) is None:
            raise LookupError("Conta pai não encontrada")
        conta.grupo_id = novo_grupo
    if dados.get("nome"):
        conta.nome = dados["nome"]
    if dados.get("saldo_inicial") is not None and not conta.is_cartao:
        conta.saldo_inicial = dados["saldo_inicial"]
    if conta.is_cartao:
        for campo in CAMPOS_CARTAO:
            if campo in dados:
                setattr(conta, campo, dados[campo])
    await db.flush()
    if conta.grupo_id != grupo_antigo:
        await _remover_grupo_se_vazio(db, grupo_antigo)
    return conta


async def excluir_conta(db: AsyncSession, conta: Conta) -> None:
    await _validar_exclusao_conta(db, conta)
    grupo_id = conta.grupo_id
    await db.delete(conta)
    await db.flush()
    await _remover_grupo_se_vazio(db, grupo_id)


async def excluir_grupo(db: AsyncSession, grupo: GrupoConta) -> None:
    """Remove a conta pai com todas as subcontas (e suas transações)."""
    contas = list((await db.execute(select(Conta).where(Conta.grupo_id == grupo.id))).scalars())
    for conta in contas:
        await _validar_exclusao_conta(db, conta)
    for conta in contas:
        await db.delete(conta)
    await db.flush()
    await db.delete(grupo)
    await db.flush()


async def _validar_exclusao_conta(db: AsyncSession, conta: Conta) -> None:
    regra = (await db.execute(select(RegraTransferencia.id).where(
        (RegraTransferencia.origem_id == conta.id) | (RegraTransferencia.destino_id == conta.id)
    ).limit(1))).first()
    vinculo = (await db.execute(select(TransferenciaAutomatica.id).join(
        Transacao, (Transacao.id == TransferenciaAutomatica.origem_id) | (Transacao.id == TransferenciaAutomatica.destino_id)
    ).where(Transacao.conta_id == conta.id).limit(1))).first()
    if regra or vinculo:
        raise ValueError("Remova as regras e as transações de origem das transferências automáticas antes de excluir a conta.")


async def listar_contas(db: AsyncSession) -> list[Conta]:
    """Subcontas ordenadas por conta pai, com o pai carregado (para `nome_completo` em selects)."""
    return list((await db.execute(
        select(Conta)
        .outerjoin(GrupoConta, Conta.grupo_id == GrupoConta.id)
        .options(selectinload(Conta.grupo))
        .order_by(GrupoConta.nome, Conta.id)
    )).scalars().all())
