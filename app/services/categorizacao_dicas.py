"""
Contexto determinístico para a categorização por IA (funções puras, sem banco):
- normalização de descrições de extrato (chave do estabelecimento) e parcelas "x/y";
- pistas sobre estabelecimentos/intermediadores conhecidos (ex.: "Ifd*" = iFood);
- memória das categorizações MANUAIS do usuário (match exato e exemplos semelhantes).
"""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

from thefuzz import fuzz

RECORRENTE = "Recorrente"
# Sem parcela nem histórico, a natureza mais provável quando a IA não decide
PREFERENCIA_NATUREZA = ("Variável", "Fixa", "Esporádica", RECORRENTE)

_PARCELA_RE = re.compile(r"\s(\d{1,2})\s*/\s*(\d{1,2})\s*$")
_INTERMEDIADOR_RE = re.compile(r"^\s*([a-z][a-z ]{0,13}?)\s*\*\s*(.+)$")

# Prefixos antes do "*": o nome real do estabelecimento vem depois
INTERMEDIADORES = {
    "ifd": "Ifd* = iFood (app de delivery: geralmente restaurante/lanche, mas também mercado, farmácia ou pet shop)",
    "ifood": "iFood (app de delivery: geralmente restaurante/lanche)",
    "dl": "Dl* = dLocal, intermediador de apps internacionais (Uber, Spotify, Google, Apple)",
    "ebn": "Ebn* = Ebanx, intermediador de serviços internacionais (Spotify, Hostinger etc.)",
    "pg": "Pg* = PagSeguro (maquininha/intermediador)",
    "mp": "Mp* = Mercado Pago (intermediador)",
    "ec": "intermediador de pagamento",
    "dm": "intermediador de pagamento",
    "evo": "Evo* = gateway de pagamento (maquininha)",
    "cappta": "Cappta* = maquininha de cartão",
    "pagamento": "pagamento via intermediador",
    "kee": "Kee* = Keeta (app de delivery de comida)",
    "keetabr": "Keetabr* = Keeta (app de delivery de comida)",
    "sympla": "Sympla* = venda de ingressos de eventos e cursos",
    "mercado": "Mercado Livre / Mercado Pago",
    "mercadolivre": "Mercado Livre (marketplace)",
    "net pgt": "pagamento de fatura de operadora",
}

