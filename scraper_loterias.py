"""
===============================================================================
SYNC LOTERIAS — LotoLab Brasil (Otimizado para GitHub Actions / Circuit Breaker)
===============================================================================
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import urllib3

try:
    from curl_cffi import requests as cffi_requests
    USAR_CURL_CFFI = True
except ImportError:
    import requests as std_requests
    USAR_CURL_CFFI = False

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# =============================================================================
# CONFIGURAÇÃO OTIMIZADA PARA GITHUB ACTIONS
# =============================================================================

LOTERIAS = [
    "megasena", "quina", "lotomania", "timemania", "duplasena",
    "diadesorte", "supersete", "maismilionaria",
]

CAIXA_URL = "https://servicebus2.caixa.gov.br/portaldeloterias/api"
HEROKU_URL = "https://loteriascaixa-api.herokuapp.com/api"
OUTPUT_DIR = "dados_loterias"

HEADERS = {
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://loterias.caixa.gov.br/",
}

# Timeouts curtos para não travar o runner do GitHub Actions
MAX_RETRIES = 2
RETRY_DELAY = 1.0
REQUEST_TIMEOUT = 6
DELAY_ENTRE_REQ = 0.25

ULTIMOS_QTD = 10
VALIDAR_10_NA_CAIXA = True
USAR_FONTE_LOTE = True

# Circuit Breaker: se a Caixa bloquear o IP do GitHub Actions, evita perder tempo
CAIXA_BLOQUEADA = False

# =============================================================================
# LOG
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger(__name__)

# =============================================================================
# UTILITÁRIOS
# =============================================================================

def numero_concurso(valor: Any) -> int:
    try:
        return 0 if valor is None else int(str(valor).strip())
    except (TypeError, ValueError):
        return 0

def ordenar_por_concurso(dados: list[dict]) -> list[dict]:
    return sorted(dados, key=lambda x: numero_concurso(x.get("concurso")), reverse=True)

def deduplicar_por_concurso(dados: list[dict]) -> list[dict]:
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
        log.error(f"❌ Erro ao salvar {caminho}: {erro}")
        return False

# =============================================================================
# HTTP E CIRCUIT BREAKER
# =============================================================================

def get_com_retry(url: str, verify: bool = True, is_caixa: bool = False) -> Any | None:
    global CAIXA_BLOQUEADA

    if is_caixa and CAIXA_BLOQUEADA:
        return None

    for tentativa in range(1, MAX_RETRIES + 1):
        try:
            if USAR_CURL_CFFI:
                resposta = cffi_requests.get(
                    url,
                    headers=HEADERS,
                    timeout=REQUEST_TIMEOUT,
                    verify=verify,
                    impersonate="chrome",
                )
            else:
                fallback_headers = {
                    **HEADERS,
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/140.0.0.0 Safari/537.36"
                    ),
                }
                resposta = std_requests.get(
                    url,
                    headers=fallback_headers,
                    timeout=REQUEST_TIMEOUT,
                    verify=verify,
                )

            if resposta.status_code == 200:
                return resposta.json()

            log.warning(f"⚠️ HTTP {resposta.status_code} em {url} (tentativa {tentativa}/{MAX_RETRIES})")
            if is_caixa and resposta.status_code in (403, 429, 503):
                CAIXA_BLOQUEADA = True
                log.warning("🚫 Caixa bloqueou o IP do runner (WAF/Geoblock). Ativando fallback imediato.")
                return None

        except Exception as erro:
            log.warning(f"⚠️ Timeout/Erro em {url}: {type(erro).__name__} (tentativa {tentativa}/{MAX_RETRIES})")
            if is_caixa and tentativa == MAX_RETRIES:
                CAIXA_BLOQUEADA = True
                log.warning("🚫 Caixa inacessível neste IP. Alternando todas as consultas para API de backup.")
                return None

        if tentativa < MAX_RETRIES:
            time.sleep(RETRY_DELAY * tentativa)

    return None

def fetch_caixa(loteria: str, concurso: int | str = "") -> dict | None:
    url = f"{CAIXA_URL}/{loteria}" if concurso == "" else f"{CAIXA_URL}/{loteria}/{concurso}"
    dados = get_com_retry(url, verify=False, is_caixa=True)
    return dados if isinstance(dados, dict) else None

def fetch_lote(loteria: str) -> list[dict] | None:
    dados = get_com_retry(f"{HEROKU_URL}/{loteria}", verify=True, is_caixa=False)
    if not isinstance(dados, list):
        return None
    return [i for i in dados if isinstance(i, dict) and numero_concurso(i.get("concurso") or i.get("numero")) > 0]

# =============================================================================
# NORMALIZAÇÃO
# =============================================================================

def formatar_caixa(dados_caixa: dict, loteria: str) -> dict | None:
    if not isinstance(dados_caixa, dict):
        return None
    concurso = numero_concurso(dados_caixa.get("numero"))
    if concurso <= 0:
        return None

    dezenas_brutas = dados_caixa.get("listaDezenas") or []
    dezenas = [str(d).zfill(2) for d in dezenas_brutas if d is not None and str(d).strip() != ""]
    if not dezenas:
        return None

    dezenas_2_brutas = dados_caixa.get("listaDezenasSegundoSorteio") or []
    dezenas_2 = [str(d).zfill(2) for d in dezenas_2_brutas if d is not None and str(d).strip() != ""]

    premiacoes = [{
        "descricao": p.get("descricaoFaixa", ""),
        "faixa": p.get("faixa", 0),
        "ganhadores": p.get("numeroDeGanhadores", 0),
        "valorPremio": p.get("valorPremio", 0.0),
    } for p in (dados_caixa.get("listaRateioPremio") or []) if isinstance(p, dict)]

    locais = [{
        "ganhadores": g.get("ganhadores", 1),
        "municipio": g.get("municipio", ""),
        "nomeFatansiaUL": "",
        "serie": "",
        "posicao": g.get("posicao", 1),
        "uf": g.get("uf", ""),
    } for g in (dados_caixa.get("listaMunicipioUFGanhadores") or []) if isinstance(g, dict)]

    loc_str = dados_caixa.get("localSorteio", "")
    mun_str = dados_caixa.get("nomeMunicipioUFSorteio", "")

    trevos_brutos = (
        dados_caixa.get("trevosSorteados")
        or dados_caixa.get("trevos")
        or dados_caixa.get("listaDezenasTrevos")
        or []
    )
    trevos = [str(t).zfill(2) for t in trevos_brutos if t is not None and str(t).strip() != ""]

    resultado = {
        "loteria": loteria,
        "concurso": concurso,
        "data": dados_caixa.get("dataApuracao", ""),
        "local": f"{loc_str} em {mun_str}" if loc_str and mun_str else loc_str,
        "concursoEspecial": dados_caixa.get("indicadorConcursoEspecial") == 1,
        "dezenasOrdemSorteio": dezenas,
        "dezenas": dezenas if loteria == "supersete" else sorted(dezenas),
        "trevos": trevos,
        "timeCoracao": dados_caixa.get("nomeTimeCoracao"),
        "mesSorte": dados_caixa.get("mesSorte"),
        "premiacoes": premiacoes,
        "estadosPremiados": [],
        "observacao": dados_caixa.get("observacao", ""),
        "acumulou": dados_caixa.get("acumulado", False),
        "proximoConcurso": dados_caixa.get("numeroConcursoProximo", 0),
        "dataProximoConcurso": dados_caixa.get("dataProximoConcurso", ""),
        "localGanhadores": locais,
        "valorArrecadado": dados_caixa.get("valorArrecadado", 0.0),
        "valorAcumuladoConcurso_0_5": dados_caixa.get("valorAcumuladoConcurso_0_5", 0.0),
        "valorAcumuladoConcursoEspecial": dados_caixa.get("valorAcumuladoConcursoEspecial", 0.0),
        "valorAcumuladoProximoConcurso": dados_caixa.get("valorAcumuladoProximoConcurso", 0.0),
        "valorEstimadoProximoConcurso": dados_caixa.get("valorEstimadoProximoConcurso", 0.0),
    }

    if dezenas_2:
        resultado["dezenasOrdemSorteio2"] = dezenas_2
        resultado["dezenasSegundoSorteio"] = sorted(dezenas_2)

    return resultado

def normalizar_item_generico(item: dict, loteria: str) -> dict | None:
    if not isinstance(item, dict):
        return None
    concurso = numero_concurso(item.get("concurso") or item.get("numero") or item.get("numeroConcurso"))
    if concurso <= 0:
        return None

    dez = item.get("dezenas") or item.get("listaDezenas") or []
    dez_str = [str(d).zfill(2) for d in dez if d is not None and str(d).strip() != ""] if isinstance(dez, list) else []
    if not dez_str:
        return None

    copia = dict(item)
    copia["concurso"] = concurso
    copia["loteria"] = copia.get("loteria") or loteria
    copia["dezenas"] = dez_str if loteria == "supersete" else sorted(dez_str)

    dez2 = copia.get("dezenasSegundoSorteio") or copia.get("listaDezenasSegundoSorteio") or []
    if isinstance(dez2, list) and dez2:
        dez2_str = [str(d).zfill(2) for d in dez2 if d is not None and str(d).strip() != ""]
        if dez2_str:
            copia["dezenasSegundoSorteio"] = sorted(dez2_str)

    ordem = copia.get("dezenasOrdemSorteio")
    copia["dezenasOrdemSorteio"] = [str(d).zfill(2) for d in ordem] if isinstance(ordem, list) else copia["dezenas"]

    trv = (
        copia.get("trevosSorteados")
        or copia.get("trevos")
        or copia.get("listaDezenasTrevos")
        or []
    )
    copia["trevos"] = [str(t).zfill(2) for t in trv] if isinstance(trv, list) else []

    return copia

def resumir(jogo: dict) -> dict:
    resumo = {
        "concurso": numero_concurso(jogo.get("concurso")),
        "data": jogo.get("data", ""),
        "dezenas": jogo.get("dezenas", []),
    }
    if jogo.get("dezenasSegundoSorteio"):
        resumo["dezenasSegundoSorteio"] = jogo["dezenasSegundoSorteio"]
    if jogo.get("trevos"):
        resumo["trevos"] = jogo["trevos"]
    return resumo

# =============================================================================
# LÓGICA CORE
# =============================================================================

def process_loteria(loteria: str) -> bool:
    log.info(f"\n🔄 SINCRONIZANDO {loteria.upper()}")
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    cam_todos = os.path.join(OUTPUT_DIR, f"{loteria}_todos.json")
    cam_ultimos = os.path.join(OUTPUT_DIR, f"{loteria}_ultimos_10.json")

    dados_recente = None
    lote_normalizado: list[dict] = []

    # 1. Tenta Caixa oficial (se não estiver bloqueada pelo Circuit Breaker)
    if not CAIXA_BLOQUEADA:
        dados_caixa = fetch_caixa(loteria)
        if dados_caixa:
            dados_recente = formatar_caixa(dados_caixa, loteria)
            if not dados_recente:
                num_atual = numero_concurso(dados_caixa.get("numero"))
                if num_atual > 1:
                    dados_ant = fetch_caixa(loteria, num_atual - 1)
                    if dados_ant:
                        dados_recente = formatar_caixa(dados_ant, loteria)

    # 2. Se Caixa falhou ou está bloqueada, puxa tudo direto da API de lote (1 única requisição!)
    if not dados_recente or CAIXA_BLOQUEADA:
        dados_lote = fetch_lote(loteria)
        if dados_lote:
            for item in ordenar_por_concurso(dados_lote):
                nrm = normalizar_item_generico(item, loteria)
                if nrm and nrm["concurso"] > 0:
                    lote_normalizado.append(nrm)
            lote_normalizado = deduplicar_por_concurso(lote_normalizado)
            if lote_normalizado:
                dados_recente = lote_normalizado[0]

    if not dados_recente:
        log.error(f"❌ Falha ao obter dados de {loteria.upper()} em todas as fontes.")
        return False

    concurso_atual = dados_recente["concurso"]
    todos = ler_json(cam_todos)
    ultimos_existentes = ler_json(cam_ultimos)

    # Se não tem histórico local ainda e já baixou o lote completo, usa ele direto!
    if not todos and lote_normalizado:
        todos = deduplicar_por_concurso([resumir(i) for i in lote_normalizado])
        salvar_json(cam_todos, todos)
    else:
        todos_validos = [
            {**i, "concurso": numero_concurso(i.get("concurso"))}
            for i in todos
            if isinstance(i, dict) and i.get("dezenas")
        ]
        todos = deduplicar_por_concurso(todos_validos)

    ultimo_salvo = max((numero_concurso(item.get("concurso")) for item in todos), default=0)

    if concurso_atual > ultimo_salvo:
        log.info(f"⚡ Novo concurso: #{ultimo_salvo} -> #{concurso_atual}")
        novos = [dados_recente]

        if concurso_atual - ultimo_salvo > 1:
            if lote_normalizado:
                novos.extend([i for i in lote_normalizado if ultimo_salvo < i["concurso"] < concurso_atual])
            elif not CAIXA_BLOQUEADA:
                for numero in range(ultimo_salvo + 1, concurso_atual):
                    d = fetch_caixa(loteria, numero)
                    if d:
                        fmt = formatar_caixa(d, loteria)
                        if fmt:
                            novos.append(fmt)
                    time.sleep(DELAY_ENTRE_REQ)

        todos.extend([resumir(item) for item in novos])
        todos = deduplicar_por_concurso(todos)
        salvar_json(cam_todos, todos)
        log.info("✅ Histórico (_todos.json) atualizado.")
    else:
        log.info(f"✅ Histórico já atualizado (#{concurso_atual}).")

    # Atualização dos 10 Últimos
    ultimos_novos = []
    if lote_normalizado:
        ultimos_novos = lote_normalizado[:ULTIMOS_QTD]
    elif VALIDAR_10_NA_CAIXA and not CAIXA_BLOQUEADA:
        inicio = max(1, concurso_atual - ULTIMOS_QTD + 1)
        for numero in range(concurso_atual - 1, inicio - 1, -1):
            d = fetch_caixa(loteria, numero)
            if d:
                fmt = formatar_caixa(d, loteria)
                if fmt:
                    ultimos_novos.append(fmt)
            time.sleep(DELAY_ENTRE_REQ)

    mesclado = [dados_recente] + ultimos_novos + [u for u in ultimos_existentes if u.get("dezenas")]
    ultimos_finais = deduplicar_por_concurso(mesclado)[:ULTIMOS_QTD]

    if salvar_json(cam_ultimos, ultimos_finais, indent=2):
        log.info(f"✅ Últimos 10 salvos. Topo: #{ultimos_finais[0]['concurso']}")
        return True
    return False

def main() -> None:
    log.info("🚀 Iniciando sincronização...")
    for loteria in LOTERIAS:
        try:
            process_loteria(loteria)
        except Exception as erro:
            log.exception(f"💥 Erro em {loteria.upper()}: {erro}")

if __name__ == "__main__":
    main()
