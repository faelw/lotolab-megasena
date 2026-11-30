"""
===============================================================================
SYNC LOTERIAS — LotoLab Brasil (Versão Definitiva para GitHub Actions)
Fontes: Caixa Oficial + Guidi API + Vercel API + Heroku API
Recursos: Circuit Breaker, Seleção por Maior Concurso, Dupla Sena, Super Sete e +Milionária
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
# CONFIGURAÇÃO
# =============================================================================

LOTERIAS = [
    "megasena", "quina", "lotomania", "timemania", "duplasena",
    "diadesorte", "supersete", "maismilionaria",
]

CAIXA_URL = "https://servicebus2.caixa.gov.br/portaldeloterias/api"
GUIDI_URL = "https://api.guidi.dev.br/loteria"
VERCEL_URL = "https://loteriascaixa-api.vercel.app/api"
HEROKU_URL = "https://loteriascaixa-api.herokuapp.com/api"

OUTPUT_DIR = "dados_loterias"

HEADERS = {
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}

MAX_RETRIES = 2
RETRY_DELAY = 1.0
REQUEST_TIMEOUT = 8
DELAY_ENTRE_REQ = 0.25

ULTIMOS_QTD = 10

# Circuit Breakers individuais por provedor (evita travar o runner se um IP for bloqueado)
BLOQUEADO = {
    "caixa": False,
    "guidi": False,
    "vercel": False,
    "heroku": False,
}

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
# HTTP E CIRCUIT BREAKER POR PROVEDOR
# =============================================================================

def get_com_retry(url: str, provedor: str, verify: bool = True) -> Any | None:
    if BLOQUEADO.get(provedor, False):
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

            log.warning(f"⚠️ [{provedor.upper()}] HTTP {resposta.status_code} em {url} ({tentativa}/{MAX_RETRIES})")
            if resposta.status_code in (403, 429, 503):
                BLOQUEADO[provedor] = True
                log.warning(f"🚫 Provedor {provedor.upper()} bloqueado/indisponível. Ignorando nas próximas chamadas.")
                return None

        except Exception as erro:
            log.warning(f"⚠️ [{provedor.upper()}] Erro/Timeout ({type(erro).__name__}) em {url} ({tentativa}/{MAX_RETRIES})")
            if tentativa == MAX_RETRIES:
                BLOQUEADO[provedor] = True
                log.warning(f"🚫 Provedor {provedor.upper()} marcado como offline nesta execução.")
                return None

        if tentativa < MAX_RETRIES:
            time.sleep(RETRY_DELAY * tentativa)

    return None

# =============================================================================
# NORMALIZAÇÃO DE DADOS
# =============================================================================

def formatar_padrao_caixa(dados_brutos: dict, loteria: str) -> dict | None:
    """Normaliza respostas no schema oficial da Caixa (Caixa Oficial e Guidi API)."""
    if not isinstance(dados_brutos, dict):
        return None
    concurso = numero_concurso(dados_brutos.get("numero") or dados_brutos.get("concurso"))
    if concurso <= 0:
        return None

    dezenas_brutas = dados_brutos.get("listaDezenas") or dados_brutos.get("dezenas") or []
    dezenas = [str(d).zfill(2) for d in dezenas_brutas if d is not None and str(d).strip() != ""]
    if not dezenas:
        return None

    dezenas_2_brutas = (
        dados_brutos.get("listaDezenasSegundoSorteio")
        or dados_brutos.get("dezenasSegundoSorteio")
        or []
    )
    dezenas_2 = [str(d).zfill(2) for d in dezenas_2_brutas if d is not None and str(d).strip() != ""]

    premiacoes = [{
        "descricao": p.get("descricaoFaixa", ""),
        "faixa": p.get("faixa", 0),
        "ganhadores": p.get("numeroDeGanhadores", 0),
        "valorPremio": p.get("valorPremio", 0.0),
    } for p in (dados_brutos.get("listaRateioPremio") or []) if isinstance(p, dict)]

    locais = [{
        "ganhadores": g.get("ganhadores", 1),
        "municipio": g.get("municipio", ""),
        "nomeFatansiaUL": "",
        "serie": "",
        "posicao": g.get("posicao", 1),
        "uf": g.get("uf", ""),
    } for g in (dados_brutos.get("listaMunicipioUFGanhadores") or []) if isinstance(g, dict)]

    loc_str = dados_brutos.get("localSorteio", "")
    mun_str = dados_brutos.get("nomeMunicipioUFSorteio", "")

    trevos_brutos = (
        dados_brutos.get("trevosSorteados")
        or dados_brutos.get("trevos")
        or dados_brutos.get("listaDezenasTrevos")
        or []
    )
    trevos = [str(t).zfill(2) for t in trevos_brutos if t is not None and str(t).strip() != ""]

    resultado = {
        "loteria": loteria,
        "concurso": concurso,
        "data": dados_brutos.get("dataApuracao") or dados_brutos.get("data") or "",
        "local": f"{loc_str} em {mun_str}" if loc_str and mun_str else loc_str,
        "concursoEspecial": dados_brutos.get("indicadorConcursoEspecial") == 1,
        "dezenasOrdemSorteio": dezenas,
        "dezenas": dezenas if loteria == "supersete" else sorted(dezenas),
        "trevos": trevos,
        "timeCoracao": dados_brutos.get("nomeTimeCoracao") or dados_brutos.get("timeCoracao"),
        "mesSorte": dados_brutos.get("mesSorte"),
        "premiacoes": premiacoes,
        "estadosPremiados": [],
        "observacao": dados_brutos.get("observacao", ""),
        "acumulou": dados_brutos.get("acumulado", False),
        "proximoConcurso": dados_brutos.get("numeroConcursoProximo", 0),
        "dataProximoConcurso": dados_brutos.get("dataProximoConcurso", ""),
        "localGanhadores": locais,
        "valorArrecadado": dados_brutos.get("valorArrecadado", 0.0),
        "valorAcumuladoConcurso_0_5": dados_brutos.get("valorAcumuladoConcurso_0_5", 0.0),
        "valorAcumuladoConcursoEspecial": dados_brutos.get("valorAcumuladoConcursoEspecial", 0.0),
        "valorAcumuladoProximoConcurso": dados_brutos.get("valorAcumuladoProximoConcurso", 0.0),
        "valorEstimadoProximoConcurso": dados_brutos.get("valorEstimadoProximoConcurso", 0.0),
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
# BUSCA EM CASCATA COM ELEIÇÃO DO CONCURSO MAIS RECENTE
# =============================================================================

def buscar_concurso_especifico(loteria: str, concurso: int) -> tuple[dict | None, str]:
    """Busca um número de concurso específico para preenchimento de lacunas."""
    dados_caixa = get_com_retry(f"{CAIXA_URL}/{loteria}/{concurso}", provedor="caixa", verify=False)
    if isinstance(dados_caixa, dict):
        fmt = formatar_padrao_caixa(dados_caixa, loteria)
        if fmt:
            return fmt, "CAIXA"

    dados_guidi = get_com_retry(f"{GUIDI_URL}/{loteria}/{concurso}", provedor="guidi", verify=True)
    if isinstance(dados_guidi, dict):
        fmt = formatar_padrao_caixa(dados_guidi, loteria)
        if fmt:
            return fmt, "GUIDI"

    return None, ""

def buscar_lote_fallback(loteria: str) -> tuple[list[dict], str]:
    """Busca histórico em lote nas APIs espelho (Vercel -> Heroku)."""
    for provedor, base_url in [("vercel", VERCEL_URL), ("heroku", HEROKU_URL)]:
        dados = get_com_retry(f"{base_url}/{loteria}", provedor=provedor, verify=True)
        if isinstance(dados, list) and dados:
            normalizados = []
            for item in ordenar_por_concurso(dados):
                nrm = normalizar_item_generico(item, loteria)
                if nrm and nrm["concurso"] > 0:
                    normalizados.append(nrm)
            normalizados = deduplicar_por_concurso(normalizados)
            if normalizados:
                return normalizados, provedor.upper()
    return [], ""

def buscar_melhor_concurso(loteria: str) -> tuple[dict | None, str, list[dict]]:
    """
    Consulta todas as fontes disponíveis e retorna aquela com o MAIOR número
    de concurso (impede ficar preso em um espelho atrasado no fim de semana).
    """
    candidatos: list[tuple[int, dict, str]] = []
    lote_normalizado: list[dict] = []

    # 1. Caixa Oficial
    dados_caixa = get_com_retry(f"{CAIXA_URL}/{loteria}", provedor="caixa", verify=False)
    if isinstance(dados_caixa, dict):
        fmt = formatar_padrao_caixa(dados_caixa, loteria)
        if not fmt:
            num = numero_concurso(dados_caixa.get("numero"))
            if num > 1:
                dados_ant = get_com_retry(f"{CAIXA_URL}/{loteria}/{num - 1}", provedor="caixa", verify=False)
                if isinstance(dados_ant, dict):
                    fmt = formatar_padrao_caixa(dados_ant, loteria)
        if fmt:
            candidatos.append((fmt["concurso"], fmt, "CAIXA"))

    # 2. Guidi API
    dados_guidi = get_com_retry(f"{GUIDI_URL}/{loteria}/ultimo", provedor="guidi", verify=True)
    if isinstance(dados_guidi, dict):
        fmt_g = formatar_padrao_caixa(dados_guidi, loteria)
        if fmt_g:
            candidatos.append((fmt_g["concurso"], fmt_g, "GUIDI"))

    # 3. Se nenhuma individual respondeu (ou para checar Vercel/Heroku se estiverem atrasadas)
    if not candidatos:
        lote_normalizado, fonte_lote = buscar_lote_fallback(loteria)
        if lote_normalizado:
            candidatos.append((lote_normalizado[0]["concurso"], lote_normalizado[0], fonte_lote))

    if not candidatos:
        return None, "", []

    # Ordena pelo maior número de concurso
    candidatos.sort(key=lambda x: x[0], reverse=True)
    _, melhor_dado, melhor_fonte = candidatos[0]
    return melhor_dado, melhor_fonte, lote_normalizado

# =============================================================================
# LÓGICA CORE
# =============================================================================

def process_loteria(loteria: str) -> bool:
    log.info(f"\n🔄 SINCRONIZANDO {loteria.upper()}")
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    cam_todos = os.path.join(OUTPUT_DIR, f"{loteria}_todos.json")
    cam_ultimos = os.path.join(OUTPUT_DIR, f"{loteria}_ultimos_10.json")

    dados_recente, fonte_usada, lote_normalizado = buscar_melhor_concurso(loteria)

    if not dados_recente:
        log.error(f"❌ Falha fatal: Nenhuma fonte respondeu para {loteria.upper()}.")
        return False

    concurso_atual = dados_recente["concurso"]
    log.info(f"📡 Fonte vencedora: [{fonte_usada}] | Concurso mais recente: #{concurso_atual} ({dados_recente.get('data')})")

    todos = ler_json(cam_todos)
    ultimos_existentes = ler_json(cam_ultimos)

    if not todos and not lote_normalizado:
        lote_normalizado, _ = buscar_lote_fallback(loteria)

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

    # Atualização do Histórico (_todos.json)
    if concurso_atual > ultimo_salvo:
        log.info(f"⚡ Novo concurso detectado: #{ultimo_salvo} -> #{concurso_atual}")
        novos = [dados_recente]

        if concurso_atual - ultimo_salvo > 1:
            log.info(f"🔍 Preenchendo lacuna de #{ultimo_salvo + 1} até #{concurso_atual - 1}...")
            for numero in range(ultimo_salvo + 1, concurso_atual):
                item_lacuna, _ = buscar_concurso_especifico(loteria, numero)
                if item_lacuna:
                    novos.append(item_lacuna)
                time.sleep(DELAY_ENTRE_REQ)

        todos.extend([resumir(item) for item in novos])
        todos = deduplicar_por_concurso(todos)
        salvar_json(cam_todos, todos)
        log.info(f"✅ Histórico (_todos.json) salvo com {len(todos)} concursos.")
    else:
        log.info(f"✅ Histórico já está atualizado no concurso #{concurso_atual}.")

    # Atualização dos 10 Últimos (_ultimos_10.json)
    ids_existentes = {numero_concurso(u.get("concurso")) for u in ultimos_existentes if u.get("dezenas")}
    ultimos_novos = []

    if lote_normalizado:
        ultimos_novos = lote_normalizado[:ULTIMOS_QTD]
    else:
        inicio = max(1, concurso_atual - ULTIMOS_QTD + 1)
        for numero in range(concurso_atual - 1, inicio - 1, -1):
            if numero not in ids_existentes:
                item_ant, _ = buscar_concurso_especifico(loteria, numero)
                if item_ant:
                    ultimos_novos.append(item_ant)
                time.sleep(DELAY_ENTRE_REQ)

    mesclado = [dados_recente] + ultimos_novos + [u for u in ultimos_existentes if u.get("dezenas")]
    ultimos_finais = deduplicar_por_concurso(mesclado)[:ULTIMOS_QTD]

    if salvar_json(cam_ultimos, ultimos_finais, indent=2):
        log.info(f"✅ Últimos 10 atualizados. Topo: #{ultimos_finais[0]['concurso']}")
        return True
    return False

def main() -> None:
    modo_http = "curl_cffi (Chrome TLS)" if USAR_CURL_CFFI else "requests padrão"
    log.info(f"🚀 Iniciando sincronização multi-fonte ({modo_http})...")
    sucessos = 0
    for loteria in LOTERIAS:
        try:
            if process_loteria(loteria):
                sucessos += 1
        except Exception as erro:
            log.exception(f"💥 Erro inesperado em {loteria.upper()}: {erro}")
    log.info(f"\n🏁 Concluído: {sucessos}/{len(LOTERIAS)} loterias sincronizadas.")

if __name__ == "__main__":
    main()
