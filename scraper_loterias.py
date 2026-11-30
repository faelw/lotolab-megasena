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

