"""
Sincronização periódica com a Pluggy + categorização por IA.
- Configuração (linha única em config_sync) editável pela página Contas.
- Loop asyncio iniciado no lifespan verifica a cada INTERVALO_VERIFICACAO se a próxima execução venceu.
- Sync e categorização nunca rodam ao mesmo tempo (flag _rodando, checada sem await → atômica no event loop).
"""

import asyncio
import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.config import get_settings
from app.models.config_sync import ConfigSync, ModoSync, StatusSync
from app.models.conta import Conta, GrupoConta, TipoConta
from app.models.transacao import Transacao
from app.services import pluggy
from app.services.classificador_llm import categorizar_transacoes

logger = logging.getLogger(__name__)

FUSO_BRT = ZoneInfo("America/Sao_Paulo")
INTERVALO_VERIFICACAO = 30
LOTE_CATEGORIZACAO = 25

_rodando: str | None = None
_tarefas: set[asyncio.Task] = set()
ultima_categorizacao: dict | None = None
# Progresso da categorização em andamento: {total, processadas, categorizadas, sem_categoria, iniciado_em}
progresso_categorizacao: dict | None = None
_cancelar_categorizacao = False


class ConfigInvalida(ValueError):
    pass


# ---------------------------------------------------------------- funções puras


def parse_horarios_sync(texto: str) -> list[time]:
    """'07:00, 19:30' → [time(7, 0), time(19, 30)] ordenado e sem repetições."""
    horarios = set()
    for parte in (texto or "").replace(";", ",").split(","):
        parte = parte.strip()
        if not parte:
            continue
        try:
            hora, minuto = parte.split(":")
            if len(hora) not in (1, 2) or len(minuto) != 2:
                raise ValueError
            horarios.add(time(int(hora), int(minuto)))
        except ValueError:
            raise ConfigInvalida(f"Horário inválido: {parte!r} (use HH:MM)") from None
    if not horarios:
        raise ConfigInvalida("Informe ao menos um horário")
    return sorted(horarios)


def formatar_horarios_sync(horarios: list[time]) -> str:
    return ", ".join(h.strftime("%H:%M") for h in horarios)


def calcular_proxima_execucao_sync(
    ativo: bool,
    modo: str,
    horarios: str,
    intervalo_horas: int,
    agora: datetime,
    ultima_execucao: datetime | None = None,
) -> datetime | None:
    """Próxima execução em UTC (aware). horários são interpretados em BRT."""
    if not ativo:
        return None
    if modo == ModoSync.INTERVALO.value:
        base = ultima_execucao or agora
        return max(base + timedelta(hours=intervalo_horas), agora)
    local = agora.astimezone(FUSO_BRT)
    for dias in range(0, 3):
        dia = local.date() + timedelta(days=dias)
        for horario in parse_horarios_sync(horarios):
            candidato = datetime.combine(dia, horario, tzinfo=FUSO_BRT)
            if candidato > agora:
                return candidato.astimezone(timezone.utc)
    return None


def _utc(valor: datetime | None) -> datetime | None:
    """SQLite devolve datetimes sem fuso; tudo é gravado em UTC."""
    if valor is None:
        return None
    return valor.replace(tzinfo=timezone.utc) if valor.tzinfo is None else valor.astimezone(timezone.utc)


def formatar_brt(valor: datetime | None) -> str:
    valor = _utc(valor)
    return valor.astimezone(FUSO_BRT).strftime("%d/%m/%Y %H:%M") if valor else ""


def _agora() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- configuração


async def obter_config(db: AsyncSession) -> ConfigSync:
    config = await db.get(ConfigSync, 1)
    if config is None:
        config = ConfigSync(id=1, ativo=True, modo=ModoSync.HORARIOS, horarios="07:00", intervalo_horas=24)
        db.add(config)
        await db.flush()
    return config


def _proxima(config: ConfigSync, agora: datetime) -> datetime | None:
    modo = config.modo.value if isinstance(config.modo, ModoSync) else config.modo
    return calcular_proxima_execucao_sync(
        config.ativo, modo, config.horarios, config.intervalo_horas, agora, _utc(config.ultima_execucao)
    )