# (regex sobre a descrição minúscula e sem acentos, pista). Ordem importa: específicos antes dos genéricos.
ESTABELECIMENTOS: list[tuple[re.Pattern, str]] = [(re.compile(p), d) for p, d in [
    (r"\biof\b|juros|rotativo|encargo|multa|tarifa|anuidade|encerramento de divida", "tarifa, IOF ou juros bancários"),
    (r"estorno|devolucao|reembolso|cashback|desconto antecipa", "estorno/devolução/cashback (dinheiro de volta)"),
    (r"transferencia recebida|pix recebido", "PIX/transferência recebido; o nome após '|' é quem enviou"),
    (r"transferencia enviada|pix enviado", "PIX/transferência enviado; o nome após '|' é o destinatário"),
    (r"compra no debito", "compra no cartão de débito; o nome após '|' é o estabelecimento"),
    (r"ifood club", "iFood Club: assinatura mensal do iFood"),
    (r"uber ?eats", "Uber Eats: delivery de comida"),
    (r"uber|99 ?app|99 ?pop|cabify", "Uber/99: corrida de carro por aplicativo (transporte)"),
    (r"patinete|whoosh", "aluguel de patinete elétrico (transporte)"),
    (r"localiza|movida|unidas", "Localiza/Movida: aluguel de carro (transporte)"),
    (r"autopass|bilhete unico|sptrans|cptm|metro\b|mobiciti", "recarga de bilhete de transporte público (transporte)"),
    (r"clickbus|buser|rodoviaria", "passagem de ônibus (transporte)"),
    (r"auto ?posto|\bposto\b|ipiranga|petrobras|combustiv", "posto de combustível (transporte)"),
    (r"estapar|zona azul|estacionamento|sem parar|conectcar|veloe", "estacionamento/pedágio (transporte)"),
    (r"quinto ?andar", "QuintoAndar: aluguel de imóvel (moradia)"),
    (r"condominio", "condomínio (moradia)"),
    (r"netflix|spotify|prime video|amazon prime|ad free|disney|hbo|globoplay|youtube|deezer|google one"
     r"|icloud|apple ?\.? ?com|applecombill|kindle|melimais|chatgpt|openai|anthropic|claude",
     "assinatura digital (streaming, app ou serviço online)"),
    (r"hospital veterin|veterin|cobasi|petz|petlove|pet love|petsupermarket|finpet|veros|pet ?shop",
     "pet shop / veterinário (pets)"),
    (r"supermerc|hortifruti|sacolao|feira|daki|carrefour|pao de acucar|assai|atacad|shopper|vila das frutas"
     r"|st\.? ?marche|oba hortifruti", "supermercado/hortifruti (alimentação)"),
    (r"padaria|paes|panific|bread|confeitaria|doceria|chocolat|\bcafe\b|cafeteria|lanchonete|lanches|restaur"
     r"|pizza|burger|hamburg|sushi|\bbar\b|trattoria|churrascaria|espeto|pastel|pasteis|outback|mcdonald"
     r"|arcos dourados|subway|starbucks|food|alimentos", "restaurante/lanchonete/padaria/cafeteria (alimentação)"),
    (r"drogaria|droga ?raia|\braia|drogasil|pague menos|panvel|dimed|farmacia|laborator|clinica|odonto|dentista",
     "farmácia/saúde"),
    (r"unimed|amil|bradesco saude|sulamerica saude|hapvida|notredame|plano de saude", "plano de saúde"),
    (r"academia|smart ?fit|bluefit|gympass|wellhub|totalpass", "academia/atividade física"),
    (r"\bclaro\b|\bvivo\b|\btim\b|net pgt", "operadora de telefonia/internet"),
    (r"riachuelo|renner|\bcea\b|c&a|zara|hering|marisa|centauro|netshoes|shein", "loja de roupas/calçados (vestuário)"),
    (r"mercado ?livre|mercadol|amazon|shopee|magalu|magazine luiza|americanas|aliexpress|casas bahia",
     "loja online/marketplace (compras)"),
    (r"smiles|latam|gol linhas|azul linhas|booking|airbnb|decolar|hotel|hostel|pousada|milhas",
     "viagem: passagem aérea, milhas ou hospedagem"),
    (r"cinema|cinemark|kinoplex|sympla|ingresso|eventim|tkt360|teatro|\bshows?\b", "ingresso/evento/cinema (lazer)"),
    (r"escola|faculdade|universidade|curso|udemy|alura|coursera", "educação/curso"),
    (r"hostinger|wix|hubspot|calendly|zapsign|linktree|godaddy|canva|notion|github",
     "software/serviço online para site ou trabalho"),
    (r"seguro", "seguro"),
    (r"greenpeace|doacao|unicef|vakinha", "doação"),
    (r"\brdb\b|\bcdb\b|tesouro|invest|caixinha|poupanca", "aplicação/resgate de investimento"),
    (r"salario|proventos|holerite|folha de pag", "salário"),
]]


def _sem_acentos(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c))


def _texto(descricao: str) -> str:
    return _sem_acentos(descricao).lower().strip()


def extrair_parcela_sync(descricao: str) -> tuple[int, int] | None:
    """'Cobasi 2/3' → (2, 3). Só aceita 1 ≤ x ≤ y e y ≥ 2."""
    m = _PARCELA_RE.search(descricao or "")
    if not m:
        return None
    atual, total = int(m.group(1)), int(m.group(2))
    return (atual, total) if 1 <= atual <= total and total >= 2 else None


