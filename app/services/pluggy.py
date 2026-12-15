import httpx
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.conta import Conta, GrupoConta, TipoConta
from app.models.regra_transferencia import RegraTransferencia
from app.models.transacao import StatusTransacao, Transacao
from app.schemas.conciliacao import LinhaExtrato
from app.services.conciliacao import _match_fuzzy
from app.services.transferencias import aplicar_regras_transferencia, eh_pagamento_fatura_cartao, marcar_transferencias

# Tipo de conta Pluggy aceito para cada tipo de subconta
TIPO_PLUGGY = {TipoConta.CORRENTE: "BANK", TipoConta.CARTAO: "CREDIT"}


class PluggyError(Exception):
    pass


def _erro_pluggy(exc: Exception) -> PluggyError:
    """PluggyError com a causa legível (status, rota e mensagem da Pluggy) para logs e painel."""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            detalhe = exc.response.json().get("message")
        except (ValueError, AttributeError):
            detalhe = None
        mensagem = f"Pluggy respondeu HTTP {exc.response.status_code} em {exc.request.url.path}"
        if detalhe:
            mensagem = f"{mensagem}: {str(detalhe)[:200]}"
        if exc.response.status_code == 404:
            mensagem += " (conexão removida ou criada com outras credenciais: reconecte o banco em Contas)"
        return PluggyError(mensagem)
    if isinstance(exc, httpx.HTTPError):
        return PluggyError(f"Falha de comunicação com a Pluggy ({exc.__class__.__name__}: {str(exc)[:200]})")
    return PluggyError(f"Resposta inesperada da Pluggy ({exc.__class__.__name__}: {str(exc)[:200]})")


class PluggyImportConflict(Exception):
    pass


class PluggyAccountNotFound(Exception):
    pass


async def criar_connect_token(client_user_id: str | None) -> str:
    settings = get_settings()
    body = {"options": {"clientUserId": client_user_id}} if client_user_id is not None else {}

    try:
        async with httpx.AsyncClient(base_url="https://api.pluggy.ai", timeout=10.0) as client:
            auth_response = await client.post(
                "/auth",
                json={"clientId": settings.PLUGGY_CLIENT_ID, "clientSecret": settings.PLUGGY_CLIENT_SECRET},
            )
            auth_response.raise_for_status()
            api_key = auth_response.json()["apiKey"]
            token_response = await client.post(
                "/connect_token", headers={"X-API-KEY": api_key}, json=body
            )
            token_response.raise_for_status()
            access_token = token_response.json()["accessToken"]
            if not isinstance(access_token, str) or not access_token:
                raise ValueError("Invalid connect token")
            return access_token
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise _erro_pluggy(exc) from exc


