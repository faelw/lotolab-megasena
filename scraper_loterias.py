"""
===============================================================================
SYNC LOTERIAS - LotoLab Brasil (v2: Multi-Fonte + Correcoes de Integridade)
===============================================================================
Mudancas em relacao a v1:
  [FIX 1] resumir() preserva mesSorte / timeCoracao / trevos / jogos
  [FIX 2] Loteca tratada com schema proprio (nao tem listaDezenas)
  [FIX 3] Lacunas no MEIO do historico sao detectadas e preenchidas
  [FIX 4] Download em lote da Caixa (1 requisicao = historico completo)
  [FIX 5] Cadeia de 4 fontes com adaptadores de schema
  [FIX 6] Header Referer/Accept-Language (reduz 403 da Caixa)
  [FIX 7] Alerta quando campo esperado vem vazio
===============================================================================
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import time
from typing import Any, Callable

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# =============================================================================
# CONFIGURACAO
# =============================================================================

LOTERIAS = [
    "megasena", "quina", "lotomania", "timemania", "duplasena",
    "diadesorte", "supersete", "maismilionaria", "loteca",
]

CAIXA_URL = "https://servicebus2.caixa.gov.br/portaldeloterias/api"
CAIXA_DOWNLOAD_URL = f"{CAIXA_URL}/resultados/download"
OUTPUT_DIR = "dados_loterias"

ESPELHOS: list[dict] = [
    {
        "nome": "herokuapp",
        "base": "https://loteriascaixa-api.herokuapp.com/api",
        "schema": "guto",
        "nomes": {},
    },
    {
        "nome": "gutotech",
        "base": "https://loterias-gutotech.herokuapp.com/api",
        "schema": "guto",
        "nomes": {},
    },
    {
        "nome": "caixa-gov",
        "base": "https://loterias-caixa-gov.herokuapp.com/api",
        "schema": "irineu",
        "nomes": {
            "megasena": "mega-sena", "duplasena": "dupla-sena",
            "diadesorte": "dia-de-sorte", "supersete": "super-sete",
        },
    },
    {
        "nome": "guidi",
        "base": "https://api.guidi.dev.br/loteria",
        "schema": "guidi",
        "nomes": {},
    },
]

MODALIDADE_DOWNLOAD = {
    "megasena": "Mega-Sena",
    "quina": "Quina",
    "lotomania": "Lotomania",
    "timemania": "Timemania",
    "duplasena": "Dupla-Sena",
    "diadesorte": "Dia-de-Sorte",
    "supersete": "Super-Sete",
    "maismilionaria": "Mais-Milionaria",
    "loteca": "Loteca",
}

DEZENAS_ESPERADAS = {
    "megasena": 6, "quina": 5, "lotomania": 20, "timemania": 7,
    "duplasena": 6, "diadesorte": 7, "supersete": 7, "maismilionaria": 6,
    "loteca": 0,
}

SEM_DEZENAS = {"loteca"}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/140.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "pt-BR,pt;q=0.9",
    "Referer": "https://loterias.caixa.gov.br/",
}

MAX_RETRIES = 3
RETRY_DELAY = 1.5
REQUEST_TIMEOUT = 20
DELAY_ENTRE_REQ = 0.50

ULTIMOS_QTD = 10
VALIDAR_10_NA_CAIXA = True
USAR_FONTE_LOTE = True
USAR_DOWNLOAD_LOTE = True
PREENCHER_LACUNAS = True
MAX_LACUNAS_POR_RUN = 300

VERIFY_CAIXA: bool | str = False

# =============================================================================
# LOG
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("sync_loterias.log", encoding="utf-8"),
    ],
)

log = logging.getLogger(__name__)

# =============================================================================
# UTILITARIOS
# =============================================================================

def numero_concurso(valor: Any) -> int:
    try:
        if valor is None:
            return 0
        return int(float(str(valor).strip().replace(".", "")))
    except (TypeError, ValueError):
        return 0


def ordenar_por_concurso(dados: list[dict]) -> list[dict]:
    return sorted(
        dados,
        key=lambda x: numero_concurso(x.get("concurso")),
        reverse=True,
    )


def deduplicar_por_concurso(dados: list[dict]) -> list[dict]:
    """Ordem de entrada e preservada em empates: o primeiro ganha."""
    resultado, vistos = [], set()

    for item in ordenar_por_concurso(dados):
        n = numero_concurso(item.get("concurso"))
        if n > 0 and n not in vistos:
            vistos.add(n)
            resultado.append(item)

    return resultado


def ler_json(caminho: str) -> list:
    if not os.path.exists(caminho) or os.path.getsize(caminho) == 0:
        return []

    try:
        with open(caminho, "r", encoding="utf-8") as arquivo:
            dados = json.load(arquivo)

        return dados if isinstance(dados, list) else []

    except (OSError, json.JSONDecodeError):
        return []


def salvar_json(
    caminho: str,
    dados: list,
    indent: int | None = None,
) -> bool:

    os.makedirs(os.path.dirname(caminho) or OUTPUT_DIR, exist_ok=True)
    temporario = caminho + ".tmp"

    try:
        with open(temporario, "w", encoding="utf-8") as arquivo:
            json.dump(dados, arquivo, ensure_ascii=False, indent=indent)
            arquivo.flush()
            os.fsync(arquivo.fileno())

        os.replace(temporario, caminho)
        return True

    except Exception as erro:
        log.error(f"X Erro ao salvar {caminho}: {erro}")

        if os.path.exists(temporario):
            try:
                os.remove(temporario)
            except OSError:
                pass

        return False


def _dz(valores: Any) -> list[str]:
    """Normaliza lista de dezenas para strings de 2 digitos."""

    if not isinstance(valores, list):
        return []

    saida = []

    for v in valores:
        s = str(v).strip()
        if s:
            saida.append(s.zfill(2))

    return saida


# =============================================================================
# HTTP
# =============================================================================

def get_com_retry(
    url: str,
    verify: bool | str = True,
    raw: bool = False,
) -> Any | None:

    for tentativa in range(1, MAX_RETRIES + 1):
        try:
            resposta = requests.get(
                url,
                headers=HEADERS,
                timeout=REQUEST_TIMEOUT,
                verify=verify,
            )

            if resposta.status_code == 200:
                if raw:
                    return resposta.content
                return resposta.json()

            if resposta.status_code == 404:
                return None

            log.warning(
                f"! HTTP {resposta.status_code} em {url} "
                f"(tent. {tentativa}/{MAX_RETRIES})"
            )

        except Exception as erro:
            log.warning(
                f"! Erro em {url}: {erro} "
                f"(tent. {tentativa}/{MAX_RETRIES})"
            )

        if tentativa < MAX_RETRIES:
            time.sleep(RETRY_DELAY * tentativa)

    return None


def fetch_caixa(
    loteria: str,
    concurso: int | str = "",
) -> dict | None:

    url = (
        f"{CAIXA_URL}/{loteria}"
        if concurso == ""
        else f"{CAIXA_URL}/{loteria}/{concurso}"
    )

    dados = get_com_retry(url, verify=VERIFY_CAIXA)

    return dados if isinstance(dados, dict) else None


# =============================================================================
# FORMATADORES / ADAPTADORES DE SCHEMA
# =============================================================================

def _premiacoes_caixa(dados: dict) -> list[dict]:

    return [{
        "descricao": p.get("descricaoFaixa", ""),
        "faixa": p.get("faixa", 0),
        "ganhadores": p.get("numeroDeGanhadores", 0),
        "valorPremio": p.get("valorPremio", 0.0),
    } for p in (dados.get("listaRateioPremio") or []) if isinstance(p, dict)]


def _jogos_loteca(dados: dict) -> list[dict]:
    """Loteca possui 14 jogos de futebol, nao listaDezenas."""

    jogos = []

    for j in (dados.get("listaResultadoEquipeEsportiva") or []):

        if not isinstance(j, dict):
            continue

        p1, p2 = j.get("placarUm"), j.get("placarDois")
        coluna = ""

        if isinstance(p1, int) and isinstance(p2, int):
            coluna = "1" if p1 > p2 else ("2" if p1 < p2 else "X")

        jogos.append({
            "jogo": j.get("numeroJogo", len(jogos) + 1),
            "casa": j.get("nomeEquipeUm", ""),
            "visitante": j.get("nomeEquipeDois", ""),
            "placar": [p1, p2],
            "coluna": coluna,
        })

    return sorted(jogos, key=lambda x: numero_concurso(x.get("jogo")))


def formatar_caixa(
    dados_caixa: dict,
    loteria: str,
) -> dict | None:

    if not isinstance(dados_caixa, dict):
        return None

    concurso = numero_concurso(dados_caixa.get("numero"))

    if concurso <= 0:
        return None

    loc_str = dados_caixa.get("localSorteio", "")
    mun_str = dados_caixa.get("nomeMunicipioUFSorteio", "")

    dezenas = _dz(dados_caixa.get("listaDezenas"))

    trevos = _dz(
        dados_caixa.get("trevosSorteados")
        or dados_caixa.get("trevos")
        or dados_caixa.get("listaDezenasTrevos")
        or dados_caixa.get("listaDezenas2")
        or []
    )

    # Dupla Sena: listaDezenas2 representa o segundo sorteio.
    segundo = (
        _dz(dados_caixa.get("listaDezenas2"))
        if loteria == "duplasena"
        else []
    )

    if loteria == "duplasena":
        trevos = []

    item = {
        "loteria": loteria,
        "concurso": concurso,
        "data": dados_caixa.get("dataApuracao", ""),
        "local": (
            f"{loc_str} em {mun_str}"
            if loc_str and mun_str
            else loc_str
        ),
        "concursoEspecial": dados_caixa.get("indicadorConcursoEspecial") == 1,
        "dezenasOrdemSorteio": dezenas,
        "dezenas": dezenas if loteria == "supersete" else sorted(dezenas),
        "trevos": trevos,
        "timeCoracao": dados_caixa.get("nomeTimeCoracao"),
        "mesSorte": dados_caixa.get("mesSorte"),
        "premiacoes": _premiacoes_caixa(dados_caixa),
        "estadosPremiados": [],
        "observacao": dados_caixa.get("observacao", ""),
        "acumulou": dados_caixa.get("acumulado", False),
        "proximoConcurso": dados_caixa.get("numeroConcursoProximo", 0),
        "dataProximoConcurso": dados_caixa.get("dataProximoConcurso", ""),
        "localGanhadores": [{
            "ganhadores": g.get("ganhadores", 1),
            "municipio": g.get("municipio", ""),
            "nomeFatansiaUL": "",
            "serie": "",
            "posicao": g.get("posicao", 1),
            "uf": g.get("uf", ""),
        } for g in (dados_caixa.get("listaMunicipioUFGanhadores") or [])
          if isinstance(g, dict)],
        "valorArrecadado": dados_caixa.get("valorArrecadado", 0.0),
        "valorAcumuladoConcurso_0_5": dados_caixa.get(
            "valorAcumuladoConcurso_0_5", 0.0
        ),
        "valorAcumuladoConcursoEspecial": dados_caixa.get(
            "valorAcumuladoConcursoEspecial", 0.0
        ),
        "valorAcumuladoProximoConcurso": dados_caixa.get(
            "valorAcumuladoProximoConcurso", 0.0
        ),
        "valorEstimadoProximoConcurso": dados_caixa.get(
            "valorEstimadoProximoConcurso", 0.0
        ),
        "fonte": "caixa",
    }

    if segundo:
        item["dezenas2"] = sorted(segundo)

    if loteria == "loteca":
        item["jogos"] = _jogos_loteca(dados_caixa)

    return item


def _adaptar_guto(item: dict, loteria: str) -> dict:

    return {
        "loteria": loteria,
        "concurso": numero_concurso(item.get("concurso") or item.get("numero")),
        "data": item.get("data", ""),
        "local": item.get("local", ""),
        "dezenas": _dz(item.get("dezenas") or item.get("listaDezenas")),
        "dezenasOrdemSorteio": _dz(item.get("dezenasOrdemSorteio")),
        "trevos": _dz(item.get("trevos") or item.get("trevosSorteados")),
        "timeCoracao": item.get("timeCoracao"),
        "mesSorte": item.get("mesSorte"),
        "premiacoes": item.get("premiacoes") or [],
        "acumulou": item.get("acumulou", False),
        "fonte": "espelho-guto",
    }


def _adaptar_irineu(item: dict, loteria: str) -> dict:

    premios = [{
        "descricao": p.get("acertos", ""),
        "faixa": i + 1,
        "ganhadores": p.get("vencedores", 0),
        "valorPremio": p.get("premio", 0.0),
    } for i, p in enumerate(item.get("premiacoes") or [])
      if isinstance(p, dict)]

    return {
        "loteria": loteria,
        "concurso": numero_concurso(item.get("concurso")),
        "data": item.get("data", ""),
        "local": item.get("local", ""),
        "dezenas": _dz(item.get("dezenas")),
        "dezenasOrdemSorteio": [],
        "trevos": [],
        "timeCoracao": item.get("timeCoracao"),
        "mesSorte": item.get("mesSorte"),
        "premiacoes": premios,
        "acumulou": item.get("acumulou", False),
        "fonte": "espelho-irineu",
    }


def _adaptar_guidi(item: dict, loteria: str) -> dict:

    base = {
        "loteria": loteria,
        "concurso": numero_concurso(item.get("concurso") or item.get("numero")),
        "data": item.get("data") or item.get("dataApuracao", ""),
        "local": item.get("local", ""),
        "dezenas": _dz(item.get("dezenas") or item.get("listaDezenas")),
        "dezenasOrdemSorteio": _dz(item.get("dezenasOrdemSorteio")),
        "trevos": _dz(item.get("trevos") or item.get("trevosSorteados")),
        "timeCoracao": item.get("timeCoracao") or item.get("nomeTimeCoracao"),
        "mesSorte": item.get("mesSorte"),
        "premiacoes": item.get("premiacoes") or [],
        "acumulou": item.get("acumulou", False),
        "fonte": "espelho-guidi",
    }

    if loteria == "loteca" and item.get("listaResultadoEquipeEsportiva"):
        base["jogos"] = _jogos_loteca(item)

    return base


ADAPTADORES: dict[str, Callable[[dict, str], dict]] = {
    "guto": _adaptar_guto,
    "irineu": _adaptar_irineu,
    "guidi": _adaptar_guidi,
}


def normalizar_item_generico(
    item: dict,
    loteria: str,
    schema: str = "guto",
) -> dict | None:

    if not isinstance(item, dict):
        return None

    adaptado = ADAPTADORES.get(schema, _adaptar_guto)(item, loteria)

    if adaptado["concurso"] <= 0:
        return None

    if loteria != "supersete":
        adaptado["dezenas"] = sorted(adaptado["dezenas"])

    if not adaptado.get("dezenasOrdemSorteio"):
        adaptado["dezenasOrdemSorteio"] = adaptado["dezenas"]

    return adaptado
# =============================================================================
# RESUMO E VALIDACAO
# =============================================================================

CAMPOS_RESUMO_EXTRA = (
    "trevos", "dezenas2", "mesSorte", "timeCoracao", "jogos"
)


def resumir(jogo: dict) -> dict:

    resumo = {
        "concurso": numero_concurso(jogo.get("concurso")),
        "data": jogo.get("data", ""),
        "dezenas": jogo.get("dezenas", []),
    }

    for campo in CAMPOS_RESUMO_EXTRA:
        valor = jogo.get(campo)
        if valor:
            resumo[campo] = valor

    return resumo


def validar(item: dict, loteria: str) -> bool:

    if not item or numero_concurso(item.get("concurso")) <= 0:
        return False

    c = item["concurso"]

    if loteria in SEM_DEZENAS:
        if not item.get("jogos"):
            log.warning(
                f"! {loteria} #{c}: sem lista de jogos - descartado"
            )
            return False

        return True

    esperado = DEZENAS_ESPERADAS.get(loteria, 0)
    dezenas = item.get("dezenas") or []

    if esperado and len(dezenas) != esperado:
        log.warning(
            f"! {loteria} #{c}: {len(dezenas)} dezenas "
            f"(esperado {esperado}) - descartado"
        )
        return False

    if loteria == "maismilionaria" and not item.get("trevos"):
        log.warning(f"! maismilionaria #{c}: trevos vazios")

    if loteria == "diadesorte" and not item.get("mesSorte"):
        log.warning(f"! diadesorte #{c}: mesSorte vazio")

    if loteria == "timemania" and not item.get("timeCoracao"):
        log.warning(f"! timemania #{c}: timeCoracao vazio")

    if loteria == "duplasena" and not item.get("dezenas2"):
        log.warning(f"! duplasena #{c}: 2o sorteio ausente")

    return True


# =============================================================================
# FONTE A: DOWNLOAD EM LOTE DA CAIXA
# =============================================================================

def _parse_tabela_caixa(
    conteudo: bytes,
    loteria: str,
) -> list[dict]:

    try:
        texto = conteudo.decode("utf-8", errors="replace")
    except Exception:
        return []

    if "<" not in texto:
        return _parse_csv_caixa(texto, loteria)

    linhas = re.findall(r"<tr[^>]*>(.*?)</tr>", texto, re.S | re.I)

    registros: list[dict] = []

    for linha in linhas:

        celulas = [
            re.sub(r"<[^>]+>", "", c).replace("&nbsp;", " ").strip()
            for c in re.findall(
                r"<t[dh][^>]*>(.*?)</t[dh]>",
                linha,
                re.S | re.I,
            )
        ]

        if len(celulas) < 3:
            continue

        concurso = numero_concurso(celulas[0])

        if concurso <= 0:
            continue

        data = (
            celulas[1]
            if re.match(r"\d{2}/\d{2}/\d{4}", celulas[1])
            else ""
        )

        if not data:
            continue

        dezenas = [
            c.zfill(2)
            for c in celulas[2:]
            if re.fullmatch(r"\d{1,2}", c.strip())
        ]

        esperado = DEZENAS_ESPERADAS.get(loteria, 0)

        if esperado:
            dezenas = dezenas[:esperado]

            if len(dezenas) < esperado:
                continue

        registros.append({
            "loteria": loteria,
            "concurso": concurso,
            "data": data,
            "dezenas": (
                dezenas if loteria == "supersete"
                else sorted(dezenas)
            ),
            "dezenasOrdemSorteio": dezenas,
            "fonte": "caixa-download",
        })

    return registros


def _parse_csv_caixa(
    texto: str,
    loteria: str,
) -> list[dict]:

    registros: list[dict] = []

    for campos in csv.reader(
        io.StringIO(texto),
        delimiter=";",
    ):

        if len(campos) < 3:
            continue

        concurso = numero_concurso(campos[0])

        if concurso <= 0 or not re.match(
            r"\d{2}/\d{2}/\d{4}",
            campos[1].strip(),
        ):
            continue

        dezenas = [
            c.strip().zfill(2)
            for c in campos[2:]
            if re.fullmatch(r"\d{1,2}", c.strip())
        ]

        esperado = DEZENAS_ESPERADAS.get(loteria, 0)

        if esperado and len(dezenas) < esperado:
            continue

        if esperado:
            dezenas = dezenas[:esperado]

        registros.append({
            "loteria": loteria,
            "concurso": concurso,
            "data": campos[1].strip(),
            "dezenas": (
                dezenas if loteria == "supersete"
                else sorted(dezenas)
            ),
            "dezenasOrdemSorteio": dezenas,
            "fonte": "caixa-download",
        })

    return registros


def fetch_download_lote(loteria: str) -> list[dict]:

    modalidade = MODALIDADE_DOWNLOAD.get(loteria)

    if not modalidade or loteria in SEM_DEZENAS:
        return []

    url = (
        f"{CAIXA_DOWNLOAD_URL}"
        f"?modalidade={requests.utils.quote(modalidade)}"
    )

    log.info(f"  v Tentando download em lote: {modalidade}")

    conteudo = get_com_retry(
        url,
        verify=VERIFY_CAIXA,
        raw=True,
    )

    if not conteudo:
        log.warning("  ! Download em lote indisponivel")
        return []

    registros = _parse_tabela_caixa(conteudo, loteria)

    if registros:
        log.info(
            f"  OK Download em lote: {len(registros)} concursos"
        )
    else:
        log.warning("  ! Download em lote sem registros utilizaveis")

    return registros


# =============================================================================
# FONTE B: ESPELHOS
# =============================================================================

def _slug_espelho(espelho: dict, loteria: str) -> str:
    return espelho["nomes"].get(loteria, loteria)


def fetch_lote(loteria: str) -> list[dict]:

    if not USAR_FONTE_LOTE:
        return []

    for espelho in ESPELHOS:

        slug = _slug_espelho(espelho, loteria)

        dados = get_com_retry(
            f"{espelho['base']}/{slug}",
            verify=True,
        )

        if not isinstance(dados, list) or not dados:
            continue

        itens = []

        for bruto in dados:

            nrm = normalizar_item_generico(
                bruto,
                loteria,
                espelho["schema"],
            )

            if nrm and validar(nrm, loteria):
                itens.append(nrm)

        if itens:
            log.info(
                f"  OK Espelho '{espelho['nome']}': "
                f"{len(itens)} concursos"
            )
            return itens

    return []


def fetch_concurso_qualquer_fonte(
    loteria: str,
    concurso: int,
) -> dict | None:

    dados = fetch_caixa(loteria, concurso)

    if dados:
        item = formatar_caixa(dados, loteria)

        if item and validar(item, loteria):
            return item

    for espelho in ESPELHOS:

        slug = _slug_espelho(espelho, loteria)

        bruto = get_com_retry(
            f"{espelho['base']}/{slug}/{concurso}",
            verify=True,
        )

        if isinstance(bruto, dict):

            item = normalizar_item_generico(
                bruto,
                loteria,
                espelho["schema"],
            )

            if item and validar(item, loteria):
                return item

    return None


def obter_concurso_atual(
    loteria: str,
) -> tuple[int, dict | None]:

    log.info("  > Buscando concurso oficial na Caixa...")

    dados = fetch_caixa(loteria)

    if dados:
        item = formatar_caixa(dados, loteria)

        if item and validar(item, loteria):
            return item["concurso"], item

    log.warning("  ! Caixa falhou. Tentando espelhos (/latest)...")

    for espelho in ESPELHOS:

        slug = _slug_espelho(espelho, loteria)

        for sufixo in ("latest", "ultimo"):

            bruto = get_com_retry(
                f"{espelho['base']}/{slug}/{sufixo}",
                verify=True,
            )

            if isinstance(bruto, dict):

                item = normalizar_item_generico(
                    bruto,
                    loteria,
                    espelho["schema"],
                )

                if item and validar(item, loteria):
                    log.info(
                        f"  OK Concurso atual via '{espelho['nome']}'"
                    )
                    return item["concurso"], item

    log.warning("  ! Tentando historico completo dos espelhos...")

    lote = fetch_lote(loteria)

    if lote:
        topo = ordenar_por_concurso(lote)[0]
        return topo["concurso"], topo

    return 0, None


# =============================================================================
# LOGICA CORE
# =============================================================================

def reconstruir_completo(
    loteria: str,
    concurso_mais_recente: int,
) -> list[dict]:

    log.info(
        f"  @ Reconstruindo {loteria.upper()} "
        f"de 1 a #{concurso_mais_recente}..."
    )

    completos: list[dict] = []
    ids: set[int] = set()

    def absorver(itens: list[dict]) -> None:

        for item in itens:

            n = numero_concurso(item.get("concurso"))

            if 0 < n <= concurso_mais_recente and n not in ids:
                completos.append(item)
                ids.add(n)

    if USAR_DOWNLOAD_LOTE:
        absorver(fetch_download_lote(loteria))

    if USAR_FONTE_LOTE:
        absorver(fetch_lote(loteria))

    faltando = [
        n for n in range(1, concurso_mais_recente + 1)
        if n not in ids
    ]

    if faltando:
        log.info(
            f"  @ {len(faltando)} concurso(s) faltando - "
            "buscando um a um"
        )

    for i, numero in enumerate(faltando, 1):

        item = fetch_concurso_qualquer_fonte(loteria, numero)

        if item:
            completos.append(item)
            ids.add(item["concurso"])

        if i % 50 == 0:
            log.info(f"     ... {i}/{len(faltando)}")

        time.sleep(DELAY_ENTRE_REQ)

    return deduplicar_por_concurso(completos)


def preencher_lacunas(
    loteria: str,
    todos: list[dict],
    alvo: int,
) -> list[dict]:

    if not PREENCHER_LACUNAS:
        return []

    existentes = {
        numero_concurso(i.get("concurso"))
        for i in todos
    }

    faltando = [
        n for n in range(1, alvo + 1)
        if n not in existentes
    ]

    if not faltando:
        return []

    total = len(faltando)

    if total > MAX_LACUNAS_POR_RUN:
        log.warning(
            f"  ! {total} lacunas; buscando "
            f"{MAX_LACUNAS_POR_RUN} nesta execucao"
        )
        faltando = faltando[:MAX_LACUNAS_POR_RUN]

    log.info(
        f"  ? Preenchendo {len(faltando)} lacuna(s): "
        f"{faltando[:8]}"
        f"{'...' if len(faltando) > 8 else ''}"
    )

    recuperados = []

    for numero in faltando:

        item = fetch_concurso_qualquer_fonte(loteria, numero)

        if item:
            recuperados.append(item)

        time.sleep(DELAY_ENTRE_REQ)

    log.info(
        f"  OK {len(recuperados)}/{len(faltando)} lacuna(s) recuperada(s)"
    )

    return recuperados


def process_loteria(loteria: str) -> bool:

    log.info(
        f"\n{'='*70}\n"
        f">> SINCRONIZANDO {loteria.upper()}\n"
        f"{'='*70}"
    )

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    cam_todos = os.path.join(
        OUTPUT_DIR,
        f"{loteria}_todos.json",
    )

    cam_ultimos = os.path.join(
        OUTPUT_DIR,
        f"{loteria}_ultimos_10.json",
    )

    # Passo 1: dado mais fresco disponivel.
    concurso_atual, dados_recente = obter_concurso_atual(loteria)

    if concurso_atual <= 0 or not dados_recente:
        log.error(
            f"X Falha fatal: impossivel obter concurso atual "
            f"de {loteria.upper()}."
        )
        return False

    todos = ler_json(cam_todos)
    ultimos_existentes = ler_json(cam_ultimos)

    reconstruido = False

    if not todos:

        completos = reconstruir_completo(
            loteria,
            concurso_atual,
        )

        todos = deduplicar_por_concurso([
            resumir(i) for i in completos
        ])

        reconstruido = bool(todos)

    else:

        todos = deduplicar_por_concurso([
            {
                **i,
                "concurso": numero_concurso(i.get("concurso")),
            }
            for i in todos
            if isinstance(i, dict)
        ])

    ultimo_salvo = max(
        (
            numero_concurso(i.get("concurso"))
            for i in todos
        ),
        default=0,
    )

    # Passo 2: novos concursos + lacunas.
    novos: list[dict] = []

    if concurso_atual > ultimo_salvo:

        log.info(
            f"  * Novo concurso: "
            f"#{ultimo_salvo} -> #{concurso_atual}"
        )

        novos.append(dados_recente)

        for numero in range(
            ultimo_salvo + 1,
            concurso_atual,
        ):

            item = fetch_concurso_qualquer_fonte(
                loteria,
                numero,
            )

            if item:
                novos.append(item)

            time.sleep(DELAY_ENTRE_REQ)

    else:
        log.info("  OK Historico ja possui o concurso atual.")

    novos.extend(
        preencher_lacunas(
            loteria,
            todos,
            concurso_atual,
        )
    )

    if novos:
        todos = deduplicar_por_concurso(
            todos + [resumir(i) for i in novos]
        )

    if novos or reconstruido:

        if salvar_json(cam_todos, todos):
            log.info(
                f"  OK Historico atualizado: {len(todos)} concursos"
            )

    faltam = concurso_atual - len({
        numero_concurso(i.get("concurso"))
        for i in todos
    })

    if faltam > 0:
        log.warning(
            f"  ! Ainda faltam {faltam} concurso(s) no historico"
        )

    # Passo 3: ultimos N concursos.
    ultimos_novos: list[dict] = []

    if VALIDAR_10_NA_CAIXA:

        inicio = max(
            1,
            concurso_atual - ULTIMOS_QTD + 1,
        )

        for numero in range(
            concurso_atual - 1,
            inicio - 1,
            -1,
        ):

            dados = fetch_caixa(loteria, numero)

            if dados:

                item = formatar_caixa(dados, loteria)

                if item and validar(item, loteria):
                    ultimos_novos.append(item)

            time.sleep(DELAY_ENTRE_REQ)

    # Fresco tem prioridade.
    mesclado = (
        [dados_recente]
        + ultimos_novos
        + [
            i for i in ultimos_existentes
            if isinstance(i, dict)
        ]
    )

    ultimos_finais = deduplicar_por_concurso(
        mesclado
    )[:ULTIMOS_QTD]

    if not ultimos_finais:
        log.error("X Nenhum registro para os ultimos concursos.")
        return False

    if salvar_json(
        cam_ultimos,
        ultimos_finais,
        indent=2,
    ):

        log.info(
            f"  OK Ultimos {ULTIMOS_QTD} atualizados. "
            f"Topo: #{ultimos_finais[0]['concurso']}"
        )

        return True

    return False


def main() -> None:

    log.info(
        f"\n{'='*70}\n"
        ">> LotoLab Brasil - Sincronizacao Multi-Fonte v2\n"
        f"{'='*70}"
    )

    resultados = {
        loteria: False
        for loteria in LOTERIAS
    }

    for loteria in LOTERIAS:

        try:
            resultados[loteria] = process_loteria(loteria)

        except Exception as erro:
            log.exception(
                f"XX Erro inesperado em {loteria.upper()}: {erro}"
            )

        time.sleep(0.5)

    log.info(
        f"\n{'='*70}\n"
        "== RELATORIO FINAL\n"
        f"{'='*70}"
    )

    for loteria, sucesso in resultados.items():

        if not sucesso:
            log.error(
                f"X {loteria.upper():<18} -> falha na sincronizacao"
            )
            continue

        ultimos = ler_json(
            os.path.join(
                OUTPUT_DIR,
                f"{loteria}_ultimos_10.json",
            )
        )

        todos = ler_json(
            os.path.join(
                OUTPUT_DIR,
                f"{loteria}_todos.json",
            )
        )

        topo = (
            numero_concurso(ultimos[0].get("concurso"))
            if ultimos else 0
        )

        fonte = (
            ultimos[0].get("fonte", "?")
            if ultimos else "?"
        )

        log.info(
            f"OK {loteria.upper():<18} -> "
            f"topo: #{topo:<6} "
            f"hist: {len(todos):<6} "
            f"fonte: {fonte}"
        )

    ok = sum(
        1 for v in resultados.values()
        if v
    )

    log.info(
        f"\n{ok}/{len(LOTERIAS)} modalidades sincronizadas"
    )


if __name__ == "__main__":
    main()