async def salvar_config(
    db: AsyncSession, ativo: bool, modo: str, horarios: str, intervalo_horas: int
) -> ConfigSync:
    try:
        modo_enum = ModoSync(modo)
    except ValueError:
        raise ConfigInvalida("Modo inválido") from None
    horarios_normalizados = formatar_horarios_sync(parse_horarios_sync(horarios))
    if not 1 <= intervalo_horas <= 168:
        raise ConfigInvalida("Intervalo deve ser entre 1 e 168 horas")
    config = await obter_config(db)
    config.ativo = ativo
    config.modo = modo_enum
    config.horarios = horarios_normalizados
    config.intervalo_horas = intervalo_horas
    config.proxima_execucao = _proxima(config, _agora())
    await db.flush()
    return config


def em_andamento() -> str | None:
    return _rodando


# ---------------------------------------------------------------- execução


async def sincronizar_todas(sessionmaker=None) -> dict:
    """Sincroniza todas as contas Pluggy já importadas e categoriza as transações novas."""
    sessionmaker = sessionmaker or database.async_session
    settings = get_settings()
    resumo = {"contas": [], "novas": 0, "conciliadas": 0, "categorizadas": 0,
              "sem_categoria": 0, "erros": 0, "ia_indisponivel": False}
    if not settings.PLUGGY_CLIENT_ID or not settings.PLUGGY_CLIENT_SECRET:
        resumo["motivo"] = "Pluggy não configurada"
        return resumo

    importadas = await _importar_contas_novas(sessionmaker, resumo)

    async with sessionmaker() as db:
        conta_ids = (await db.execute(
            select(Conta.id).where(Conta.pluggy_account_id.is_not(None), Conta.pluggy_importacao_data.is_not(None))
            # Cartões primeiro: os pagamentos de fatura já marcados ajudam a parear os débitos da corrente
            .order_by(case((Conta.tipo == TipoConta.CARTAO, 0), else_=1), Conta.id)
        )).scalars().all()

    for conta_id in conta_ids:
        if conta_id in importadas:
            continue
        async with sessionmaker() as db:
            try:
                resumo_conta, novas = await pluggy.sincronizar_conta(conta_id, db)
                await db.commit()
            except (pluggy.PluggyError, pluggy.PluggyImportConflict, pluggy.PluggyAccountNotFound) as exc:
                await db.rollback()
                logger.warning("Falha ao sincronizar conta %s: %r", conta_id, exc)
                resumo["erros"] += 1
                resumo["contas"].append({"conta_id": conta_id, "erro": str(exc) or "Falha na comunicação com a Pluggy"})
                continue
            except Exception:
                await db.rollback()
                logger.exception("Erro inesperado ao sincronizar conta %s", conta_id)
                resumo["erros"] += 1
                resumo["contas"].append({"conta_id": conta_id, "erro": "Erro inesperado ao sincronizar"})
                continue
            categorizacao = await categorizar_transacoes(db, novas)
            await db.commit()
        resumo_conta.update(categorizacao)
        resumo["contas"].append(resumo_conta)
        resumo["novas"] += resumo_conta["novas"]
        resumo["conciliadas"] += resumo_conta["conciliadas"]
        resumo["categorizadas"] += categorizacao["categorizadas"]
        resumo["sem_categoria"] += categorizacao["sem_categoria"]
        resumo["ia_indisponivel"] = resumo["ia_indisponivel"] or categorizacao["ia_indisponivel"]
    return resumo


async def _importar_contas_novas(sessionmaker, resumo: dict) -> set[int]:
    """
    Descobre contas/cartões novos nos bancos já conectados (ex.: cartão de um banco conectado antes do
    suporte a cartões) e faz a importação inicial deles. Devolve os ids importados nesta execução.
    """
    async with sessionmaker() as db:
        itens = (await db.execute(
            select(GrupoConta.pluggy_item_id).where(GrupoConta.pluggy_item_id.is_not(None)).order_by(GrupoConta.id)
        )).scalars().all()

    novas: list[int] = []
    for item_id in itens:
        async with sessionmaker() as db:
            try:
                descoberta = await pluggy.importar_contas(item_id, db)
                await db.commit()
            except pluggy.PluggyError as exc:
                await db.rollback()
                logger.warning("Falha ao buscar contas novas do item %s: %r", item_id, exc)
                continue
        novas.extend(descoberta.get("conta_ids", []))
    if not novas:
        return set()

    async with sessionmaker() as db:
        contas = (await db.execute(
            select(Conta).where(Conta.id.in_(novas))
            .order_by(case((Conta.tipo == TipoConta.CARTAO, 0), else_=1), Conta.id)
        )).scalars().all()
        alvos = [(c.id, c.nome) for c in contas]

    importadas = set()
    for conta_id, nome in alvos:
        async with sessionmaker() as db:
            try:
                resultado = await pluggy.importar_transacoes_demo(conta_id, db)
                await db.commit()
            except (pluggy.PluggyError, pluggy.PluggyImportConflict, pluggy.PluggyAccountNotFound) as exc:
                await db.rollback()
                logger.warning("Falha na importação inicial da conta %s: %r", conta_id, exc)
                resumo["erros"] += 1
                resumo["contas"].append({"conta_id": conta_id, "conta": nome,
                                         "erro": str(exc) or "Falha na importação inicial; use Importar transações"})
                continue
        importadas.add(conta_id)
        resumo["contas"].append({"conta_id": conta_id, "conta": nome, "importacao_inicial": True,
                                 "importadas": resultado.get("importadas", 0)})
    resumo["contas_novas"] = len(alvos)
    return importadas