def _data_iso(valor) -> date | None:
    if not isinstance(valor, str) or not valor:
        return None
    try:
        return datetime.fromisoformat(valor.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _dados_cartao(account: dict) -> dict:
    """Campos do cartão a partir da conta Pluggy (CREDIT): fatura em aberto, limites e datas."""
    credit = account.get("creditData") or {}
    if not isinstance(credit, dict):
        credit = {}
    dados = {}

    def _monetario(chave, valor):
        try:
            dados[chave] = _valor_monetario(valor)
        except (ValueError, InvalidOperation):
            pass

    if account.get("balance") is not None:
        _monetario("fatura_aberta", account["balance"])
    if credit.get("creditLimit") is not None:
        _monetario("limite", credit["creditLimit"])
    if credit.get("availableCreditLimit") is not None:
        _monetario("limite_disponivel", credit["availableCreditLimit"])
    fechamento = _data_iso(credit.get("balanceCloseDate"))
    vencimento = _data_iso(credit.get("balanceDueDate"))
    if fechamento:
        dados["fatura_fechamento"] = fechamento
        dados["dia_fechamento"] = fechamento.day
    if vencimento:
        dados["fatura_vencimento"] = vencimento
        dados["dia_vencimento"] = vencimento.day
    numero = account.get("number")
    if isinstance(numero, str) and numero.strip():
        dados["final_cartao"] = numero.strip()[-4:]
    return dados


def _tipo_conta_pluggy(account: dict) -> TipoConta | None:
    if account.get("currencyCode") != "BRL":
        return None
    if account.get("type") == "BANK":
        return TipoConta.CORRENTE
    if account.get("type") == "CREDIT" and account.get("subtype", "CREDIT_CARD") == "CREDIT_CARD":
        return TipoConta.CARTAO
    return None


async def _nome_conector(get_json, item_id: str) -> str | None:
    try:
        nome = (await get_json(f"/items/{item_id}"))["connector"]["name"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return nome.strip()[:100] if isinstance(nome, str) and nome.strip() else None


async def _grupo_do_item(
    db: AsyncSession, item_id: str, nome: str, contas_existentes: list[Conta], account_ids: set[str]
) -> GrupoConta:
    """
    Grupo (conta pai) do item Pluggy: o que já tem as subcontas do item, o registrado para o item ou um novo.
    Um grupo vazio do item (criado numa reconexão) dá lugar ao grupo onde as subcontas já estão.
    """
    grupo = (await db.execute(select(GrupoConta).where(GrupoConta.pluggy_item_id == item_id))).scalar_one_or_none()
    adotivo = await _grupo_das_subcontas(db, contas_existentes, account_ids)
    if adotivo is not None and grupo is not None and adotivo.id != grupo.id:
        if (await db.execute(select(Conta.id).where(Conta.grupo_id == grupo.id).limit(1))).first():
            return grupo
        await db.delete(grupo)
        await db.flush()
        grupo = None
    if grupo is not None:
        return grupo
    if adotivo is not None:
        adotivo.pluggy_item_id = item_id
        await db.flush()
        return adotivo
    grupo = GrupoConta(nome=nome, pluggy_item_id=item_id)
    db.add(grupo)
    await db.flush()
    return grupo


async def _grupo_das_subcontas(
    db: AsyncSession, contas_existentes: list[Conta], account_ids: set[str]
) -> GrupoConta | None:
    """Grupo único das subcontas já importadas do item, se todas as subcontas Pluggy dele forem deste item."""
    grupo_ids = {c.grupo_id for c in contas_existentes if c.grupo_id}
    if len(grupo_ids) != 1:
        return None
    grupo_id = grupo_ids.pop()
    vinculadas = set((await db.execute(
        select(Conta.pluggy_account_id).where(Conta.grupo_id == grupo_id, Conta.pluggy_account_id.is_not(None))
    )).scalars().all())
    return await db.get(GrupoConta, grupo_id) if vinculadas <= account_ids else None


async def vincular_item(db: AsyncSession, conta: Conta, item_id: str) -> None:
    """
    Garante que a subconta esteja no grupo do item Pluggy: grava o item no grupo atual ou,
    se outro grupo já representa o item, move a subconta para lá e apaga o grupo antigo vazio.
    """
    if not item_id:
        return
    atual = await db.get(GrupoConta, conta.grupo_id) if conta.grupo_id else None
    if atual is not None and atual.pluggy_item_id == item_id:
        return
    destino = (await db.execute(select(GrupoConta).where(GrupoConta.pluggy_item_id == item_id))).scalar_one_or_none()
    if destino is None:
        if atual is not None and atual.pluggy_item_id is None:
            atual.pluggy_item_id = item_id
            await db.flush()
        return
    if atual is not None and atual.pluggy_item_id is not None:
        return
    conta.grupo_id = destino.id
    await db.flush()
    if atual is not None:
        restantes = (await db.execute(select(Conta.id).where(Conta.grupo_id == atual.id).limit(1))).first()
        if restantes is None:
            await db.delete(atual)
            await db.flush()


async def importar_contas(item_id: str, db: AsyncSession) -> dict[str, int]:
    """
    Importa as contas bancárias (BANK) e cartões de crédito (CREDIT) em reais de um item Pluggy,
    agrupando-as sob uma conta pai (GrupoConta) do item.
    """
    contas = {}
    ignoradas = 0
    nome_grupo = None
    orfao = None

    try:
        async with httpx.AsyncClient(base_url="https://api.pluggy.ai", timeout=10.0) as client:
            get_json = _cliente_json(client, await _autenticar(client))
            page = 1
            while True:
                data = await get_json("/accounts", {"itemId": item_id, "page": page})
                results = data["results"]
                total_pages = data["totalPages"]
                if not isinstance(results, list) or not isinstance(total_pages, int) or total_pages < 0:
                    raise ValueError("Invalid accounts response")
                for account in results:
                    tipo = _tipo_conta_pluggy(account)
                    if tipo is None:
                        ignoradas += 1
                        continue
                    account_id = account["id"]
                    name = account["name"]
                    balance = Decimal(str(account["balance"]))
                    if (not isinstance(account_id, str) or not 0 < len(account_id) <= 100
                            or not isinstance(name, str) or not name.strip()
                            or not balance.is_finite() or abs(balance) > Decimal("9999999999.99")):
                        raise ValueError("Invalid account")
                    extras = _dados_cartao(account) if tipo == TipoConta.CARTAO else {}
                    contas[account_id] = (name.strip()[:100], balance, tipo, extras)
                if page >= total_pages:
                    break
                page += 1
            if contas:
                nome_grupo = await _nome_conector(get_json, item_id)
                orfao = await _grupo_orfao(db, get_json, item_id, nome_grupo)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
        raise _erro_pluggy(exc) from exc

    if not contas:
        return {"importadas": 0, "existentes": 0, "ignoradas": ignoradas}

    revinculaveis: list[Conta] = []
    if orfao is not None:
        # Mesmo banco reconectado (a conexão antiga não existe mais na Pluggy): reaproveita o grupo e as subcontas
        orfao.pluggy_item_id = item_id
        revinculaveis = list((await db.execute(
            select(Conta).where(Conta.grupo_id == orfao.id, Conta.pluggy_account_id.is_not(None),
                                Conta.pluggy_account_id.not_in(list(contas)))
            .order_by(Conta.id)
        )).scalars().all())
        await db.flush()
    existentes = {
        c.pluggy_account_id: c for c in (await db.execute(
            select(Conta).where(Conta.pluggy_account_id.in_(contas))
        )).scalars().all()
    }
    primeira = next(iter(contas.values()))
    grupo = await _grupo_do_item(db, item_id, nome_grupo or primeira[0], list(existentes.values()), set(contas))
    novas: list[Conta] = []
    vinculadas = 0
    revinculadas = 0
    for account_id, (name, balance, tipo, extras) in contas.items():
        conta = existentes.get(account_id)
        if conta is None:
            antiga = _escolher_revinculavel(revinculaveis, tipo, extras)
            if antiga is not None:
                # Mantém histórico e data de importação: a próxima sincronização adota os lançamentos com ids novos
                revinculaveis.remove(antiga)
                antiga.pluggy_account_id = account_id
                for chave, valor in extras.items():
                    setattr(antiga, chave, valor)
                await db.flush()
                revinculadas += 1
                continue
            saldo_inicial = balance if tipo == TipoConta.CORRENTE else Decimal("0")
            conta = await _subconta_manual(db, grupo.id, tipo)
            if conta is not None:
                # Subconta cadastrada à mão no banco conectado: passa a ser a da Pluggy (mantém o nome)
                conta.pluggy_account_id = account_id
                conta.saldo_inicial = saldo_inicial
                vinculadas += 1
            else:
                conta = Conta(nome=name, grupo_id=grupo.id, tipo=tipo, saldo_inicial=saldo_inicial,
                              pluggy_account_id=account_id)
                db.add(conta)
            for chave, valor in extras.items():
                setattr(conta, chave, valor)
            await db.flush()
            novas.append(conta)
            continue
        await vincular_item(db, conta, item_id)
        for chave, valor in extras.items():
            setattr(conta, chave, valor)
    await db.flush()
    resumo = {"importadas": len(novas), "existentes": len(existentes), "ignoradas": ignoradas,
              "conta_ids": [c.id for c in novas]}
    if vinculadas:
        resumo["vinculadas"] = vinculadas
    if revinculadas:
        resumo["revinculadas"] = revinculadas
    return resumo


async def _grupo_orfao(db: AsyncSession, get_json, item_id: str, nome: str | None) -> GrupoConta | None:
    """
    Grupo de outra conexão Pluggy do mesmo banco (mesmo nome) que não existe mais na Pluggy — ex.: banco
    reconectado após trocar as credenciais. Só quando o item ainda não tem grupo e há um único candidato.
    """
    if not nome or (await db.execute(select(GrupoConta.id).where(GrupoConta.pluggy_item_id == item_id))).first():
        return None
    candidatos = [
        g for g in (await db.execute(
            select(GrupoConta).where(GrupoConta.pluggy_item_id.is_not(None)).order_by(GrupoConta.id)
        )).scalars().all()
        if g.nome.strip().casefold() == nome.strip().casefold()
    ]
    orfaos = []
    for grupo in candidatos:
        try:
            await get_json(f"/items/{grupo.pluggy_item_id}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            orfaos.append(grupo)
    return orfaos[0] if len(orfaos) == 1 else None


def _escolher_revinculavel(candidatas: list[Conta], tipo: TipoConta, extras: dict) -> Conta | None:
    """Subconta antiga do mesmo tipo (cartão: pelo final, se houver); ambíguo → None."""
    do_tipo = [c for c in candidatas if c.tipo == tipo]
    final = extras.get("final_cartao")
    if final and any(c.final_cartao == final for c in do_tipo):
        do_tipo = [c for c in do_tipo if c.final_cartao == final]
    return do_tipo[0] if len(do_tipo) == 1 else None


async def _subconta_manual(db: AsyncSession, grupo_id: int, tipo: TipoConta) -> Conta | None:
    """Subconta do grupo, do mesmo tipo, sem vínculo Pluggy e sem lançamentos (a mais antiga)."""
    return (await db.execute(
        select(Conta).where(
            Conta.grupo_id == grupo_id,
            Conta.tipo == tipo,
            Conta.pluggy_account_id.is_(None),
            ~select(Transacao.id).where(Transacao.conta_id == Conta.id).exists(),
            ~select(RegraTransferencia.id).where(RegraTransferencia.destino_id == Conta.id).exists(),
        ).order_by(Conta.id).limit(1)
    )).scalar_one_or_none()


def _valor_monetario(valor) -> Decimal:
    if isinstance(valor, bool) or not isinstance(valor, (int, float, Decimal)):
        raise ValueError("Invalid amount")
    resultado = Decimal(str(valor))
    if (not resultado.is_finite() or resultado != resultado.quantize(Decimal("0.01"))
            or abs(resultado) > Decimal("9999999999.99")):
        raise ValueError("Invalid amount")
    return resultado


JANELA_SYNC_DIAS = 10


async def _autenticar(client: httpx.AsyncClient) -> dict[str, str]:
    settings = get_settings()
    auth_response = await client.post(
        "/auth", json={"clientId": settings.PLUGGY_CLIENT_ID, "clientSecret": settings.PLUGGY_CLIENT_SECRET}
    )
    auth_response.raise_for_status()
    api_key = auth_response.json()["apiKey"]
    if not isinstance(api_key, str) or not api_key:
        raise ValueError("Invalid API key")
    return {"X-API-KEY": api_key}


def _cliente_json(client: httpx.AsyncClient, headers: dict[str, str]):
    async def get_json(path, params=None):
        response = await client.get(path, headers=headers, params=params)
        response.raise_for_status()
        return response.json(parse_float=Decimal)
    return get_json


class LancamentoPluggy(NamedTuple):
    descricao: str
    valor: Decimal  # convenção do app: negativo = saída/gasto
    data: date
    pendente: bool = False
    operation_type: str | None = None
    parcela_atual: int | None = None
    total_parcelas: int | None = None


def _parcelas(transaction: dict) -> tuple[int | None, int | None]:
    meta = transaction.get("creditCardMetadata")
    if not isinstance(meta, dict):
        return None, None
    atual, total = meta.get("installmentNumber"), meta.get("totalInstallments")
    if (isinstance(atual, int) and isinstance(total, int) and not isinstance(atual, bool)
            and not isinstance(total, bool) and 1 <= atual <= total and total > 1):
        return atual, total
    return None, None


async def _listar_transacoes(
    get_json, account_id: str, referencia: date, filtros: dict | None = None, cartao: bool = False
):
    """
    Lê /v2/transactions (cursor) e valida cada transação.
    Retorna (transacoes {id: LancamentoPluggy}, categorias {id: categoria Pluggy}, pendentes, futuras).

    Conta corrente: ignora PENDING e datas futuras (só contadas).
    Cartão: o sinal é invertido (na Pluggy, positivo = gasto); PENDING e parcelas futuras são incluídas.
    """
    transacoes = {}
    categorias = {}
    pendentes = 0
    futuras = 0
    base = {"accountId": account_id, **(filtros or {})}
    params = dict(base)
    cursors = set()
    for _ in range(1000):
        data = await get_json("/v2/transactions", params)
        if not isinstance(data["results"], list):
            raise ValueError("Invalid transactions response")
        for transaction in data["results"]:
            if transaction["accountId"] != account_id:
                raise ValueError("Invalid account")
            status = transaction["status"]
            if status == "PENDING":
                pendentes += 1
                if not cartao:
                    continue
            elif status != "POSTED":
                raise ValueError("Unsupported transaction")
            if transaction["currencyCode"] == "BRL":
                bruto = transaction["amount"]
            elif cartao and transaction.get("amountInAccountCurrency") is not None:
                bruto = transaction["amountInAccountCurrency"]
            else:
                raise ValueError("Unsupported transaction")
            instante = datetime.fromisoformat(transaction["date"].replace("Z", "+00:00"))
            if instante.tzinfo is None:
                raise ValueError("Transaction date has no timezone")
            data_operacao = instante.astimezone(timezone.utc).date()
            if data_operacao > referencia and not cartao:
                futuras += 1
                continue
            transaction_id = transaction["id"]
            descricao = transaction["description"]
            valor = _valor_monetario(bruto)
            tipo = transaction["type"]
            if (not isinstance(transaction_id, str) or not 0 < len(transaction_id) <= 100
                    or not isinstance(descricao, str) or not descricao.strip()
                    or tipo not in ("DEBIT", "CREDIT")
                    or (not cartao and ((tipo == "DEBIT" and valor > 0) or (tipo == "CREDIT" and valor < 0)))
                    or transaction_id in transacoes):
                raise ValueError("Invalid transaction")
            operation_type = transaction.get("operationType")
            parcela, total = _parcelas(transaction) if cartao else (None, None)
            transacoes[transaction_id] = LancamentoPluggy(
                descricao.strip()[:255], -valor if cartao else valor, data_operacao,
                status == "PENDING", operation_type if isinstance(operation_type, str) else None,
                parcela, total,
            )
            categoria = transaction.get("category")
            if isinstance(categoria, str) and categoria.strip():
                categorias[transaction_id] = categoria.strip()[:100]

        next_page = data["next"]
        if next_page is None:
            break
        if not isinstance(next_page, str) or not next_page.startswith("?") or "#" in next_page:
            raise ValueError("Invalid cursor")
        query = httpx.QueryParams(next_page[1:])
        chaves = set(query.keys())
        if (not {"accountId", "after"} <= chaves or not chaves <= set(base) | {"after"}
                or len(query.multi_items()) != len(chaves)
                or any(query[chave] != str(base[chave]) for chave in chaves - {"after"})
                or not query["after"] or query["after"] in cursors):
            raise ValueError("Invalid cursor")
        cursors.add(query["after"])
        params = {**base, "after": query["after"]}
    else:
        raise ValueError("Too many pages")
    return transacoes, categorias, pendentes, futuras


def _nova_transacao(
    conta: Conta, transaction_id: str, lanc: LancamentoPluggy, referencia: date, categoria_banco: str | None = None
) -> Transacao:
    """Transação a partir de um lançamento Pluggy: futura = Projetada; cartão marca pagamento de fatura."""
    executada = lanc.data <= referencia
    return Transacao(
        conta_id=conta.id, descricao=lanc.descricao, descricao_banco=lanc.descricao,
        valor_previsto=lanc.valor, valor_realizado=lanc.valor if executada else None,
        data_vencimento=lanc.data, data_pagamento=lanc.data if executada else None,
        status=StatusTransacao.EXECUTADA if executada else StatusTransacao.PROJETADA,
        pluggy_transaction_id=transaction_id, pluggy_pendente=lanc.pendente, categoria_banco=categoria_banco,
        parcela_atual=lanc.parcela_atual, total_parcelas=lanc.total_parcelas,
        transferencia=conta.is_cartao and eh_pagamento_fatura_cartao(
            lanc.descricao, float(lanc.valor), lanc.operation_type
        ),
    )


def _validar_account(account: dict, conta: Conta, account_id: str) -> None:
    esperado = TIPO_PLUGGY[conta.tipo]
    if account["id"] != account_id or account["type"] != esperado or account["currencyCode"] != "BRL":
        if conta.is_cartao:
            raise PluggyImportConflict("Conta Pluggy deve ser cartao de credito e em reais")
        raise PluggyImportConflict("Conta Pluggy deve ser bancaria e em reais")


def _aplicar_dados_cartao(conta: Conta, account: dict) -> None:
    for chave, valor in _dados_cartao(account).items():
        setattr(conta, chave, valor)


async def importar_transacoes_demo(conta_id: int, db: AsyncSession) -> dict:
    result = await db.execute(select(Conta).where(Conta.id == conta_id).with_for_update())
    conta = result.scalar_one_or_none()
    if conta is None:
        raise PluggyAccountNotFound
    if not conta.pluggy_account_id:
        raise PluggyImportConflict("Conta sem vinculo Pluggy")
    if conta.pluggy_importacao_data:
        raise PluggyImportConflict("Transacoes ja importadas")
    if (await db.execute(select(Transacao.id).where(Transacao.conta_id == conta_id).limit(1))).first():
        raise PluggyImportConflict("Conta possui lancamentos existentes")

    account_id = conta.pluggy_account_id
    try:
        if str(UUID(account_id)) != account_id:
            raise ValueError("Invalid account identifier")
    except (ValueError, TypeError, AttributeError) as exc:
        raise PluggyImportConflict("Identificador de conta Pluggy invalido") from exc
    referencia = datetime.now(timezone.utc).date()
    try:
        async with httpx.AsyncClient(base_url="https://api.pluggy.ai", timeout=10.0) as client:
            get_json = _cliente_json(client, await _autenticar(client))

            account = await get_json(f"/accounts/{account_id}")
            _validar_account(account, conta, account_id)
            item_id = account["itemId"]
            item_id = str(UUID(item_id))
            item = await get_json(f"/items/{item_id}")
            if item["status"] != "UPDATED" or item["executionStatus"] != "SUCCESS" or not item["lastUpdatedAt"]:
                raise PluggyImportConflict("Conexao ainda nao sincronizada")
            saldo = _valor_monetario(account["balance"])
            if not account["updatedAt"]:
                raise ValueError("Missing account update time")

            transacoes, categorias, pendentes, futuras = await _listar_transacoes(
                get_json, account_id, referencia, cartao=conta.is_cartao
            )

            account_after = await get_json(f"/accounts/{account_id}")
            item_after = await get_json(f"/items/{item_id}")
            if (account_after["id"] != account_id or account_after["itemId"] != item_id
                    or account_after["type"] != account["type"] or account_after["currencyCode"] != "BRL"
                    or account_after["updatedAt"] != account["updatedAt"]
                    or _valor_monetario(account_after["balance"]) != saldo
                    or item_after["lastUpdatedAt"] != item["lastUpdatedAt"]
                    or item_after["status"] != "UPDATED" or item_after["executionStatus"] != "SUCCESS"):
                raise PluggyImportConflict("Dados alterados durante a importacao; tente novamente")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
        raise _erro_pluggy(exc) from exc

    if not transacoes:
        return {"importadas": 0, "pendentes": pendentes, "futuras": futuras}
    if conta.is_cartao:
        # Cartão não tem saldo de caixa: a fatura em aberto fica em fatura_aberta
        saldo_inicial = Decimal(str(conta.saldo_inicial or 0))
    else:
        saldo_inicial = saldo - sum((lanc.valor for lanc in transacoes.values()), Decimal("0"))
    try:
        _valor_monetario(saldo_inicial)
    except (ValueError, InvalidOperation) as exc:
        raise _erro_pluggy(exc) from exc
    historico_inicio = min(lanc.data for lanc in transacoes.values())
    result = await db.execute(
        update(Conta).where(
            Conta.id == conta_id,
            Conta.pluggy_importacao_data.is_(None),
            ~select(Transacao.id).where(Transacao.conta_id == conta_id).exists(),
        ).values(
            saldo_inicial=saldo_inicial,
            pluggy_importacao_data=referencia,
            pluggy_historico_inicio=historico_inicio,
        )
    )
    if result.rowcount != 1:
        raise PluggyImportConflict("Conta ja importada ou possui lancamentos existentes")
    await vincular_item(db, conta, item_id)
    if conta.is_cartao:
        _aplicar_dados_cartao(conta, account)
    criadas = [
        _nova_transacao(conta, tid, lanc, referencia, categorias.get(tid)) for tid, lanc in transacoes.items()
    ]
    db.add_all(criadas)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise PluggyImportConflict("Transacoes ja cadastradas") from exc
    transferencias = sum(1 for t in criadas if t.transferencia)
    transferencias += await marcar_transferencias(db, {t.id for t in criadas})
    await aplicar_regras_transferencia(db, conta_id)
    resumo = {"importadas": len(transacoes), "pendentes": pendentes, "futuras": futuras}
    if transferencias:
        resumo["transferencias"] = transferencias
    return resumo


async def _substituir_pendentes(
    db: AsyncSession, conta: Conta, transacoes: dict[str, LancamentoPluggy], desde: date
) -> dict[tuple[str, Decimal], tuple]:
    """
    Remove lançamentos pendentes do cartão que sumiram da Pluggy na janela (viraram POSTED com outro id
    ou foram cancelados). Devolve {(descricao, valor): (categoria_id, confianca, transferencia)} para que a
    versão postada herde a classificação.
    """
    sumidas = (await db.execute(
        select(Transacao).where(
            Transacao.conta_id == conta.id,
            Transacao.pluggy_pendente.is_(True),
            Transacao.data_vencimento >= desde,
            Transacao.pluggy_transaction_id.is_not(None),
            Transacao.pluggy_transaction_id.not_in(list(transacoes) or [""]),
        )
    )).scalars().all()
    herdar = {}
    for t in sumidas:
        if t.categoria_id is not None or t.transferencia:
            chave = (t.descricao_banco or t.descricao, Decimal(str(t.valor_previsto)).quantize(Decimal("0.01")))
            herdar[chave] = (t.categoria_id, t.categoria_confianca, t.transferencia)
        await db.delete(t)
    if sumidas:
        await db.flush()
    return herdar


async def _atualizar_existentes(db: AsyncSession, transacoes: dict[str, LancamentoPluggy], referencia: date) -> None:
    """Lançamentos do cartão já gravados: pendente → postado e projetada → executada quando a data chega."""
    ids = list(transacoes)
    for inicio in range(0, len(ids), 500):
        for t in (await db.execute(
            select(Transacao).where(Transacao.pluggy_transaction_id.in_(ids[inicio:inicio + 500]))
        )).scalars().all():
            lanc = transacoes[t.pluggy_transaction_id]
            t.pluggy_pendente = lanc.pendente
            if t.status == StatusTransacao.PROJETADA and lanc.data <= referencia:
                t.status = StatusTransacao.EXECUTADA
                t.valor_realizado = lanc.valor
                t.data_pagamento = lanc.data
            elif t.status == StatusTransacao.PROJETADA:
                t.valor_previsto = lanc.valor
                t.data_vencimento = lanc.data


async def sincronizar_conta(
    conta_id: int, db: AsyncSession, agora: datetime | None = None
) -> tuple[dict, list[tuple[Transacao, str | None]]]:
    """
    Sincronização incremental de uma conta já importada.
    - Lê transações desde (última sync − JANELA_SYNC_DIAS), ignorando as já gravadas (pluggy_transaction_id).
    - Se casar com uma Projetada (fuzzy data/valor), executa a projetada mantendo a categoria dela.
    - Conta corrente: ajusta saldo_inicial para o saldo calculado bater com o saldo do banco.
    - Cartão: atualiza fatura/limites, substitui pendentes que mudaram de id e marca pagamentos de fatura.
    Retorna (resumo, [(transacao_nova, categoria_pluggy)]) — as novas ficam sem categoria para a IA
    (transferências ficam de fora).
    """
    agora = agora or datetime.now(timezone.utc)
    result = await db.execute(select(Conta).where(Conta.id == conta_id).with_for_update())
    conta = result.scalar_one_or_none()
    if conta is None:
        raise PluggyAccountNotFound
    if not conta.pluggy_account_id or not conta.pluggy_importacao_data:
        raise PluggyImportConflict("Conta sem importacao inicial")
    account_id = conta.pluggy_account_id
    try:
        if str(UUID(account_id)) != account_id:
            raise ValueError("Invalid account identifier")
    except (ValueError, TypeError, AttributeError) as exc:
        raise PluggyImportConflict("Identificador de conta Pluggy invalido") from exc

    referencia = agora.astimezone(timezone.utc).date()
    ultima = conta.pluggy_ultima_sync.date() if conta.pluggy_ultima_sync else conta.pluggy_importacao_data
    desde = ultima - timedelta(days=JANELA_SYNC_DIAS)
    try:
        async with httpx.AsyncClient(base_url="https://api.pluggy.ai", timeout=10.0) as client:
            get_json = _cliente_json(client, await _autenticar(client))
            account = await get_json(f"/accounts/{account_id}")
            _validar_account(account, conta, account_id)
            saldo = _valor_monetario(account["balance"])
            transacoes, categorias, pendentes, futuras = await _listar_transacoes(
                get_json, account_id, referencia, {"dateFrom": desde.isoformat()}, cartao=conta.is_cartao
            )
            account_after = await get_json(f"/accounts/{account_id}")
            if (account_after["updatedAt"] != account["updatedAt"]
                    or _valor_monetario(account_after["balance"]) != saldo):
                raise PluggyImportConflict("Dados alterados durante a sincronizacao; tente novamente")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
        raise _erro_pluggy(exc) from exc

    item_id = account.get("itemId")
    if isinstance(item_id, str):
        await vincular_item(db, conta, item_id)

    herdar = {}
    if conta.is_cartao:
        herdar = await _substituir_pendentes(db, conta, transacoes, desde)
        await _atualizar_existentes(db, transacoes, referencia)

    ids = list(transacoes)
    existentes = set()
    for inicio in range(0, len(ids), 500):
        existentes |= set((await db.execute(
            select(Transacao.pluggy_transaction_id).where(Transacao.pluggy_transaction_id.in_(ids[inicio:inicio + 500]))
        )).scalars().all())

    # Completa a categoria do banco nas já gravadas (importadas antes de ela ser persistida)
    for transaction_id in sorted(existentes & categorias.keys()):
        await db.execute(
            update(Transacao).where(
                Transacao.pluggy_transaction_id == transaction_id, Transacao.categoria_banco.is_(None)
            ).values(categoria_banco=categorias[transaction_id])
        )

    novas: list[tuple[Transacao, str | None]] = []
    criadas: list[Transacao] = []
    conciliadas = 0
    adotadas = 0
    antigas = await _antigas_sem_id_atual(db, conta_id, desde, transacoes)
    pendentes_gravar = sorted(
        ((tid, lanc) for tid, lanc in transacoes.items() if tid not in existentes),
        key=lambda item: (item[1].data, item[0]),
    )
    try:
        for transaction_id, lanc in pendentes_gravar:
            mesmas = antigas.get(_chave_lancamento(lanc.data, lanc.valor, lanc.descricao))
            if mesmas:
                antiga = mesmas.pop(0)
                antiga.pluggy_transaction_id = transaction_id
                antiga.pluggy_pendente = lanc.pendente
                adotadas += 1
                await db.flush()
                continue
            herdado = herdar.pop((lanc.descricao, lanc.valor), None)
            # Pendentes não conciliam com projetadas do usuário: podem sumir/trocar de id e seriam apagadas
            if not lanc.pendente and lanc.data <= referencia:
                sugestao = await _match_fuzzy(
                    db, LinhaExtrato(data=lanc.data, descricao=lanc.descricao, valor=float(lanc.valor)), conta_id
                )
                projetada = await db.get(Transacao, sugestao.transacao_id) if sugestao and sugestao.transacao_id else None
                if (projetada is not None and projetada.pluggy_transaction_id is None
                        and (projetada.valor_previsto < 0) == (lanc.valor < 0)):
                    projetada.status = StatusTransacao.EXECUTADA
                    projetada.valor_realizado = lanc.valor
                    projetada.data_pagamento = lanc.data
                    projetada.descricao_banco = lanc.descricao
                    projetada.pluggy_transaction_id = transaction_id
                    projetada.pluggy_pendente = False
                    projetada.categoria_banco = categorias.get(transaction_id)
                    conciliadas += 1
                    await db.flush()
                    continue
            transacao = _nova_transacao(conta, transaction_id, lanc, referencia, categorias.get(transaction_id))
            if herdado is not None:
                transacao.categoria_id, transacao.categoria_confianca, transacao.transferencia = herdado
            db.add(transacao)
            criadas.append(transacao)
            novas.append((transacao, categorias.get(transaction_id)))
        await db.flush()
    except IntegrityError as exc:
        raise PluggyImportConflict("Transacoes ja cadastradas") from exc

    transferencias = sum(1 for t in criadas if t.transferencia)
    if criadas:
        transferencias += await marcar_transferencias(db, {t.id for t in criadas})
    await aplicar_regras_transferencia(db, conta_id)
    novas = [(t, cat) for t, cat in novas if not t.transferencia and t.categoria_id is None]

    if conta.is_cartao:
        _aplicar_dados_cartao(conta, account)
    else:
        soma = (await db.execute(
            select(func.coalesce(func.sum(func.coalesce(Transacao.valor_realizado, Transacao.valor_previsto)), 0)).where(
                Transacao.conta_id == conta_id,
                Transacao.status == StatusTransacao.EXECUTADA,
                func.coalesce(Transacao.data_pagamento, Transacao.data_vencimento) <= referencia,
            )
        )).scalar_one()
        try:
            saldo_inicial = _valor_monetario(saldo - Decimal(str(soma)).quantize(Decimal("0.01")))
        except (ValueError, InvalidOperation) as exc:
            raise _erro_pluggy(exc) from exc
        conta.saldo_inicial = saldo_inicial
    conta.pluggy_ultima_sync = agora
    await db.flush()
    resumo = {
        "conta_id": conta_id, "conta": conta.nome, "novas": len(novas), "conciliadas": conciliadas,
        "pendentes": pendentes, "futuras": futuras, "saldo_banco": float(saldo),
    }
    if transferencias:
        resumo["transferencias"] = transferencias
    if adotadas:
        resumo["adotadas"] = adotadas
    return resumo, novas


def _chave_lancamento(data: date, valor, descricao: str) -> tuple:
    return data, Decimal(str(valor)).quantize(Decimal("0.01")), descricao


async def _antigas_sem_id_atual(
    db: AsyncSession, conta_id: int, desde: date, transacoes: dict[str, LancamentoPluggy]
) -> dict[tuple, list[Transacao]]:
    """
    Lançamentos Pluggy gravados na janela cujo id não veio mais (ex.: banco reconectado gera ids novos),
    por (data, valor, descrição do banco) — o mesmo lançamento com id novo é adotado em vez de duplicado.
    """
    competencia = func.coalesce(Transacao.data_pagamento, Transacao.data_vencimento)
    candidatas = (await db.execute(
        select(Transacao).where(
            Transacao.conta_id == conta_id, Transacao.pluggy_transaction_id.is_not(None), competencia >= desde,
        ).order_by(Transacao.id)
    )).scalars().all()
    antigas: dict[tuple, list[Transacao]] = {}
    for t in candidatas:
        if t.pluggy_transaction_id in transacoes:
            continue
        valor = t.valor_realizado if t.valor_realizado is not None else t.valor_previsto
        chave = _chave_lancamento(t.data_pagamento or t.data_vencimento, valor, t.descricao_banco or t.descricao)
        antigas.setdefault(chave, []).append(t)
    return antigas
