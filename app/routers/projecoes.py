"""
Ajustes da projeção pelo usuário: ocultar séries automáticas, projeções manuais (incluir, editar, ajustar
valor) e sugestões da IA (pedir, aprovar, reprovar, memória de decisões).

Ações respondem sem conteúdo e com HX-Trigger:
- `projecaoAtualizada`: o dashboard recarrega cards, gráfico, lista, calendário e o painel;
- `willuToast`: {mensagem, desfazer: {metodo, url, valores}} para o aviso com "Desfazer".
As ações fazem commit antes de responder: o navegador recarrega a projeção logo em seguida.
"""

import json
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.categoria import Categoria
from app.models.conta import Conta
from app.models.projecao import (
    ROTULOS_MOTIVO, FrequenciaProjecao, ProjecaoManual, ProjecaoOculta, StatusSugestao, SugestaoProjecao,
)
from app.schemas.projecao import ProjecaoManualForm, erros_form_sync
from app.services import sugestoes_projecao as sugestoes
from app.services.dashboard import query_filtro, resolver_selecao_sync
from app.services.projecao import carregar_contas, listar_series, manual_para_dict, ocorrencias_sync

router = APIRouter(prefix="/api/projecoes", tags=["Projeções"])
templates = Jinja2Templates(directory="app/templates")

FREQUENCIAS = [f.value for f in FrequenciaProjecao]


def _url(request: Request, caminho: str) -> str:
    return f"{request.scope.get('root_path', '')}/api/projecoes{caminho}"


def _resposta(mensagem: str | None = None, desfazer: dict | None = None, extras: dict | None = None,
              conteudo: str = "") -> HTMLResponse:
    gatilhos: dict = {"projecaoAtualizada": True, **(extras or {})}
    if mensagem:
        gatilhos["willuToast"] = {"mensagem": mensagem, "desfazer": desfazer}
    return HTMLResponse(conteudo, headers={"HX-Trigger": json.dumps(gatilhos)})


def _desfazer(metodo: str, url: str, valores: dict | None = None) -> dict:
    return {"metodo": metodo, "url": url, "valores": valores or {}}