def _status(resumo: dict) -> StatusSync:
    if resumo.get("motivo") or not resumo["contas"]:
        return StatusSync.IGNORADO
    if resumo["erros"] == len(resumo["contas"]):
        return StatusSync.ERRO
    if resumo["erros"]:
        return StatusSync.PARCIAL
    return StatusSync.SUCESSO


async def executar_sync(sessionmaker=None) -> dict:
    """Executa a sync agora e registra o resultado. Use apenas com _rodando já marcado."""
    sessionmaker = sessionmaker or database.async_session
    inicio = _agora()
    try:
        resumo = await sincronizar_todas(sessionmaker)
        status = _status(resumo)
    except Exception as exc:
        logger.exception("Erro inesperado na sincronização Pluggy")
        resumo = {"erro": f"Erro inesperado: {exc.__class__.__name__}"}
        status = StatusSync.ERRO
    async with sessionmaker() as db:
        config = await obter_config(db)
        config.ultima_execucao = inicio
        config.ultimo_status = status.value
        config.ultimo_resumo = json.dumps(resumo, ensure_ascii=False)
        config.proxima_execucao = _proxima(config, _agora())
        await db.commit()
    return resumo


def resumo_progresso_sync(progresso: dict | None, agora: datetime) -> dict | None:
    """Percentual e tempo restante estimado (pela média por transação até agora) para exibir na tela."""
    if not progresso:
        return None
    total, feitas = progresso["total"], progresso["processadas"]
    restantes = max(total - feitas, 0)
    percentual = 100 if total == 0 else min(round(feitas / total * 100), 100)
    eta = None
    if feitas and restantes:
        decorrido = (agora - progresso["iniciado_em"]).total_seconds()
        segundos = round(decorrido / feitas * restantes)
        eta = f"{segundos // 60} min {segundos % 60:02d} s" if segundos >= 60 else f"{segundos} s"
    return {**progresso, "restantes": restantes, "percentual": percentual, "eta": eta}


def solicitar_cancelamento_categorizacao() -> bool:
    """Pede para a categorização em andamento parar após a transação atual. False se nada estiver rodando."""
    global _cancelar_categorizacao
    if _rodando != "categorizacao" or progresso_categorizacao is None:
        return False
    _cancelar_categorizacao = True
    progresso_categorizacao["cancelando"] = True
    return True


def progresso_atual() -> dict | None:
    return resumo_progresso_sync(progresso_categorizacao, _agora())


