"""
===============================================================================
SCRAPER — 9 MODALIDADES  (repositorio do app que le dados_loterias/)
===============================================================================
Modalidades: megasena, quina, lotomania, timemania, duplasena, diadesorte,
             supersete, maismilionaria, loteca
Grava em:    dados_loterias/<loteria>_todos.json
             dados_loterias/<loteria>_ultimos_10.json
Workflow:    sync-todas.yml  ->  python scraper_todas.py

NAO confundir com scraper_lotofacil.py, que grava em api/ com outro schema.

Percorre as 9 modalidades sozinho; nao precisa de LOTERIA no ambiente.
Variavel opcional: OUT_DIR (padrao "dados_loterias").

Fontes, em ordem: Caixa oficial -> espelho herokuapp -> dataset do GitHub.
A Caixa recusa IP de fora do Brasil (403). Rodando na GitHub Actions o
sync se sustenta nas outras duas; de IP brasileiro a Caixa responde e os
dados vem completos, com premiacoes.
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
OUTPUT_DIR = os.getenv("OUT_DIR", "dados_loterias")

# --- Espelhos (fallback quando a Caixa bloqueia/cai) -------------------------
# 'schema' diz qual adaptador usar; 'nomes' traduz o slug interno p/ o da fonte.
# ---------------------------------------------------------------------------
# FONTES (verificadas em 30/11/2026)
# A Caixa recusa IP de fora do Brasil (403). Na GitHub Actions o runner fica
# fora do Brasil, entao as fontes abaixo e que sustentam o sync.
#
#   herokuapp          vivo, costuma ficar 1-2 concursos atras
#   eitchtee (GitHub)  vivo, Action diaria pos-sorteio, sem bloqueio de IP
#
# Removidos por nao servirem mais:
#   loterias-gutotech.herokuapp.com   fora do ar
#   loterias-caixa-gov.herokuapp.com  fora do ar
#   api.guidi.dev.br                  so aceita IP do Brasil (mudanca 12/07/2026)
# ---------------------------------------------------------------------------

ESPELHOS: list[dict] = [
    {
        "nome": "herokuapp",
        "base": "https://loteriascaixa-api.herokuapp.com/api",
        "schema": "guto",
        "nomes": {},
    },
]

# Historico completo servido pelo raw.githubusercontent.com: 1 requisicao,
# sem bloqueio geografico e sem rate limit relevante. Vem sem premiacoes.
DATASETS: list[dict] = [
    {
        "nome": "eitchtee",
        "url": "https://raw.githubusercontent.com/eitchtee/loterias.json/main/data/{slug}.json",
        "nomes": {
            "megasena": "mega-sena", "duplasena": "dupla-sena",
            "diadesorte": "dia-de-sorte", "supersete": "super-sete",
            "maismilionaria": "mais-milionaria",
        },
    },
]

# Nome da modalidade no endpoint de download em lote da Caixa.
# Se um retornar 404, ajuste aqui (a Caixa usa o nome de exibicao).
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

# Quantas dezenas cada modalidade deve ter (valida integridade). 0 = nao checa.
DEZENAS_ESPERADAS = {
    "megasena": 6, "quina": 5, "lotomania": 20, "timemania": 7,
    "duplasena": 6, "diadesorte": 7, "supersete": 7, "maismilionaria": 6,
    "loteca": 0,
}

# Modalidades sem dezenas sorteadas (schema proprio)
SEM_DEZENAS = {"loteca"}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/140.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    # [FIX 6] A Caixa checa origem; sem isso o 403 e mais frequente.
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
USAR_DOWNLOAD_LOTE = True       # [FIX 4] tenta o XLS/HTML completo primeiro
PREENCHER_LACUNAS = True        # [FIX 3] varre buracos no meio do historico
MAX_LACUNAS_POR_RUN = 300       # trava de seguranca: nao vira maratona

# A Caixa serve servicebus2 com cadeia de certificado incompleta desde 2022.
# Mantido False para preservar o comportamento que ja funciona na sua maquina.
# Se quiser endurecer: baixe o .cer da Caixa e aponte VERIFY_CAIXA p/ o arquivo.
VERIFY_CAIXA: bool | str = False

# =============================================================================
# LOG
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("sync_loterias.log", encoding="utf-8")],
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
    return sorted(dados, key=lambda x: numero_concurso(x.get("concurso")), reverse=True)

def deduplicar_por_concurso(dados: list[dict]) -> list[dict]:
    """Ordem de entrada e preservada em empates (sort estavel): o 1o ganha."""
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

def salvar_json(caminho: str, dados: list, indent: int | None = None) -> bool:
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

# Disjuntor por host. Quando a Caixa bloqueia o IP, ela bloqueia TUDO:
# insistir 3x em cada concurso de 9 modalidades queima o timeout do job.
# Depois de N falhas seguidas num host, paramos de chamar esse host.
# Disjuntor por host, com religamento. Quando um host falha em sequencia,
# paramos de chama-lo - mas so por COOLDOWN_HOST segundos. Depois disso uma
# sondagem (1 tentativa, sem retry) testa se voltou. Como o main() percorre
# 9 modalidades num unico processo, isso permite que a Caixa volte a ser
# usada no meio da execucao se o problema for passageiro.
LIMITE_FALHAS_HOST = 5
COOLDOWN_HOST = 120.0
_falhas_host: dict[str, int] = {}
_desistidos: dict[str, float] = {}
_placar: dict[str, dict[str, int]] = {}

def _host(url: str) -> str:
    try:
        return url.split("/")[2]
    except IndexError:
        return url

def _marcar(host: str, chave: str) -> None:
    _placar.setdefault(host, {"ok": 0, "ausente": 0, "bloqueio": 0,
                              "indisponivel": 0, "rede": 0})[chave] += 1

def host_desistido(url: str) -> bool:
    """True so enquanto o cooldown nao venceu."""
    host = _host(url)
    desde = _desistidos.get(host)
    return desde is not None and (time.monotonic() - desde) < COOLDOWN_HOST

def get_com_retry(url: str, verify: bool | str = True, raw: bool = False) -> Any | None:
    host = _host(url)
    sondagem = False

    desde = _desistidos.get(host)
    if desde is not None:
        if (time.monotonic() - desde) < COOLDOWN_HOST:
            return None
        sondagem = True
        log.info(f"  ? Sondando {host} para ver se voltou...")

    limite = 1 if sondagem else MAX_RETRIES
    for tentativa in range(1, limite + 1):
        try:
            resposta = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT, verify=verify)
            if resposta.status_code == 200:
                _falhas_host[host] = 0
                if _desistidos.pop(host, None) is not None:
                    log.info(f"  OK {host} voltou - religado")
                _marcar(host, "ok")
                return resposta.content if raw else resposta.json()
            if resposta.status_code == 404:
                _falhas_host[host] = 0
                _desistidos.pop(host, None)
                _marcar(host, "ausente")   # host saudavel, recurso inexistente
                return None
            _marcar(host, "bloqueio" if resposta.status_code in (401, 403, 451) else "indisponivel")
            log.warning(f"! HTTP {resposta.status_code} em {url} (tent. {tentativa}/{limite})")
        except Exception as erro:
            _marcar(host, "rede")
            log.warning(f"! Erro em {url}: {erro} (tent. {tentativa}/{limite})")
        if tentativa < limite:
            time.sleep(RETRY_DELAY * tentativa)

    if sondagem:
        _desistidos[host] = time.monotonic()
        return None

    _falhas_host[host] = _falhas_host.get(host, 0) + 1
    if _falhas_host[host] >= LIMITE_FALHAS_HOST:
        _desistidos[host] = time.monotonic()
        log.warning(f"! {host} falhou {_falhas_host[host]}x seguidas - "
                    f"pausando este host por {int(COOLDOWN_HOST)}s")
    return None

def diagnosticar_fontes() -> None:
    """Diz, em uma linha por host, se o problema foi bloqueio ou queda."""
    if not _placar:
        return
    log.info(f"\n{'='*70}\n== DIAGNOSTICO DAS FONTES\n{'='*70}")
    for host, c in sorted(_placar.items()):
        total = sum(c.values())
        partes = [f"{c['ok']} ok"]
        if c["ausente"]:
            partes.append(f"{c['ausente']} sem o recurso (404)")
        if c["bloqueio"]:
            partes.append(f"{c['bloqueio']} bloqueio (401/403/451)")
        if c["indisponivel"]:
            partes.append(f"{c['indisponivel']} indisponivel (5xx)")
        if c["rede"]:
            partes.append(f"{c['rede']} erro de rede/timeout")
        log.info(f"  {host}: {', '.join(partes)}  [{total} req]")
        if c["ok"] == 0 and c["bloqueio"] and not c["indisponivel"] and not c["rede"]:
            log.info("     -> so 401/403/451: e bloqueio de acesso, nao queda do servico")
        elif c["ok"] == 0 and (c["indisponivel"] or c["rede"]):
            log.info("     -> 5xx/timeout: o servico esta instavel ou fora do ar")
        elif c["ok"] == 0 and c["ausente"]:
            log.info("     -> respondeu, mas nao tem os concursos pedidos (404)")

def fetch_caixa(loteria: str, concurso: int | str = "") -> dict | None:
    url = f"{CAIXA_URL}/{loteria}" if concurso == "" else f"{CAIXA_URL}/{loteria}/{concurso}"
    dados = get_com_retry(url, verify=VERIFY_CAIXA)
    return dados if isinstance(dados, dict) else None

# =============================================================================
# FORMATADORES / ADAPTADORES DE SCHEMA
# =============================================================================

def _premiacoes_caixa(dados: dict) -> list[dict]:
    return [{
        "descricao": p.get("descricaoFaixa", ""), "faixa": p.get("faixa", 0),
        "ganhadores": p.get("numeroDeGanhadores", 0), "valorPremio": p.get("valorPremio", 0.0),
    } for p in (dados.get("listaRateioPremio") or []) if isinstance(p, dict)]

def _jogos_loteca(dados: dict) -> list[dict]:
    """[FIX 2] A Loteca nao tem listaDezenas: tem 14 jogos de futebol.
    A 'coluna' (1 / X / 2) e o que o apostador marca, entao derivamos dela."""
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
            "casa": j.get("nomeEquipeUm", ""), "visitante": j.get("nomeEquipeDois", ""),
            "placar": [p1, p2], "coluna": coluna,
        })
    return sorted(jogos, key=lambda x: numero_concurso(x.get("jogo")))

def formatar_caixa(dados_caixa: dict, loteria: str) -> dict | None:
    """Payload oficial da Caixa -> schema interno."""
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
        or dados_caixa.get("listaDezenas2")   # variante observada
        or []
    )
    # Dupla Sena: 2o sorteio vem em listaDezenas2 (nao e trevo!)
    segundo = _dz(dados_caixa.get("listaDezenas2")) if loteria == "duplasena" else []
    if loteria == "duplasena":
        trevos = []

    item = {
        "loteria": loteria, "concurso": concurso, "data": dados_caixa.get("dataApuracao", ""),
        "local": f"{loc_str} em {mun_str}" if loc_str and mun_str else loc_str,
        "concursoEspecial": dados_caixa.get("indicadorConcursoEspecial") == 1,
        "dezenasOrdemSorteio": dezenas,
        # Super Sete e por coluna: a ordem E o resultado, nao ordenar.
        "dezenas": dezenas if loteria == "supersete" else sorted(dezenas),
        "trevos": trevos,
        "timeCoracao": dados_caixa.get("nomeTimeCoracao"),
        "mesSorte": dados_caixa.get("mesSorte"),
        "premiacoes": _premiacoes_caixa(dados_caixa),
        "estadosPremiados": [], "observacao": dados_caixa.get("observacao", ""),
        "acumulou": dados_caixa.get("acumulado", False),
        "proximoConcurso": dados_caixa.get("numeroConcursoProximo", 0),
        "dataProximoConcurso": dados_caixa.get("dataProximoConcurso", ""),
        "localGanhadores": [{
            "ganhadores": g.get("ganhadores", 1), "municipio": g.get("municipio", ""),
            "nomeFatansiaUL": "", "serie": "", "posicao": g.get("posicao", 1), "uf": g.get("uf", ""),
        } for g in (dados_caixa.get("listaMunicipioUFGanhadores") or []) if isinstance(g, dict)],
        "valorArrecadado": dados_caixa.get("valorArrecadado", 0.0),
        "valorAcumuladoConcurso_0_5": dados_caixa.get("valorAcumuladoConcurso_0_5", 0.0),
        "valorAcumuladoConcursoEspecial": dados_caixa.get("valorAcumuladoConcursoEspecial", 0.0),
        "valorAcumuladoProximoConcurso": dados_caixa.get("valorAcumuladoProximoConcurso", 0.0),
        "valorEstimadoProximoConcurso": dados_caixa.get("valorEstimadoProximoConcurso", 0.0),
        "fonte": "caixa",
    }
    if segundo:
        item["dezenas2"] = sorted(segundo)
    if loteria == "loteca":
        item["jogos"] = _jogos_loteca(dados_caixa)
    return item

def _adaptar_guto(item: dict, loteria: str) -> dict:
    """Espelhos herokuapp/gutotech: schema quase identico ao interno."""
    return {
        "loteria": loteria,
        "concurso": numero_concurso(item.get("concurso") or item.get("numero")),
        "data": item.get("data", ""), "local": item.get("local", ""),
        "dezenas": _dz(item.get("dezenas") or item.get("listaDezenas")),
        "dezenasOrdemSorteio": _dz(item.get("dezenasOrdemSorteio")),
        "trevos": _dz(item.get("trevos") or item.get("trevosSorteados")),
        "timeCoracao": item.get("timeCoracao"), "mesSorte": item.get("mesSorte"),
        "premiacoes": item.get("premiacoes") or [],
        "acumulou": item.get("acumulou", False),
        "fonte": "espelho-guto",
    }

def _adaptar_eitchtee(item: dict, loteria: str) -> dict:
    """Dataset do GitHub. Schema enxuto: concurso, data, resultado (ints).
    Nao traz premiacoes - o reparo dos recentes completa depois."""
    base = {
        "loteria": loteria,
        "concurso": numero_concurso(item.get("concurso")),
        "data": item.get("data", ""), "local": "",
        "dezenas": _dz(item.get("resultado")),
        "dezenasOrdemSorteio": _dz(item.get("resultado")),
        "trevos": _dz(item.get("trevos")),
        "timeCoracao": item.get("time_do_coracao"),
        "mesSorte": item.get("mes_da_sorte") or item.get("mes_sorte"),
        "premiacoes": [], "acumulou": item.get("acumulou", False),
        "fonte": "dataset-eitchtee",
    }
    segundo = _dz(item.get("resultado_2"))
    if segundo and loteria == "duplasena":
        base["dezenas2"] = sorted(segundo)
    return base

ADAPTADORES: dict[str, Callable[[dict, str], dict]] = {
    "guto": _adaptar_guto, "eitchtee": _adaptar_eitchtee,
}

def normalizar_item_generico(item: dict, loteria: str, schema: str = "guto") -> dict | None:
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

# [FIX 1] Campos que o historico resumido NAO pode perder.
CAMPOS_RESUMO_EXTRA = ("trevos", "dezenas2", "mesSorte", "timeCoracao", "jogos")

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
    """[FIX 7] Recusa registro incompleto em vez de gravar lixo silenciosamente."""
    if not item or numero_concurso(item.get("concurso")) <= 0:
        return False
    c = item["concurso"]

    if loteria in SEM_DEZENAS:
        if not item.get("jogos"):
            log.warning(f"! {loteria} #{c}: sem lista de jogos - descartado")
            return False
        return True

    esperado = DEZENAS_ESPERADAS.get(loteria, 0)
    dezenas = item.get("dezenas") or []
    if esperado and len(dezenas) != esperado:
        log.warning(f"! {loteria} #{c}: {len(dezenas)} dezenas (esperado {esperado}) - descartado")
        return False
    if loteria == "maismilionaria" and not item.get("trevos"):
        log.warning(f"! maismilionaria #{c}: trevos vazios - campo da API pode ter mudado")
    if loteria == "diadesorte" and not item.get("mesSorte"):
        log.warning(f"! diadesorte #{c}: mesSorte vazio")
    if loteria == "timemania" and not item.get("timeCoracao"):
        log.warning(f"! timemania #{c}: timeCoracao vazio")
    if loteria == "duplasena" and not item.get("dezenas2"):
        log.warning(f"! duplasena #{c}: 2o sorteio ausente")
    return True

# =============================================================================
# FONTE A: DOWNLOAD EM LOTE DA CAIXA  [FIX 4]
# =============================================================================

def _parse_tabela_caixa(conteudo: bytes, loteria: str) -> list[dict]:
    """O endpoint /resultados/download serve uma tabela HTML (extensao .xls).
    Extrai concurso, data e dezenas sem depender de pandas/openpyxl."""
    try:
        texto = conteudo.decode("utf-8", errors="replace")
    except Exception:
        return []

    if "<" not in texto:  # pode vir como CSV separado por ;
        return _parse_csv_caixa(texto, loteria)

    linhas = re.findall(r"<tr[^>]*>(.*?)</tr>", texto, re.S | re.I)
    registros: list[dict] = []
    for linha in linhas:
        celulas = [
            re.sub(r"<[^>]+>", "", c).replace("&nbsp;", " ").strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", linha, re.S | re.I)
        ]
        if len(celulas) < 3:
            continue
        concurso = numero_concurso(celulas[0])
        if concurso <= 0:
            continue
        data = celulas[1] if re.match(r"\d{2}/\d{2}/\d{4}", celulas[1]) else ""
        if not data:
            continue
        dezenas = [c.zfill(2) for c in celulas[2:] if re.fullmatch(r"\d{1,2}", c.strip())]
        esperado = DEZENAS_ESPERADAS.get(loteria, 0)
        if esperado:
            dezenas = dezenas[:esperado]
            if len(dezenas) < esperado:
                continue
        registros.append({
            "loteria": loteria, "concurso": concurso, "data": data,
            "dezenas": dezenas if loteria == "supersete" else sorted(dezenas),
            "dezenasOrdemSorteio": dezenas, "fonte": "caixa-download",
        })
    return registros

def _parse_csv_caixa(texto: str, loteria: str) -> list[dict]:
    registros: list[dict] = []
    for campos in csv.reader(io.StringIO(texto), delimiter=";"):
        if len(campos) < 3:
            continue
        concurso = numero_concurso(campos[0])
        if concurso <= 0 or not re.match(r"\d{2}/\d{2}/\d{4}", campos[1].strip()):
            continue
        dezenas = [c.strip().zfill(2) for c in campos[2:] if re.fullmatch(r"\d{1,2}", c.strip())]
        esperado = DEZENAS_ESPERADAS.get(loteria, 0)
        if esperado and len(dezenas) < esperado:
            continue
        if esperado:
            dezenas = dezenas[:esperado]
        registros.append({
            "loteria": loteria, "concurso": concurso, "data": campos[1].strip(),
            "dezenas": dezenas if loteria == "supersete" else sorted(dezenas),
            "dezenasOrdemSorteio": dezenas, "fonte": "caixa-download",
        })
    return registros

def fetch_download_lote(loteria: str) -> list[dict]:
    """1 requisicao -> historico completo. Evita milhares de chamadas."""
    modalidade = MODALIDADE_DOWNLOAD.get(loteria)
    if not modalidade or loteria in SEM_DEZENAS:
        return []
    url = f"{CAIXA_DOWNLOAD_URL}?modalidade={requests.utils.quote(modalidade)}"
    log.info(f"  v Tentando download em lote: {modalidade}")
    conteudo = get_com_retry(url, verify=VERIFY_CAIXA, raw=True)
    if not conteudo:
        log.warning("  ! Download em lote indisponivel")
        return []
    registros = _parse_tabela_caixa(conteudo, loteria)
    if registros:
        log.info(f"  OK Download em lote: {len(registros)} concursos em 1 requisicao")
    else:
        log.warning("  ! Download em lote veio sem registros utilizaveis")
    return registros

# =============================================================================
# FONTE B: ESPELHOS
# =============================================================================

def _slug_espelho(espelho: dict, loteria: str) -> str:
    return espelho["nomes"].get(loteria, loteria)

def _registros(bruto: Any) -> list:
    """Aceita lista crua ou objeto com a lista dentro."""
    if isinstance(bruto, list):
        return bruto
    if isinstance(bruto, dict):
        for chave in ("historico", "data", "resultados", "concursos"):
            if isinstance(bruto.get(chave), list):
                return bruto[chave]
    return []

def baixar_dataset(loteria: str) -> list[dict]:
    """Historico completo do GitHub: 1 requisicao, sem bloqueio de IP."""
    for fonte in DATASETS:
        slug = fonte["nomes"].get(loteria, loteria)
        bruto = get_com_retry(fonte["url"].format(slug=slug), verify=True)
        itens = []
        for reg in _registros(bruto):
            nrm = normalizar_item_generico(reg, loteria, "eitchtee")
            if nrm and validar(nrm, loteria):
                itens.append(nrm)
        if itens:
            log.info(f"  OK Dataset '{fonte['nome']}': {len(itens)} concursos em 1 requisicao")
            return itens
    return []

def fetch_lote(loteria: str) -> list[dict]:
    """Historico completo: espelho de API primeiro, depois dataset."""
    if not USAR_FONTE_LOTE:
        return []
    for espelho in ESPELHOS:
        slug = _slug_espelho(espelho, loteria)
        dados = get_com_retry(f"{espelho['base']}/{slug}", verify=True)
        itens = []
        for bruto in _registros(dados):
            nrm = normalizar_item_generico(bruto, loteria, espelho["schema"])
            if nrm and validar(nrm, loteria):
                itens.append(nrm)
        if itens:
            log.info(f"  OK Espelho '{espelho['nome']}': {len(itens)} concursos")
            return itens
    return baixar_dataset(loteria)

def fetch_concurso_qualquer_fonte(loteria: str, concurso: int) -> dict | None:
    """Caixa primeiro; se falhar, tenta cada espelho para esse concurso."""
    dados = fetch_caixa(loteria, concurso)
    if dados:
        item = formatar_caixa(dados, loteria)
        if item and validar(item, loteria):
            return item
    for espelho in ESPELHOS:
        slug = _slug_espelho(espelho, loteria)
        bruto = get_com_retry(f"{espelho['base']}/{slug}/{concurso}", verify=True)
        if isinstance(bruto, dict):
            item = normalizar_item_generico(bruto, loteria, espelho["schema"])
            if item and validar(item, loteria):
                return item
    return None

def obter_concurso_atual(loteria: str) -> tuple[int, dict | None]:
    """Consulta TODAS as fontes e fica com o concurso mais alto.

    Cada fonte atrasa de um jeito diferente, e nem sempre a mesma. Parar na
    primeira que responde entrega dado velho de graca.
    """
    candidatos: list[tuple[str, dict]] = []

    dados = fetch_caixa(loteria)
    if dados:
        item = formatar_caixa(dados, loteria)
        if item and validar(item, loteria):
            candidatos.append(("caixa", item))
    else:
        log.warning("  ! Caixa indisponivel (esperado fora do Brasil)")

    for espelho in ESPELHOS:
        slug = _slug_espelho(espelho, loteria)
        for sufixo in ("latest", "ultimo"):
            bruto = get_com_retry(f"{espelho['base']}/{slug}/{sufixo}", verify=True)
            if isinstance(bruto, dict):
                item = normalizar_item_generico(bruto, loteria, espelho["schema"])
                if item and validar(item, loteria):
                    candidatos.append((espelho["nome"], item))
                    break

    dataset = baixar_dataset(loteria)
    if dataset:
        candidatos.append(("dataset", ordenar_por_concurso(dataset)[0]))

    if not candidatos:
        # Ultimo recurso: o endpoint de historico completo pode responder mesmo
        # quando /latest e /<concurso> falham.
        log.warning("  ! Tentando o historico completo como ultimo recurso...")
        lote = fetch_lote(loteria)
        if lote:
            topo = ordenar_por_concurso(lote)[0]
            log.info(f"  OK Concurso atual via historico completo: #{topo['concurso']}")
            return topo["concurso"], topo
        return 0, None

    for nome, item in sorted(candidatos, key=lambda c: c[1]["concurso"], reverse=True):
        log.info(f"     {nome:<12} -> #{item['concurso']} ({item.get('data','')})")

    nome, melhor = max(candidatos, key=lambda c: c[1]["concurso"])
    log.info(f"  OK Mais fresco: #{melhor['concurso']} via {nome}")
    return melhor["concurso"], melhor

# =============================================================================
# LOGICA CORE
# =============================================================================

def reconstruir_completo(loteria: str, concurso_mais_recente: int) -> list[dict]:
    log.info(f"  @ Reconstruindo {loteria.upper()} de 1 a #{concurso_mais_recente}...")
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

    faltando = [n for n in range(1, concurso_mais_recente + 1) if n not in ids]
    if faltando:
        log.info(f"  @ {len(faltando)} concurso(s) faltando - buscando um a um")
    for i, numero in enumerate(faltando, 1):
        item = fetch_concurso_qualquer_fonte(loteria, numero)
        if item:
            completos.append(item)
            ids.add(item["concurso"])
        if i % 50 == 0:
            log.info(f"     ... {i}/{len(faltando)}")
        time.sleep(DELAY_ENTRE_REQ)
    return deduplicar_por_concurso(completos)

def preencher_lacunas(loteria: str, todos: list[dict], alvo: int) -> list[dict]:
    """[FIX 3] Buracos NO MEIO do historico, nao so acima do topo."""
    if not PREENCHER_LACUNAS:
        return []
    existentes = {numero_concurso(i.get("concurso")) for i in todos}
    faltando = [n for n in range(1, alvo + 1) if n not in existentes]
    if not faltando:
        return []

    total = len(faltando)
    if total > MAX_LACUNAS_POR_RUN:
        log.warning(f"  ! {total} lacunas; buscando {MAX_LACUNAS_POR_RUN} nesta execucao")
        faltando = faltando[:MAX_LACUNAS_POR_RUN]

    log.info(f"  ? Preenchendo {len(faltando)} lacuna(s): {faltando[:8]}{'...' if len(faltando) > 8 else ''}")
    recuperados = []
    for numero in faltando:
        item = fetch_concurso_qualquer_fonte(loteria, numero)
        if item:
            recuperados.append(item)
        time.sleep(DELAY_ENTRE_REQ)
    log.info(f"  OK {len(recuperados)}/{len(faltando)} lacuna(s) recuperada(s)")
    return recuperados

def process_loteria(loteria: str) -> bool:
    log.info(f"\n{'='*70}\n>> SINCRONIZANDO {loteria.upper()}\n{'='*70}")
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    cam_todos = os.path.join(OUTPUT_DIR, f"{loteria}_todos.json")
    cam_ultimos = os.path.join(OUTPUT_DIR, f"{loteria}_ultimos_10.json")

    # Passo 1: dado mais fresco disponivel (injecao direta)
    concurso_atual, dados_recente = obter_concurso_atual(loteria)
    if concurso_atual <= 0 or not dados_recente:
        log.error(f"X Falha fatal: impossivel obter concurso atual de {loteria.upper()}.")
        return False

    todos = ler_json(cam_todos)
    ultimos_existentes = ler_json(cam_ultimos)

    # Guarda os registros COMPLETOS obtidos nesta execucao. O _todos.json
    # guarda so o resumo, mas o _ultimos_10.json precisa do registro inteiro -
    # e sem isso, com a Caixa bloqueada, ele sairia com 1 registro so.
    completos_memoria: list[dict] = [dados_recente]

    reconstruido = False
    if not todos:
        completos = reconstruir_completo(loteria, concurso_atual)
        completos_memoria.extend(completos)
        todos = deduplicar_por_concurso([resumir(i) for i in completos])
        reconstruido = bool(todos)
    else:
        todos = deduplicar_por_concurso([
            {**i, "concurso": numero_concurso(i.get("concurso"))}
            for i in todos if isinstance(i, dict)
        ])

    ultimo_salvo = max((numero_concurso(i.get("concurso")) for i in todos), default=0)

    # Passo 2: novos concursos + lacunas
    novos: list[dict] = []
    if concurso_atual > ultimo_salvo:
        log.info(f"  * Novo concurso: #{ultimo_salvo} -> #{concurso_atual}")
        novos.append(dados_recente)  # injecao direta garantida
        for numero in range(ultimo_salvo + 1, concurso_atual):
            item = fetch_concurso_qualquer_fonte(loteria, numero)
            if item:
                novos.append(item)
            time.sleep(DELAY_ENTRE_REQ)
    else:
        log.info("  OK Historico ja possui o concurso atual.")

    novos.extend(preencher_lacunas(loteria, todos, concurso_atual))
    completos_memoria.extend(novos)

    if novos:
        todos = deduplicar_por_concurso(todos + [resumir(i) for i in novos])
    # Salva se houve concurso novo, lacuna preenchida OU reconstrucao do zero.
    if novos or reconstruido:
        if salvar_json(cam_todos, todos):
            log.info(f"  OK Historico atualizado: {len(todos)} concursos")
    faltam = concurso_atual - len({numero_concurso(i.get('concurso')) for i in todos})
    if faltam > 0:
        log.warning(f"  ! Ainda faltam {faltam} concurso(s) no historico")

    # Passo 3: ultimos N (bypass anti-bot)
    ultimos_novos: list[dict] = []
    if VALIDAR_10_NA_CAIXA and not host_desistido(CAIXA_URL):
        inicio = max(1, concurso_atual - ULTIMOS_QTD + 1)
        for numero in range(concurso_atual - 1, inicio - 1, -1):
            if host_desistido(CAIXA_URL):
                break
            dados = fetch_caixa(loteria, numero)
            if dados:
                item = formatar_caixa(dados, loteria)
                if item and validar(item, loteria):
                    ultimos_novos.append(item)
            time.sleep(DELAY_ENTRE_REQ)

    # Se a Caixa esta bloqueada, completa com o espelho/dataset ja baixado.
    faltando_ultimos = ULTIMOS_QTD - len({numero_concurso(i.get("concurso"))
                                          for i in [dados_recente] + ultimos_novos})
    if faltando_ultimos > 0:
        lote = [i for i in completos_memoria if isinstance(i, dict)]
        if len(lote) < ULTIMOS_QTD:
            lote.extend(fetch_lote(loteria))
        # Dedup ANTES de cortar: dados_recente tambem esta no lote, e cortar
        # primeiro gastaria uma das 10 vagas com a duplicata.
        ultimos_novos.extend(deduplicar_por_concurso(lote)[:ULTIMOS_QTD])

    # Fresco tem prioridade: dedup estavel mantem o primeiro de cada concurso.
    mesclado = [dados_recente] + ultimos_novos + [
        i for i in ultimos_existentes if isinstance(i, dict)
    ]
    ultimos_finais = deduplicar_por_concurso(mesclado)[:ULTIMOS_QTD]
    if not ultimos_finais:
        log.error("X Nenhum registro para os ultimos concursos.")
        return False
    if len(ultimos_finais) < ULTIMOS_QTD:
        log.warning(f"  ! So {len(ultimos_finais)} registro(s) para os ultimos "
                    f"{ULTIMOS_QTD} - fontes incompletas nesta execucao")

    if salvar_json(cam_ultimos, ultimos_finais, indent=2):
        log.info(f"  OK Ultimos {ULTIMOS_QTD} atualizados. Topo: #{ultimos_finais[0]['concurso']}")
        return True
    return False

def main() -> None:
    log.info(f"\n{'='*70}\n>> LotoLab Brasil - Sincronizacao Multi-Fonte v2\n{'='*70}")
    resultados = {loteria: False for loteria in LOTERIAS}
    for loteria in LOTERIAS:
        try:
            resultados[loteria] = process_loteria(loteria)
        except Exception as erro:
            log.exception(f"XX Erro inesperado em {loteria.upper()}: {erro}")
        time.sleep(0.5)

    log.info(f"\n{'='*70}\n== RELATORIO FINAL\n{'='*70}")
    for loteria, sucesso in resultados.items():
        if not sucesso:
            log.error(f"X {loteria.upper():<18} -> falha na sincronizacao")
            continue
        ultimos = ler_json(os.path.join(OUTPUT_DIR, f"{loteria}_ultimos_10.json"))
        todos = ler_json(os.path.join(OUTPUT_DIR, f"{loteria}_todos.json"))
        topo = numero_concurso(ultimos[0].get("concurso")) if ultimos else 0
        fonte = ultimos[0].get("fonte", "?") if ultimos else "?"
        log.info(f"OK {loteria.upper():<18} -> topo: #{topo:<6} hist: {len(todos):<6} fonte: {fonte}")

    ok = sum(1 for v in resultados.values() if v)
    log.info(f"\n{ok}/{len(LOTERIAS)} modalidades sincronizadas")
    diagnosticar_fontes()

if __name__ == "__main__":
    main()
