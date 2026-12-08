import httpx
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.conta import Conta
from app.models.transacao import StatusTransacao, Transacao


class PluggyError(Exception):
    pass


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
        raise PluggyError from exc


async def importar_contas(item_id: str, db: AsyncSession) -> dict[str, int]:
    settings = get_settings()
    contas = {}
    ignoradas = 0

    try:
        async with httpx.AsyncClient(base_url="https://api.pluggy.ai", timeout=10.0) as client:
            auth_response = await client.post(
                "/auth",
                json={"clientId": settings.PLUGGY_CLIENT_ID, "clientSecret": settings.PLUGGY_CLIENT_SECRET},
            )
            auth_response.raise_for_status()
            api_key = auth_response.json()["apiKey"]
            page = 1
            while True:
                response = await client.get(
                    "/accounts", headers={"X-API-KEY": api_key},
                    params={"itemId": item_id, "type": "BANK", "page": page},
                )
                response.raise_for_status()
                data = response.json()
                results = data["results"]
                total_pages = data["totalPages"]
                if not isinstance(results, list) or not isinstance(total_pages, int) or total_pages < 0:
                    raise ValueError("Invalid accounts response")
                for account in results:
                    if account.get("type") != "BANK" or account.get("currencyCode") != "BRL":
                        ignoradas += 1
                        continue
                    account_id = account["id"]
                    name = account["name"]
                    balance = Decimal(str(account["balance"]))
                    if (not isinstance(account_id, str) or not 0 < len(account_id) <= 100
                            or not isinstance(name, str) or not name.strip()
                            or not balance.is_finite() or abs(balance) > Decimal("9999999999.99")):
                        raise ValueError("Invalid account")
                    contas[account_id] = (name.strip()[:100], balance)
                if page >= total_pages:
                    break
                page += 1
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
        raise PluggyError from exc

    existing = set((await db.execute(
        select(Conta.pluggy_account_id).where(Conta.pluggy_account_id.in_(contas))
    )).scalars().all())
    for account_id, (name, balance) in contas.items():
        if account_id not in existing:
            db.add(Conta(nome=name, saldo_inicial=balance, pluggy_account_id=account_id))
    await db.flush()
    return {"importadas": len(contas) - len(existing), "existentes": len(existing), "ignoradas": ignoradas}