async def categorizar_pendentes(
    sessionmaker=None, reclassificar: bool = False, data_inicio: date | None = None, data_fim: date | None = None,
) -> dict:
    """
    Categoriza via IA todas as transações sem categoria (em lotes, persistindo o progresso).
    `reclassificar`: refaz também as que a IA já categorizou — só as categorizadas manualmente ficam intactas.
    `data_inicio`/`data_fim` (inclusivos, opcionais): restringem pela data de vencimento.
    """
    global ultima_categorizacao, progresso_categorizacao, _cancelar_categorizacao
    sessionmaker = sessionmaker or database.async_session
    resumo = {"categorizadas": 0, "sem_categoria": 0, "ia_indisponivel": False}
    if reclassificar:
        resumo["reclassificacao"] = True
    if data_inicio or data_fim:
        resumo["periodo"] = {
            "inicio": data_inicio.isoformat() if data_inicio else None,
            "fim": data_fim.isoformat() if data_fim else None,
        }
    sem_categoria_manual = (
        or_(Transacao.categoria_id.is_(None), Transacao.categoria_confianca.is_not(None))
        if reclassificar else Transacao.categoria_id.is_(None)
    )
    pendente = (sem_categoria_manual, Transacao.transferencia.is_(False))
    if data_inicio:
        pendente += (Transacao.data_vencimento >= data_inicio,)
    if data_fim:
        pendente += (Transacao.data_vencimento <= data_fim,)
    async with sessionmaker() as db:
        total = (await db.execute(select(func.count(Transacao.id)).where(*pendente))).scalar_one()
    progresso = {"total": total, "processadas": 0, "categorizadas": 0, "sem_categoria": 0, "iniciado_em": _agora(),
                 "reclassificacao": reclassificar}
    progresso_categorizacao = progresso
    _cancelar_categorizacao = False

    def ao_processar(categorizada: bool) -> None:
        progresso["processadas"] += 1
        progresso["categorizadas" if categorizada else "sem_categoria"] += 1

    ultimo_id = 0
    try:
        while True:
            async with sessionmaker() as db:
                lote = (await db.execute(
                    select(Transacao).where(*pendente, Transacao.id > ultimo_id)
                    .order_by(Transacao.id).limit(LOTE_CATEGORIZACAO)
                )).scalars().all()
                if not lote:
                    break
                ultimo_id = lote[-1].id
                parcial = await categorizar_transacoes(
                    db, [(t, None) for t in lote], ao_processar=ao_processar,
                    deve_parar=lambda: _cancelar_categorizacao, sobrescrever_ia=reclassificar,
                )
                await db.commit()
            resumo["categorizadas"] += parcial["categorizadas"]
            resumo["sem_categoria"] += parcial["sem_categoria"]
            if parcial["ia_indisponivel"]:
                resumo["ia_indisponivel"] = True
                break
            if _cancelar_categorizacao:
                resumo["cancelada"] = True
                resumo["restantes"] = max(total - progresso["processadas"], 0)
                break
    finally:
        progresso_categorizacao = None
        _cancelar_categorizacao = False
    resumo["concluido_em"] = _agora().isoformat()
    ultima_categorizacao = resumo
    return resumo


async def _executar_marcado(tipo: str, funcao, sessionmaker):
    global _rodando
    try:
        return await funcao(sessionmaker)
    except Exception:
        logger.exception("Falha na tarefa em background %s", tipo)
    finally:
        _rodando = None


def iniciar_em_background(
    tipo: str, sessionmaker=None, data_inicio: date | None = None, data_fim: date | None = None,
) -> asyncio.Task | None:
    """
    tipo: 'sync' | 'categorizacao' | 'reclassificacao' (roda como 'categorizacao', refazendo o que a IA já
    categorizou). `data_inicio`/`data_fim` só valem para categorização/reclassificação.
    Retorna None se já houver uma tarefa em andamento.
    """
    global _rodando
    if _rodando:
        return None
    periodo = {k: v for k, v in (("data_inicio", data_inicio), ("data_fim", data_fim)) if v}
    if tipo == "reclassificacao":
        funcao, tipo = partial(categorizar_pendentes, reclassificar=True, **periodo), "categorizacao"
    elif tipo == "sync":
        funcao = executar_sync
    else:
        funcao = partial(categorizar_pendentes, **periodo)
    _rodando = tipo
    tarefa = asyncio.create_task(_executar_marcado(tipo, funcao, sessionmaker))
    _tarefas.add(tarefa)
    tarefa.add_done_callback(_tarefas.discard)
    return tarefa


async def executar_se_devido(sessionmaker=None, agora: datetime | None = None) -> bool:
    """Um ciclo do agendador. Retorna True se disparou a sincronização."""
    global _rodando
    sessionmaker = sessionmaker or database.async_session
    agora = agora or _agora()
    if _rodando:
        return False
    async with sessionmaker() as db:
        config = await obter_config(db)
        proxima = _utc(config.proxima_execucao)
        if not config.ativo:
            if proxima is not None:
                config.proxima_execucao = None
                await db.commit()
            return False
        if proxima is None:
            config.proxima_execucao = _proxima(config, agora)
            await db.commit()
            return False
        await db.commit()
    if proxima > agora or _rodando:
        return False
    _rodando = "sync"
    await _executar_marcado("sync", executar_sync, sessionmaker)
    return True


async def loop_agendador() -> None:
    while True:
        try:
            await executar_se_devido()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Erro no agendador de sincronização")
        await asyncio.sleep(INTERVALO_VERIFICACAO)