def chave_estabelecimento_sync(descricao: str) -> str:
    """
    Chave estável do estabelecimento: minúsculas, sem acentos, sem parcela "x/y", sem pontuação
    (mantém '*' e '|') e sem tokens com dígitos (ids como 'P4821'). Ex.: 'Dl *Uberrides' → 'dl*uberrides'.
    """
    t = _PARCELA_RE.sub("", _texto(descricao))
    t = re.sub(r"[^a-z0-9*|]+", " ", t)
    t = re.sub(r"\s*([*|])\s*", r" \1 ", t)
    tokens = [tok for tok in t.split() if not re.search(r"\d", tok)] or t.split()
    return re.sub(r"\s*([*|])\s*", r"\1", " ".join(tokens)).strip(" *|")


def estabelecimento_sync(descricao: str) -> tuple[str, str] | None:
    """'Ifd*Tmj Alimentos' → ('ifd', 'Tmj Alimentos') quando o prefixo é um intermediador conhecido."""
    m = _INTERMEDIADOR_RE.match(_texto(descricao))
    if not m or m.group(1).strip() not in INTERMEDIADORES:
        return None
    nome = descricao.split("*", 1)[1].strip()
    nome = _PARCELA_RE.sub("", nome).strip(" *")
    return (m.group(1).strip(), nome) if nome else None


def _primeira_pista(texto: str) -> str | None:
    return next((pista for padrao, pista in ESTABELECIMENTOS if padrao.search(texto)), None)


def pistas_sync(descricao: str) -> list[str]:
    """
    Conhecimento prévio sobre a descrição: o intermediador (ex.: iFood) e a 1ª pista da tabela
    (ordenada do mais específico ao mais genérico); em "Transferência|Nome", também a pista do nome.
    """
    texto = _texto(descricao)
    pistas = []
    intermediador = estabelecimento_sync(descricao)
    if intermediador:
        pistas.append(INTERMEDIADORES[intermediador[0]])
    candidatas = [_primeira_pista(texto)]
    if "|" in texto:
        candidatas.append(_primeira_pista(texto.split("|", 1)[1]))
    for pista in candidatas:
        if pista and pista not in pistas:
            pistas.append(pista)
    return pistas


def nome_grupo_sync(nome: str) -> str:
    return nome.strip().casefold()


@dataclass(frozen=True)
class Exemplo:
    descricao: str
    chave: str
    categoria: dict  # {id, nome, tipo, natureza}
    parcelada: bool


def montar_memoria_sync(
    registros: list[tuple[str, int, bool]], categorias: list[dict]
) -> "MemoriaCategorias":
    """registros: [(descricao, categoria_id, parcelada)] categorizados manualmente pelo usuário."""
    por_id = {c["id"]: c for c in categorias}
    exemplos = []
    for descricao, categoria_id, parcelada in registros:
        categoria = por_id.get(categoria_id)
        if categoria is None or not (descricao or "").strip():
            continue
        exemplos.append(Exemplo(
            descricao.strip(), chave_estabelecimento_sync(descricao), categoria,
            parcelada or extrair_parcela_sync(descricao) is not None,
        ))
    return MemoriaCategorias(exemplos)