def _valor_monetario(valor) -> Decimal:
    if isinstance(valor, bool) or not isinstance(valor, (int, float, Decimal)):
        raise ValueError("Invalid amount")
    resultado = Decimal(str(valor))
    if (not resultado.is_finite() or resultado != resultado.quantize(Decimal("0.01"))
            or abs(resultado) > Decimal("9999999999.99")):
        raise ValueError("Invalid amount")
    return resultado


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

    settings = get_settings()
    account_id = conta.pluggy_account_id
    try:
        if str(UUID(account_id)) != account_id:
            raise ValueError("Invalid account identifier")
    except (ValueError, TypeError, AttributeError) as exc:
        raise PluggyImportConflict("Identificador de conta Pluggy invalido") from exc
    referencia = datetime.now(timezone.utc).date()
    if referencia != date.today():
        raise PluggyImportConflict("Data local difere de UTC; tente novamente quando coincidirem")
    transacoes = {}
    pendentes = 0
    futuras = 0
    try:
        async with httpx.AsyncClient(base_url="https://api.pluggy.ai", timeout=10.0) as client:
            auth_response = await client.post(
                "/auth", json={"clientId": settings.PLUGGY_CLIENT_ID, "clientSecret": settings.PLUGGY_CLIENT_SECRET}
            )
            auth_response.raise_for_status()
            api_key = auth_response.json()["apiKey"]
            if not isinstance(api_key, str) or not api_key:
                raise ValueError("Invalid API key")
            headers = {"X-API-KEY": api_key}

            async def get_json(path, params=None):
                response = await client.get(path, headers=headers, params=params)
                response.raise_for_status()
                return response.json(parse_float=Decimal)

            account = await get_json(f"/accounts/{account_id}")
            if account["id"] != account_id or account["type"] != "BANK" or account["currencyCode"] != "BRL":
                raise PluggyImportConflict("Conta Pluggy deve ser bancaria e em reais")
            item_id = account["itemId"]
            item_id = str(UUID(item_id))
            item = await get_json(f"/items/{item_id}")
            if item["connector"]["isSandbox"] is not True:
                raise PluggyImportConflict("Importacao permitida apenas em sandbox")
            if item["status"] != "UPDATED" or item["executionStatus"] != "SUCCESS" or not item["lastUpdatedAt"]:
                raise PluggyImportConflict("Conexao ainda nao sincronizada")
            saldo = _valor_monetario(account["balance"])
            if not account["updatedAt"]:
                raise ValueError("Missing account update time")

            params = {"accountId": account_id}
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
                        continue
                    if status != "POSTED" or transaction["currencyCode"] != "BRL":
                        raise ValueError("Unsupported transaction")
                    instante = datetime.fromisoformat(transaction["date"].replace("Z", "+00:00"))
                    if instante.tzinfo is None:
                        raise ValueError("Transaction date has no timezone")
                    data_operacao = instante.astimezone(timezone.utc).date()
                    if data_operacao > referencia:
                        futuras += 1
                        continue
                    transaction_id = transaction["id"]
                    descricao = transaction["description"]
                    valor = _valor_monetario(transaction["amount"])
                    tipo = transaction["type"]
                    if (not isinstance(transaction_id, str) or not 0 < len(transaction_id) <= 100
                            or not isinstance(descricao, str) or not descricao.strip()
                            or tipo not in ("DEBIT", "CREDIT")
                            or (tipo == "DEBIT" and valor > 0) or (tipo == "CREDIT" and valor < 0)
                            or transaction_id in transacoes):
                        raise ValueError("Invalid transaction")
                    transacoes[transaction_id] = (descricao.strip()[:255], valor, data_operacao)

                next_page = data["next"]
                if next_page is None:
                    break
                if not isinstance(next_page, str) or not next_page.startswith("?") or "#" in next_page:
                    raise ValueError("Invalid cursor")
                query = httpx.QueryParams(next_page[1:])
                if (set(query.keys()) != {"accountId", "after"} or len(query.multi_items()) != 2
                        or query["accountId"] != account_id or not query["after"] or query["after"] in cursors):
                    raise ValueError("Invalid cursor")
                cursors.add(query["after"])
                params = {"accountId": account_id, "after": query["after"]}
            else:
                raise ValueError("Too many pages")

            account_after = await get_json(f"/accounts/{account_id}")
            item_after = await get_json(f"/items/{item_id}")
            if (account_after["id"] != account_id or account_after["itemId"] != item_id
                    or account_after["type"] != "BANK" or account_after["currencyCode"] != "BRL"
                    or item_after["connector"]["isSandbox"] is not True
                    or account_after["updatedAt"] != account["updatedAt"]
                    or _valor_monetario(account_after["balance"]) != saldo
                    or item_after["lastUpdatedAt"] != item["lastUpdatedAt"]
                    or item_after["status"] != "UPDATED" or item_after["executionStatus"] != "SUCCESS"):
                raise PluggyImportConflict("Dados alterados durante a importacao; tente novamente")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation) as exc:
        raise PluggyError from exc

    if not transacoes:
        return {"importadas": 0, "pendentes": pendentes, "futuras": futuras}
    saldo_inicial = saldo - sum((valor for _, valor, _ in transacoes.values()), Decimal("0"))
    try:
        _valor_monetario(saldo_inicial)
    except (ValueError, InvalidOperation) as exc:
        raise PluggyError from exc
    historico_inicio = min(data for _, _, data in transacoes.values())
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
    for transaction_id, (descricao, valor, data_operacao) in transacoes.items():
        db.add(Transacao(
            conta_id=conta_id, descricao=descricao, descricao_banco=descricao,
            valor_previsto=valor, valor_realizado=valor, data_vencimento=data_operacao,
            data_pagamento=data_operacao, status=StatusTransacao.EXECUTADA,
            pluggy_transaction_id=transaction_id,
        ))
    try:
        await db.flush()
    except IntegrityError as exc:
        raise PluggyImportConflict("Transacoes ja cadastradas") from exc
    return {"importadas": len(transacoes), "pendentes": pendentes, "futuras": futuras}