async def _obter(db: AsyncSession, modelo, item_id: int):
    item = await db.get(modelo, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Não encontrado")
    return item


async def _contas_selecionadas(db: AsyncSession, conta_ids: list[int]) -> tuple[list[Conta], bool]:
    todas = await carregar_contas(db)
    ids = resolver_selecao_sync([c.id for c in todas], conta_ids)
    return [c for c in todas if c.id in ids], len(ids) == len(todas)


def _proxima_manual(m: ProjecaoManual, hoje: date) -> date | None:
    return next((d for d in ocorrencias_sync(manual_para_dict(m), hoje + timedelta(days=800)) if d > hoje), None)


# ── Painel ──


@router.get("/painel", response_class=HTMLResponse)
async def painel(request: Request, conta_ids: list[int] = Query(default=[]), db: AsyncSession = Depends(get_db)):
    hoje = date.today()
    contas, todas = await _contas_selecionadas(db, conta_ids)
    ids = [c.id for c in contas]
    nomes = {c.id: c.nome_completo for c in contas}
    dados = await listar_series(db, contas, hoje)
    pendentes = list((await db.execute(
        select(SugestaoProjecao)
        .where(SugestaoProjecao.status == StatusSugestao.PENDENTE, SugestaoProjecao.conta_id.in_(ids or [0]))
        .order_by(SugestaoProjecao.id)
    )).scalars().all())
    memoria = [s for s in await sugestoes.listar_memoria(db, limite=60) if s.status != StatusSugestao.PENDENTE]
    ultima = (await db.execute(select(func.max(SugestaoProjecao.criado_em)))).scalar()
    categorias = dict((await db.execute(select(Categoria.id, Categoria.nome))).all())
    manuais = [
        {"m": m, "conta": nomes.get(m.conta_id), "categoria": categorias.get(m.categoria_id), "proxima": _proxima_manual(m, hoje)}
        for m in dados["manuais"]
    ]
    return templates.TemplateResponse(request, "partials/projecoes_painel.html", {
        **dados,
        "manuais": manuais,
        "grupos_series": [
            ("Fixas", [s for s in dados["series"] if s["tipo"] == "fixa"]),
            ("Parceladas", [s for s in dados["series"] if s["tipo"] == "recorrente"]),
            ("Médias variáveis", [s for s in dados["series"] if s["tipo"] == "media"]),
        ],
        "ocultas": sum(1 for s in dados["series"] if s["oculta_id"]),
        "pendentes": pendentes,
        "nomes_contas": nomes,
        "memoria": memoria,
        "ultima_analise": ultima,
        "motivos": ROTULOS_MOTIVO,
        "contas_qs": query_filtro(ids, todas),
        "hoje": hoje,
    })


# ── Séries ocultas ──


@router.post("/ocultas", response_class=HTMLResponse)
async def ocultar(request: Request, db: AsyncSession = Depends(get_db)):
    form = await request.form()
    conta_id, chave = int(form["conta_id"]), str(form["chave"])
    rotulo = str(form.get("rotulo") or chave)[:255]
    await _obter(db, Conta, conta_id)
    oculta = (await db.execute(
        select(ProjecaoOculta).where(ProjecaoOculta.conta_id == conta_id, ProjecaoOculta.chave == chave)
    )).scalar_one_or_none()
    if oculta is None:
        oculta = ProjecaoOculta(conta_id=conta_id, chave=chave, rotulo=rotulo)
        db.add(oculta)
        await db.commit()
    return _resposta(f"“{rotulo}” não será mais projetada.", _desfazer("DELETE", _url(request, f"/ocultas/{oculta.id}")))


@router.delete("/ocultas/{oculta_id}", response_class=HTMLResponse)
async def reativar(request: Request, oculta_id: int, db: AsyncSession = Depends(get_db)):
    oculta = await _obter(db, ProjecaoOculta, oculta_id)
    valores = {"conta_id": oculta.conta_id, "chave": oculta.chave, "rotulo": oculta.rotulo}
    await db.delete(oculta)
    await db.commit()
    return _resposta(f"“{valores['rotulo']}” voltou para a projeção.", _desfazer("POST", _url(request, "/ocultas"), valores))


# ── Projeções manuais ──


async def _contexto_form(db: AsyncSession, request: Request, valores: dict, modo: str, erros: dict | None = None,
                         manual_id: int | None = None, aviso: str = "") -> dict:
    contas = await carregar_contas(db)
    categorias = (await db.execute(select(Categoria).order_by(Categoria.nome))).scalars().all()
    acao = _url(request, f"/manual/{manual_id}") if manual_id else _url(request, "/manual")
    return {
        "valores": valores, "modo": modo, "erros": erros or {}, "aviso": aviso, "acao": acao,
        "metodo": "put" if manual_id else "post", "contas": contas, "categorias": categorias,
        "frequencias": FREQUENCIAS, "amanha": (date.today() + timedelta(days=1)).isoformat(),
    }


def _valores_de_manual(m: ProjecaoManual) -> dict:
    termina = "ate" if m.data_fim else "n" if m.repeticoes else "sem"
    return {
        "conta_id": m.conta_id, "categoria_id": m.categoria_id, "descricao": m.descricao,
        "tipo": "entrada" if float(m.valor) > 0 else "saida", "valor": f"{abs(float(m.valor)):.2f}".replace(".", ","),
        "data_inicio": m.data_inicio.isoformat(), "frequencia": m.frequencia.value, "termina": termina,
        "data_fim": m.data_fim.isoformat() if m.data_fim else "", "repeticoes": m.repeticoes or "",
        "substitui_chave": m.substitui_chave or "", "sugestao_id": m.sugestao_id or "",
    }


@router.get("/manual/form", response_class=HTMLResponse)
async def form_manual(
    request: Request,
    id: int | None = None,
    conta_id: int | None = None,
    chave: str | None = None,
    conta_ids: list[int] = Query(default=[]),
    db: AsyncSession = Depends(get_db),
):
    """Formulário: nova projeção, edição (`id`) ou ajuste de valor de uma série automática (`conta_id` + `chave`)."""
    hoje = date.today()
    if id:
        manual = await _obter(db, ProjecaoManual, id)
        return templates.TemplateResponse(
            request, "partials/projecao_form.html",
            await _contexto_form(db, request, _valores_de_manual(manual), "editar", manual_id=id),
        )
    if conta_id and chave:
        conta = await _obter(db, Conta, conta_id)
        series = (await listar_series(db, [conta], hoje))["series"]
        serie = next((s for s in series if chave in s["chaves"]), None)
        if serie is None:
            raise HTTPException(status_code=404, detail="Série não encontrada")
        valores = {
            "conta_id": conta_id, "categoria_id": serie["categoria_id"], "descricao": serie["rotulo"],
            "tipo": "entrada" if serie["valor"] > 0 else "saida",
            "valor": f"{abs(serie['valor']):.2f}".replace(".", ","),
            "data_inicio": (serie["proxima"] or hoje + timedelta(days=1)).isoformat(),
            "frequencia": FrequenciaProjecao.MENSAL.value,
            "termina": "n" if serie["tipo"] == "recorrente" else "sem",
            "repeticoes": serie["restantes"] or "", "data_fim": "",
            "substitui_chave": serie["chave"], "sugestao_id": "",
        }
        aviso = (
            f"Substitui a projeção automática “{serie['rotulo']}” ({serie['valor']:+.2f}/mês). "
            "Se você excluir esta projeção depois, a automática volta a valer."
        )
        return templates.TemplateResponse(
            request, "partials/projecao_form.html", await _contexto_form(db, request, valores, "ajustar", aviso=aviso),
        )
    contas, _ = await _contas_selecionadas(db, conta_ids)
    padrao = next((c for c in contas if not c.is_cartao), contas[0] if contas else None)
    valores = {
        "conta_id": padrao.id if padrao else "", "tipo": "saida", "frequencia": FrequenciaProjecao.UNICA.value,
        "termina": "sem", "data_inicio": (hoje + timedelta(days=1)).isoformat(),
    }
    return templates.TemplateResponse(request, "partials/projecao_form.html", await _contexto_form(db, request, valores, "nova"))


async def _validar(request: Request, db: AsyncSession, hoje: date) -> tuple[ProjecaoManualForm | None, dict, dict]:
    valores = dict(await request.form())
    try:
        dados = ProjecaoManualForm(**valores)
    except ValidationError as exc:
        return None, valores, erros_form_sync(exc)
    erros = {}
    if dados.frequencia == FrequenciaProjecao.UNICA and dados.data_inicio <= hoje:
        erros["data_inicio"] = "Escolha uma data a partir de amanhã."
    if await db.get(Conta, dados.conta_id) is None:
        erros["conta_id"] = "Escolha uma conta."
    return (None if erros else dados), valores, erros


def _aplicar(manual: ProjecaoManual, dados: ProjecaoManualForm) -> None:
    manual.conta_id = dados.conta_id
    manual.categoria_id = dados.categoria_id
    manual.descricao = dados.descricao
    manual.valor = dados.valor_assinado
    manual.data_inicio = dados.data_inicio
    manual.frequencia = dados.frequencia
    manual.repeticoes = dados.repeticoes
    manual.data_fim = dados.data_fim


async def _ocultar_substituida(db: AsyncSession, conta_id: int, chave: str, rotulo: str) -> None:
    existe = (await db.execute(
        select(ProjecaoOculta.id).where(ProjecaoOculta.conta_id == conta_id, ProjecaoOculta.chave == chave)
    )).first()
    if not existe:
        db.add(ProjecaoOculta(conta_id=conta_id, chave=chave, rotulo=rotulo[:255]))


@router.post("/manual", response_class=HTMLResponse)
async def criar_manual(request: Request, db: AsyncSession = Depends(get_db)):
    dados, valores, erros = await _validar(request, db, date.today())
    if dados is None:
        modo = "ajustar" if valores.get("substitui_chave") else "nova"
        return templates.TemplateResponse(
            request, "partials/projecao_form.html", await _contexto_form(db, request, valores, modo, erros),
            headers={"HX-Retarget": "#modal-projecao-body", "HX-Reswap": "innerHTML"},
        )
    manual = ProjecaoManual(substitui_chave=dados.substitui_chave, sugestao_id=dados.sugestao_id)
    _aplicar(manual, dados)
    db.add(manual)
    if dados.substitui_chave:
        await _ocultar_substituida(db, dados.conta_id, dados.substitui_chave, dados.descricao)
    await db.commit()
    mensagem = (
        f"“{dados.descricao}” agora usa {dados.valor_assinado:+.2f}." if dados.substitui_chave
        else f"Projeção “{dados.descricao}” incluída."
    )
    return _resposta(
        mensagem, _desfazer("DELETE", _url(request, f"/manual/{manual.id}")), {"projecaoFormSalvo": True},
    )


@router.put("/manual/{manual_id}", response_class=HTMLResponse)
async def atualizar_manual(request: Request, manual_id: int, db: AsyncSession = Depends(get_db)):
    manual = await _obter(db, ProjecaoManual, manual_id)
    dados, valores, erros = await _validar(request, db, date.today())
    if dados is None:
        return templates.TemplateResponse(
            request, "partials/projecao_form.html",
            await _contexto_form(db, request, valores, "editar", erros, manual_id=manual_id),
            headers={"HX-Retarget": "#modal-projecao-body", "HX-Reswap": "innerHTML"},
        )
    _aplicar(manual, dados)
    await db.commit()
    return _resposta(f"Projeção “{dados.descricao}” atualizada.", extras={"projecaoFormSalvo": True})


@router.delete("/manual/{manual_id}", response_class=HTMLResponse)
async def excluir_manual(request: Request, manual_id: int, db: AsyncSession = Depends(get_db)):
    manual = await _obter(db, ProjecaoManual, manual_id)
    valores = _valores_de_manual(manual)
    mensagem = f"Projeção “{manual.descricao}” excluída."
    if manual.substitui_chave:
        outras = (await db.execute(select(ProjecaoManual.id).where(
            ProjecaoManual.conta_id == manual.conta_id, ProjecaoManual.substitui_chave == manual.substitui_chave,
            ProjecaoManual.id != manual.id,
        ))).first()
        oculta = (await db.execute(select(ProjecaoOculta).where(
            ProjecaoOculta.conta_id == manual.conta_id, ProjecaoOculta.chave == manual.substitui_chave,
        ))).scalar_one_or_none()
        if oculta and not outras:
            await db.delete(oculta)
            mensagem += f" A projeção automática “{oculta.rotulo}” voltou a valer."
    await db.delete(manual)
    await db.commit()
    return _resposta(mensagem, _desfazer("POST", _url(request, "/manual"), valores))


# ── Sugestões da IA ──


@router.post("/sugestoes", response_class=HTMLResponse)
async def pedir_sugestoes(request: Request):
    form = await request.form()
    conta_ids = [int(c) for c in form.getlist("conta_ids") if str(c).isdigit()]
    jid = sugestoes.iniciar_job(conta_ids)
    return templates.TemplateResponse(request, "partials/sugestoes_status.html", {"job_id": jid, "concluido": False})


@router.get("/sugestoes/job/{job_id}", response_class=HTMLResponse)
async def status_sugestoes(request: Request, job_id: str):
    job = sugestoes.consultar_job(job_id)
    if job is None:
        return _resposta("⚠️ A análise expirou; peça as sugestões de novo.")
    if not job["concluido"]:
        return templates.TemplateResponse(request, "partials/sugestoes_status.html", {"job_id": job_id, "concluido": False})
    return _resposta(sugestoes.resumo_resultado_sync(job))


@router.post("/sugestoes/{sugestao_id}/aprovar", response_class=HTMLResponse)
async def aprovar_sugestao(request: Request, sugestao_id: int, db: AsyncSession = Depends(get_db)):
    sugestao = await _obter(db, SugestaoProjecao, sugestao_id)
    if sugestao.status != StatusSugestao.PENDENTE:
        return _resposta()
    manual = await sugestoes.aprovar(db, sugestao)
    await db.commit()
    mensagem = "aprovada e incluída no saldo." if manual else "aprovada, mas as datas previstas já passaram."
    return _resposta(
        f"✓ “{sugestao.titulo}” {mensagem}",
        _desfazer("POST", _url(request, f"/sugestoes/{sugestao_id}/desfazer")),
    )


@router.post("/sugestoes/{sugestao_id}/reprovar", response_class=HTMLResponse)
async def reprovar_sugestao(request: Request, sugestao_id: int, db: AsyncSession = Depends(get_db)):
    sugestao = await _obter(db, SugestaoProjecao, sugestao_id)
    form = await request.form()
    if sugestao.status == StatusSugestao.PENDENTE:
        await sugestoes.reprovar(db, sugestao, form.get("motivo_codigo"), form.get("motivo_texto"))
        await db.commit()
    motivo = f" ({sugestao.motivo_rotulo.lower()})" if sugestao.motivo_rotulo else ""
    return _resposta(
        f"✕ “{sugestao.titulo}” reprovada{motivo}. A IA vai lembrar disso.",
        _desfazer("POST", _url(request, f"/sugestoes/{sugestao_id}/desfazer")),
    )


@router.post("/sugestoes/{sugestao_id}/desfazer", response_class=HTMLResponse)
async def desfazer_sugestao(sugestao_id: int, db: AsyncSession = Depends(get_db)):
    sugestao = await _obter(db, SugestaoProjecao, sugestao_id)
    await sugestoes.desfazer_decisao(db, sugestao)
    await db.commit()
    return _resposta(f"“{sugestao.titulo}” voltou para as sugestões pendentes.")


@router.post("/memoria/{sugestao_id}/esquecer", response_class=HTMLResponse)
async def esquecer_decisao(request: Request, sugestao_id: int, db: AsyncSession = Depends(get_db)):
    sugestao = await _obter(db, SugestaoProjecao, sugestao_id)
    sugestao.esquecida = True
    await db.commit()
    return _resposta(
        f"A IA esqueceu a decisão sobre “{sugestao.titulo}” e poderá voltar a sugerir.",
        _desfazer("POST", _url(request, f"/memoria/{sugestao_id}/lembrar")),
    )


@router.post("/memoria/{sugestao_id}/lembrar", response_class=HTMLResponse)
async def lembrar_decisao(sugestao_id: int, db: AsyncSession = Depends(get_db)):
    sugestao = await _obter(db, SugestaoProjecao, sugestao_id)
    sugestao.esquecida = False
    await db.commit()
    return _resposta(f"Decisão sobre “{sugestao.titulo}” restaurada na memória da IA.")