class MemoriaCategorias:
    """Exemplos de categorização manual, indexados pela chave do estabelecimento."""

    def __init__(self, exemplos: list[Exemplo] | None = None):
        self.exemplos = exemplos or []
        self._por_chave: dict[str, list[Exemplo]] = {}
        for e in self.exemplos:
            self._por_chave.setdefault(e.chave, []).append(e)

    def exatos(self, descricao: str, tipo: str) -> list[Exemplo]:
        return [e for e in self._por_chave.get(chave_estabelecimento_sync(descricao), [])
                if e.categoria["tipo"] == tipo]

    def grupo_unanime(self, descricao: str, tipo: str) -> list[Exemplo]:
        """Exemplos do mesmo estabelecimento se TODOS apontam para o mesmo nome de categoria; senão []."""
        exatos = self.exatos(descricao, tipo)
        grupos = {nome_grupo_sync(e.categoria["nome"]) for e in exatos}
        return exatos if len(grupos) == 1 else []

    def semelhantes(self, descricao: str, tipo: str, limite: int = 5, minimo: int = 60) -> list[Exemplo]:
        """Exemplos mais parecidos (um por estabelecimento), do mesmo tipo, para few-shot."""
        chave = chave_estabelecimento_sync(descricao)
        pontuados = []
        for outra, exemplos in self._por_chave.items():
            do_tipo = [e for e in exemplos if e.categoria["tipo"] == tipo]
            if not do_tipo:
                continue
            score = fuzz.token_set_ratio(chave.replace("*", " "), outra.replace("*", " "))
            if score >= minimo:
                pontuados.append((score, outra, do_tipo))
        pontuados.sort(key=lambda item: (-item[0], item[1]))
        resultado = []
        vistos_chave = set()
        for _, outra, do_tipo in pontuados[:limite]:
            vistos_chave.add(outra)
            # Estabelecimento com categorias diferentes: mostra cada uma (o conflito também é informação)
            vistos = set()
            for e in do_tipo:
                if nome_grupo_sync(e.categoria["nome"]) not in vistos:
                    vistos.add(nome_grupo_sync(e.categoria["nome"]))
                    resultado.append(e)
        # Poucos parecidos: completa com exemplos do mesmo intermediador (ex.: outros "Ifd*"), um por categoria
        intermediador = estabelecimento_sync(descricao)
        if intermediador and len(resultado) < limite:
            grupos = {nome_grupo_sync(e.categoria["nome"]) for e in resultado}
            for e in self.exemplos:
                outro = estabelecimento_sync(e.descricao)
                grupo = nome_grupo_sync(e.categoria["nome"])
                if (outro and outro[0] == intermediador[0] and e.categoria["tipo"] == tipo
                        and e.chave not in vistos_chave and grupo not in grupos):
                    grupos.add(grupo)
                    resultado.append(e)
        return resultado[:limite]


def formatar_exemplos_sync(exemplos: list[Exemplo]) -> str:
    return "; ".join(f"{e.descricao} → {e.categoria['nome'].strip()}" for e in exemplos)


def resolver_natureza_sync(
    variantes: list[dict], parcelada: bool, naturezas_historico: list[str] | None = None
) -> dict | None:
    """
    Escolhe entre categorias de mesmo nome e naturezas diferentes (ex.: Moradia Fixa/Recorrente).
    Parcelada ("x/y") → Recorrente; não parcelada → evita Recorrente; depois o histórico do usuário decide.
    None = ambíguo (cabe perguntar à IA).
    """
    if len(variantes) == 1:
        return variantes[0]
    recorrentes = [v for v in variantes if v.get("natureza") == RECORRENTE]
    if parcelada and recorrentes:
        return recorrentes[0]
    candidatas = [v for v in variantes if v.get("natureza") != RECORRENTE] or variantes
    if len(candidatas) == 1:
        return candidatas[0]
    for natureza, _ in Counter(naturezas_historico or []).most_common():
        escolhida = next((v for v in candidatas if v.get("natureza") == natureza), None)
        if escolhida:
            return escolhida
    return None


def natureza_padrao_sync(variantes: list[dict]) -> dict:
    """Fallback quando nem regras nem IA decidem a natureza."""
    candidatas = [v for v in variantes if v.get("natureza") != RECORRENTE] or variantes
    ordem = {n: i for i, n in enumerate(PREFERENCIA_NATUREZA)}
    return min(candidatas, key=lambda v: (ordem.get(v.get("natureza"), 99), v["id"]))
