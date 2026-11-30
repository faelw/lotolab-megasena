"""
===============================================================================
SCRAPER LOTERIAS - formato Legacy (LotoLab)
===============================================================================
Mesmo SCHEMA DE SAIDA da versao anterior (nada no app precisa mudar).
O que muda e a robustez:

  [FIX 1] Escrita atomica (.tmp + fsync + replace) - nunca deixa JSON truncado
  [FIX 2] GUARDA ANTI-WIPE: recusa salvar se o banco encolher ou zerar
  [FIX 3] Banco corrompido vira .bak e aborta, em vez de ser sobrescrito
  [FIX 4] Lacunas no meio do historico sao detectadas (nao usa mais so o max)
  [FIX 5] Retries com backoff + timeout realista (era 5s sem retry)
  [FIX 6] Download em lote da Caixa: 1a execucao em 1 requisicao
  [FIX 7] Espelhos como fallback quando a Caixa da 403
  [FIX 8] Validacao de integridade (recusa sorteio com dezenas faltando)
  [FIX 9] Zero `except:` nu - erros aparecem no log
  [FIX 10] Multi-modalidade via variavel de ambiente LOTERIA

Uso:
    python scraper_loterias_legacy.py
    LOTERIA=megasena python scraper_loterias_legacy.py
===============================================================================
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import shutil
import sys
import time
from typing import Any

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# =============================================================================
# CONFIGURACAO
# =============================================================================

LOTERIA = os.getenv("LOTERIA", "lotofacil").strip().lower()
OUT_DIR = os.getenv("OUT_DIR", "api")

FILE_DB = os.path.join(OUT_DIR, f"{LOTERIA}.json")
FILE_COMPACT = os.path.join(OUT_DIR, f"{LOTERIA}_compacto.json")
FILE_LATEST = os.path.join(OUT_DIR, f"{LOTERIA}_detalhada.json")

CAIXA_URL = f"https://servicebus2.caixa.gov.br/portaldeloterias/api/{LOTERIA}"
CAIXA_DOWNLOAD_URL = "https://servicebus2.caixa.gov.br/portaldeloterias/api/resultados/download"

# ---------------------------------------------------------------------------
# FONTES (verificadas em 30/11/2026)
# A Caixa recusa IP de fora do Brasil (403). Runner do GitHub Actions fica
# fora do Brasil -> por isso o sync para. Estas sao as fontes que sobraram.
#
#   herokuapp          vivo, costuma ficar 1-2 concursos atras
#   eitchtee (GitHub)  vivo, Action diaria 01:00 UTC (22:00 BRT, pos-sorteio)
#   rjaugusto (GitHub) vivo, so Lotofacil, traz premiacoes
#
# Removidos por estarem fora do ar ou abandonados:
#   loterias-gutotech.herokuapp.com   fora do ar
#   api.guidi.dev.br                  fora do ar
#   maickon/free-apiloterias          parado no concurso 3657 (abr/2026)
#   guilhermeasn/loteria.json         ultimo commit nov/2024
# ---------------------------------------------------------------------------

ESPELHOS_API = ["https://loteriascaixa-api.herokuapp.com/api"]

# Datasets de historico completo servidos pelo raw.githubusercontent.com.
# Vem sem premiacoes (ou com, no caso do rjaugusto); o reparo completa depois.
DATASETS = [
    {
        "nome": "eitchtee",
        "url": "https://raw.githubusercontent.com/eitchtee/loterias.json/main/data/{slug}.json",
        "schema": "eitchtee",
        "slugs": {
            "megasena": "mega-sena", "duplasena": "dupla-sena",
            "diadesorte": "dia-de-sorte", "supersete": "super-sete",
            "maismilionaria": "mais-milionaria",
        },
        "loterias": None,   # None = serve todas
    },
    {
        "nome": "rjaugusto",
        "url": "https://raw.githubusercontent.com/rjaugusto/lotofacil-dados/main/historico.json",
        "schema": "rjaugusto",
        "slugs": {},
        "loterias": {"lotofacil"},
    },
]

# Quantas dezenas o sorteio deve ter / maior faixa de acerto.
PERFIL = {
    "lotofacil":      {"dezenas": 15, "maior_acerto": 15},
    "megasena":       {"dezenas": 6,  "maior_acerto": 6},
    "quina":          {"dezenas": 5,  "maior_acerto": 5},
    "lotomania":      {"dezenas": 20, "maior_acerto": 20},
    "timemania":      {"dezenas": 7,  "maior_acerto": 7},
    "duplasena":      {"dezenas": 6,  "maior_acerto": 6},
    "diadesorte":     {"dezenas": 7,  "maior_acerto": 7},
    "supersete":      {"dezenas": 7,  "maior_acerto": 7},
    "maismilionaria": {"dezenas": 6,  "maior_acerto": 6},
}
MODALIDADE_DOWNLOAD = {
    "lotofacil": "Lotofácil", "megasena": "Mega-Sena", "quina": "Quina",
    "lotomania": "Lotomania", "timemania": "Timemania", "duplasena": "Dupla-Sena",
    "diadesorte": "Dia-de-Sorte", "supersete": "Super-Sete",
    "maismilionaria": "Mais-Milionaria",
}

QTD_DEZENAS = PERFIL.get(LOTERIA, {}).get("dezenas", 0)
MAIOR_ACERTO = PERFIL.get(LOTERIA, {}).get("maior_acerto", 0)

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "pt-BR,pt;q=0.9",
    "Origin": "https://loterias.caixa.gov.br",
    "Referer": "https://loterias.caixa.gov.br/",
}

QTD_DETALHADA = 15      # quantos concursos vao no arquivo detalhado
JANELA_REPARO = 3       # quantos concursos recentes revalidar
MAX_LACUNAS = 200       # trava: nao vira maratona num unico run
MAX_REPAROS = 30        # quantos registros sem premiacao completar por run
TIMEOUT = 20            # era 5 - curto demais para a Caixa
MAX_RETRIES = 3
RETRY_DELAY = 1.5
DELAY_REQ = 0.5

# Mantidos vazios para nao alterar o schema que o app ja consome.
# Ligue so se o app souber ler esses campos preenchidos.
INCLUIR_GANHADORES = os.getenv("INCLUIR_GANHADORES", "0") == "1"

# A Caixa serve servicebus2 com cadeia de certificado incompleta desde 2022.
VERIFY_SSL: bool | str = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(LOTERIA)

SESSAO = requests.Session()
SESSAO.headers.update(HEADERS)

# =============================================================================
# IO ATOMICO
# =============================================================================

def _escrever_atomico(caminho: str, texto: str) -> None:
    """[FIX 1] Grava em .tmp, sincroniza e so entao troca o arquivo.
    Se o processo morrer no meio, o arquivo original fica intacto."""
    os.makedirs(os.path.dirname(caminho) or ".", exist_ok=True)
    tmp = caminho + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(texto)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, caminho)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

def carregar_banco() -> tuple[list[dict], bool]:
    """Devolve (banco, saudavel). saudavel=False se o arquivo existe mas esta ruim.
    [FIX 3] Nao finge que um arquivo corrompido e um banco vazio."""
    if not os.path.exists(FILE_DB) or os.path.getsize(FILE_DB) == 0:
        return [], True
    try:
        with open(FILE_DB, "r", encoding="utf-8") as f:
            dados = json.load(f)
    except (OSError, json.JSONDecodeError) as erro:
        log.error(f"X {FILE_DB} ilegivel: {erro}")
        backup = FILE_DB + ".bak"
        try:
            shutil.copy2(FILE_DB, backup)
            log.error(f"X Copia preservada em {backup}")
        except OSError:
            pass
        return [], False
    if not isinstance(dados, list):
        log.error(f"X {FILE_DB} nao e uma lista")
        return [], False
    return [j for j in dados if isinstance(j, dict)], True

# =============================================================================
# SAVE COM GUARDA ANTI-WIPE
# =============================================================================

def salvar_arquivos(jogos: list[dict], qtd_anterior: int) -> bool:
    """[FIX 2] A guarda que faltava: nunca publica um banco menor que o atual."""
    jogos = deduplicar(jogos)

    if not jogos:
        log.error("X ABORTADO: banco vazio - os arquivos atuais foram preservados")
        return False
    if qtd_anterior and len(jogos) < qtd_anterior:
        log.error(
            f"X ABORTADO: banco encolheria de {qtd_anterior} para {len(jogos)} "
            "concursos - os arquivos atuais foram preservados"
        )
        return False

    jogos.sort(key=lambda x: int(x["concurso"]))

    # 1. Banco completo
    _escrever_atomico(FILE_DB, json.dumps(jogos, separators=(",", ":")))

    # 2. Compacto (so numeros)
    compacto = []
    for j in jogos:
        try:
            compacto.append({"c": int(j["concurso"]), "d": [int(d) for d in j["dezenas"]]})
        except (TypeError, ValueError, KeyError) as erro:
            log.warning(f"! Concurso {j.get('concurso')} fora do compacto: {erro}")
    _escrever_atomico(FILE_COMPACT, json.dumps(compacto, separators=(",", ":")))

    # 3. Detalhada (mais recente no topo)
    detalhada = jogos[-QTD_DETALHADA:][::-1]
    _escrever_atomico(FILE_LATEST, json.dumps(detalhada, indent=2, ensure_ascii=False))

    log.info(f"OK Arquivos salvos. {len(jogos)} concursos. Ultimo: #{jogos[-1]['concurso']}")
    return True

def deduplicar(jogos: list[dict]) -> list[dict]:
    """[FIX 4] Um registro por concurso; o mais completo ganha."""
    melhor: dict[int, dict] = {}
    for j in jogos:
        try:
            n = int(j["concurso"])
        except (TypeError, ValueError, KeyError):
            continue
        if n <= 0:
            continue
        atual = melhor.get(n)
        if atual is None or len(j.get("premiacoes") or []) > len(atual.get("premiacoes") or []):
            melhor[n] = j
    return [melhor[k] for k in sorted(melhor)]

# =============================================================================
# HTTP
# =============================================================================

# [FIX 11] Disjuntor por host. Quando a Caixa bloqueia o IP, ela bloqueia
# TUDO: insistir 3x em cada um de milhares de concursos queima minutos de job
# e enche o log. Depois de N falhas seguidas num host, paramos de chamar esse
# host neste processo. Os outros seguem normais, e um 200 zera o contador.
LIMITE_FALHAS_HOST = 5
_falhas_host: dict[str, int] = {}
_hosts_desistidos: set[str] = set()

def _host(url: str) -> str:
    try:
        return url.split("/")[2]
    except IndexError:
        return url

def host_desistido(url: str) -> bool:
    return _host(url) in _hosts_desistidos

def _get(url: str, verify: bool | str = VERIFY_SSL, raw: bool = False) -> Any | None:
    """[FIX 5] Retry com backoff. [FIX 9] Erros logados, nunca engolidos.
    [FIX 11] Para de tentar um host que ja falhou demais."""
    host = _host(url)
    if host in _hosts_desistidos:
        return None

    for tentativa in range(1, MAX_RETRIES + 1):
        try:
            r = SESSAO.get(url, timeout=TIMEOUT, verify=verify)
            if r.status_code == 200:
                _falhas_host[host] = 0
                return r.content if raw else r.json()
            if r.status_code == 404:
                _falhas_host[host] = 0   # host saudavel, recurso inexistente
                return None
            log.warning(f"! HTTP {r.status_code} em {url} ({tentativa}/{MAX_RETRIES})")
        except (requests.RequestException, ValueError) as erro:
            log.warning(f"! {type(erro).__name__} em {url} ({tentativa}/{MAX_RETRIES}): {erro}")
        if tentativa < MAX_RETRIES:
            time.sleep(RETRY_DELAY * tentativa)

    _falhas_host[host] = _falhas_host.get(host, 0) + 1
    if _falhas_host[host] >= LIMITE_FALHAS_HOST:
        _hosts_desistidos.add(host)
        log.warning(f"! {host} falhou {_falhas_host[host]}x seguidas - "
                    "desistindo deste host pelo resto da execucao")
    return None

# =============================================================================
# PARSE - SCHEMA DE SAIDA IDENTICO AO ANTERIOR
# =============================================================================

def formatar_dezena(num: Any) -> str:
    return str(num).zfill(2)

def _faixa(premio: dict) -> int:
    """Faixa 1 = maior acerto. Usa o inteiro da API; senao deriva da descricao."""
    bruto = premio.get("faixa")
    if isinstance(bruto, int) and bruto > 0:
        return bruto
    descricao = str(premio.get("descricaoFaixa", ""))
    achado = re.search(r"\d+", descricao)
    if achado and MAIOR_ACERTO:
        acertos = int(achado.group())
        if 0 < acertos <= MAIOR_ACERTO:
            return MAIOR_ACERTO - acertos + 1
    return 0

def parse_jogo_legacy(dados: Any) -> dict | None:
    if not isinstance(dados, dict):
        return None
    try:
        concurso = int(dados.get("numero") or dados.get("concurso") or 0)
    except (TypeError, ValueError):
        return None
    if concurso <= 0:
        return None

    raw_dezenas = dados.get("listaDezenas") or dados.get("dezenas") or []
    if not isinstance(raw_dezenas, list):
        return None

    try:
        dezenas_ints = sorted(int(d) for d in raw_dezenas)
    except (TypeError, ValueError) as erro:
        log.warning(f"! Concurso {concurso}: dezenas invalidas ({erro})")
        return None

    # [FIX 8] Sorteio incompleto nao entra no banco.
    if QTD_DEZENAS and len(dezenas_ints) != QTD_DEZENAS:
        log.warning(f"! Concurso {concurso}: {len(dezenas_ints)} dezenas (esperado {QTD_DEZENAS}) - descartado")
        return None

    dezenas_fmt = [formatar_dezena(d) for d in dezenas_ints]
    raw_ordem = dados.get("listaDezenasOrdemSorteio") or dados.get("dezenasOrdemSorteio") or raw_dezenas
    if not isinstance(raw_ordem, list) or not raw_ordem:
        raw_ordem = raw_dezenas
    dezenas_ordem_fmt = [formatar_dezena(d) for d in raw_ordem]

    premiacoes_fmt = []
    lista_rateio = dados.get("listaRateioPremio") or dados.get("premiacoes") or []
    for p in lista_rateio:
        if not isinstance(p, dict):
            continue
        try:
            premiacoes_fmt.append({
                "descricao": p.get("descricaoFaixa", p.get("descricao", "")),
                "faixa": _faixa(p),
                "ganhadores": int(p.get("numeroDeGanhadores", p.get("ganhadores", 0)) or 0),
                "valorPremio": float(p.get("valorPremio", 0.0) or 0.0),
            })
        except (TypeError, ValueError) as erro:
            log.warning(f"! Concurso {concurso}: premiacao ignorada ({erro})")
    premiacoes_fmt.sort(key=lambda x: x["faixa"])

    local_sorteio = dados.get("localSorteio", "") or ""
    municipio = dados.get("nomeMunicipioUFSorteio", "") or ""
    local = f"{local_sorteio} em {municipio}" if local_sorteio and municipio else local_sorteio

    ganhadores = []
    if INCLUIR_GANHADORES:
        for g in (dados.get("listaMunicipioUFGanhadores") or []):
            if isinstance(g, dict):
                ganhadores.append({
                    "ganhadores": g.get("ganhadores", 1), "municipio": g.get("municipio", ""),
                    "nomeFatansiaUL": "", "serie": "",
                    "posicao": g.get("posicao", 1), "uf": g.get("uf", ""),
                })

    return {
        "loteria": LOTERIA,
        "concurso": concurso,
        "data": dados.get("dataApuracao", dados.get("data", "")),
        "local": local.strip(),
        "concursoEspecial": bool(dados.get("indicadorConcursoEspecial", False) == 1),
        "dezenasOrdemSorteio": dezenas_ordem_fmt,
        "dezenas": dezenas_fmt,
        "trevos": [formatar_dezena(t) for t in (dados.get("trevosSorteados") or [])],
        "timeCoracao": dados.get("nomeTimeCoracao"),
        "mesSorte": dados.get("mesSorte"),
        "premiacoes": premiacoes_fmt,
        "estadosPremiados": [],
        "observacao": dados.get("observacao", "") or "",
        "acumulou": bool(dados.get("acumulado", False)),
        "proximoConcurso": int(dados.get("numeroConcursoProximo", 0) or 0),
        "dataProximoConcurso": dados.get("dataProximoConcurso", "") or "",
        "localGanhadores": ganhadores,
        "valorArrecadado": float(dados.get("valorArrecadado", 0.0) or 0.0),
        "valorAcumuladoConcurso_0_5": float(dados.get("valorAcumuladoConcurso_0_5", 0.0) or 0.0),
        "valorAcumuladoConcursoEspecial": float(dados.get("valorAcumuladoConcursoEspecial", 0.0) or 0.0),
        "valorAcumuladoProximoConcurso": float(dados.get("valorAcumuladoProximoConcurso", 0.0) or 0.0),
        "valorEstimadoProximoConcurso": float(dados.get("valorEstimadoProximoConcurso", 0.0) or 0.0),
    }

# =============================================================================
# FONTES
# =============================================================================

def _slug(fonte: dict) -> str:
    return fonte["slugs"].get(LOTERIA, LOTERIA)

def _de_eitchtee(reg: Any) -> dict | None:
    """Schema: {"concurso", "data", "resultado": [ints]} (+resultado_2, trevos,
    time_do_coracao). Nao traz premiacoes."""
    if not isinstance(reg, dict):
        return None
    return parse_jogo_legacy({
        "numero": reg.get("concurso"),
        "dataApuracao": reg.get("data", ""),
        "listaDezenas": reg.get("resultado") or [],
        "listaDezenas2": reg.get("resultado_2") or [],
        "trevosSorteados": reg.get("trevos") or [],
        "nomeTimeCoracao": reg.get("time_do_coracao"),
        "mesSorte": reg.get("mes_da_sorte") or reg.get("mes_sorte"),
        "listaRateioPremio": [],
    })

def _de_rjaugusto(reg: Any) -> dict | None:
    """Schema proximo ao da Caixa e COM premiacoes."""
    if not isinstance(reg, dict):
        return None
    return parse_jogo_legacy({
        "numero": reg.get("numero") or reg.get("concurso"),
        "dataApuracao": reg.get("dataApuracao") or reg.get("data", ""),
        "listaDezenas": reg.get("dezenas") or reg.get("listaDezenas") or [],
        "listaRateioPremio": reg.get("premiacoes") or [],
        "acumulado": reg.get("acumulou", False),
    })

CONVERSORES = {"eitchtee": _de_eitchtee, "rjaugusto": _de_rjaugusto}

def _registros_do_dataset(bruto: Any) -> list:
    """Aceita lista crua ou objeto com a lista dentro (ex.: {"historico":[...]})."""
    if isinstance(bruto, list):
        return bruto
    if isinstance(bruto, dict):
        for chave in ("historico", "data", "resultados", "concursos"):
            if isinstance(bruto.get(chave), list):
                return bruto[chave]
    return []

def baixar_dataset() -> list[dict]:
    """Historico completo de um dataset do GitHub: 1 requisicao, sem rate limit."""
    for fonte in DATASETS:
        if fonte["loterias"] and LOTERIA not in fonte["loterias"]:
            continue
        url = fonte["url"].format(slug=_slug(fonte))
        log.info(f"v Dataset '{fonte['nome']}'...")
        bruto = _get(url, verify=True)
        registros = _registros_do_dataset(bruto)
        if not registros:
            log.warning(f"! Dataset '{fonte['nome']}' vazio ou inacessivel")
            continue
        conversor = CONVERSORES[fonte["schema"]]
        jogos = [j for j in (conversor(r) for r in registros) if j]
        if jogos:
            com_premio = sum(1 for j in jogos if j["premiacoes"])
            log.info(f"OK '{fonte['nome']}': {len(jogos)} concursos "
                     f"({com_premio} com premiacoes) em 1 requisicao")
            return jogos
    return []

def buscar_jogo_caixa(id_concurso: int) -> dict | None:
    jogo = parse_jogo_legacy(_get(f"{CAIXA_URL}/{id_concurso}"))
    if jogo:
        return jogo
    for base in ESPELHOS_API:
        jogo = parse_jogo_legacy(_get(f"{base}/{LOTERIA}/{id_concurso}", verify=True))
        if jogo:
            return jogo
    return None

def buscar_ultimo() -> tuple[dict | None, list[dict]]:
    """Consulta TODAS as fontes e devolve a de concurso mais alto.

    Cada fonte atrasa de um jeito diferente (a Caixa e a mais fresca quando
    responde; os espelhos ficam 1-2 concursos atras, e nao sempre os mesmos).
    Parar na primeira que responde entrega dado velho de graca - entao
    comparamos e ficamos com o topo.

    Devolve (melhor, dataset) para nao baixar o dataset duas vezes.
    """
    candidatos: list[tuple[str, dict]] = []

    jogo = parse_jogo_legacy(_get(CAIXA_URL))
    if jogo:
        candidatos.append(("caixa", jogo))
    else:
        log.warning("! Caixa indisponivel (esperado fora do Brasil)")

    for base in ESPELHOS_API:
        for sufixo in ("latest", "ultimo"):
            jogo = parse_jogo_legacy(_get(f"{base}/{LOTERIA}/{sufixo}", verify=True))
            if jogo:
                candidatos.append((base.split("/")[2], jogo))
                break

    dataset = baixar_dataset()
    if dataset:
        candidatos.append(("dataset", max(dataset, key=lambda j: j["concurso"])))

    if not candidatos:
        return None, []

    for nome, jogo in sorted(candidatos, key=lambda c: c[1]["concurso"], reverse=True):
        log.info(f"   fonte {nome:<24} -> #{jogo['concurso']} ({jogo['data']})")

    nome, melhor = max(candidatos, key=lambda c: c[1]["concurso"])
    atrasadas = [n for n, j in candidatos if j["concurso"] < melhor["concurso"]]
    log.info(f"OK Mais fresco: #{melhor['concurso']} via {nome}")
    if atrasadas:
        log.info(f"   (atrasadas: {', '.join(atrasadas)})")
    return melhor, dataset

def _parse_tabela(conteudo: bytes) -> list[dict]:
    """O endpoint de download da Caixa serve tabela HTML (as vezes CSV)."""
    texto = conteudo.decode("utf-8", errors="replace")
    registros: list[dict] = []
    if "<" in texto:
        for linha in re.findall(r"<tr[^>]*>(.*?)</tr>", texto, re.S | re.I):
            celulas = [
                re.sub(r"<[^>]+>", "", c).replace("&nbsp;", " ").strip()
                for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", linha, re.S | re.I)
            ]
            reg = _linha_para_jogo(celulas)
            if reg:
                registros.append(reg)
    else:
        for celulas in csv.reader(io.StringIO(texto), delimiter=";"):
            reg = _linha_para_jogo([c.strip() for c in celulas])
            if reg:
                registros.append(reg)
    return registros

def _linha_para_jogo(celulas: list[str]) -> dict | None:
    if len(celulas) < 3 or not celulas[0].strip().isdigit():
        return None
    data = celulas[1].strip()
    if not re.fullmatch(r"\d{2}/\d{2}/\d{4}", data):
        return None
    numeros = [int(c) for c in celulas[2:] if re.fullmatch(r"\d{1,2}", c.strip())]
    if QTD_DEZENAS:
        numeros = numeros[:QTD_DEZENAS]
        if len(numeros) != QTD_DEZENAS:
            return None
    return parse_jogo_legacy({
        "numero": int(celulas[0].strip()), "dataApuracao": data,
        "listaDezenas": numeros, "listaDezenasOrdemSorteio": numeros,
        "listaRateioPremio": [],
    })

def baixar_historico_em_lote() -> list[dict]:
    """Download oficial em lote: 1 requisicao para todo o historico."""
    modalidade = MODALIDADE_DOWNLOAD.get(LOTERIA)
    if not modalidade:
        return []
    url = f"{CAIXA_DOWNLOAD_URL}?modalidade={requests.utils.quote(modalidade)}"
    log.info(f"v Download em lote da Caixa ({modalidade})...")
    conteudo = _get(url, raw=True)
    if not conteudo:
        log.warning("! Download em lote indisponivel")
        return []
    registros = _parse_tabela(conteudo)
    if registros:
        log.info(f"OK Download em lote: {len(registros)} concursos")
    return registros

# =============================================================================
# FLUXO PRINCIPAL
# =============================================================================

def atualizar() -> int:
    banco, saudavel = carregar_banco()
    if not saudavel:
        log.error("X Banco corrompido. Nada foi sobrescrito.")
        log.error("X Restaure do git (git checkout -- api/) ou apague o arquivo para reconstruir.")
        return 2

    qtd_inicial = len(banco)
    existentes = {int(j["concurso"]) for j in banco if str(j.get("concurso", "")).isdigit()}
    ultimo_local = max(existentes, default=0)
    log.info(f"== {LOTERIA.upper()} | ultimo local: #{ultimo_local} | {qtd_inicial} concursos")

    ultimo_jogo, dataset_cache = buscar_ultimo()
    if not ultimo_jogo:
        log.error("X Nao foi possivel obter o concurso atual em nenhuma fonte.")
        return 1
    ultimo_real = ultimo_jogo["concurso"]
    log.info(f"== Ultimo oficial: #{ultimo_real}")

    # Injecao direta: o dado fresco entra mesmo se os outros fetches falharem.
    if ultimo_real not in existentes:
        banco.append(ultimo_jogo)
        existentes.add(ultimo_real)

    # Historico de uma vez: download oficial e, se falhar, dataset do GitHub.
    # Vale tambem quando faltam muitos concursos, nao so na primeira execucao.
    if len(existentes) < ultimo_real - MAX_LACUNAS:
        origens = [baixar_historico_em_lote, lambda: dataset_cache or baixar_dataset()]
        for origem in origens:
            for reg in origem():
                if 0 < reg["concurso"] <= ultimo_real and reg["concurso"] not in existentes:
                    banco.append(reg)
                    existentes.add(reg["concurso"])
            if len(existentes) >= ultimo_real - MAX_LACUNAS:
                break

    # [FIX 4] Lacunas em TODA a faixa, nao so acima do topo.
    faltando = [n for n in range(1, ultimo_real + 1) if n not in existentes]
    if faltando:
        if len(faltando) > MAX_LACUNAS:
            log.warning(f"! {len(faltando)} faltando; baixando {MAX_LACUNAS} neste run "
                        "(rode de novo para continuar)")
            faltando = faltando[:MAX_LACUNAS]
        log.info(f"v Baixando {len(faltando)} concurso(s): "
                 f"{faltando[:5]}{'...' if len(faltando) > 5 else ''}")
        for i, n in enumerate(faltando, 1):
            jogo = buscar_jogo_caixa(n)
            if jogo:
                banco.append(jogo)
                existentes.add(n)
            if i % 50 == 0:
                log.info(f"   ... {i}/{len(faltando)}")
            time.sleep(DELAY_REQ)

    banco = deduplicar(banco)

    # Reparo 1: concursos recentes com premiacao suspeita (zerada com ganhador).
    for i in range(len(banco) - 1, max(-1, len(banco) - 1 - JANELA_REPARO), -1):
        jogo = banco[i]
        premios = jogo.get("premiacoes") or []
        if premios and not any(
            p.get("faixa") == 1 and p.get("valorPremio") == 0.0 and p.get("ganhadores", 0) > 0
            for p in premios
        ):
            continue
        log.info(f"~ Reparando #{jogo['concurso']}...")
        nova = buscar_jogo_caixa(int(jogo["concurso"]))
        if nova and (nova.get("premiacoes") or []):
            banco[i] = nova
            log.info("  OK reparado")
        time.sleep(1)

    # Reparo 2: registros sem premiacao nenhuma. Os datasets e o download em
    # lote trazem as dezenas mas nao o rateio; isso vai completando a cada run,
    # dos mais recentes para os mais antigos, sem estourar o tempo do job.
    incompletos = [i for i, j in enumerate(banco) if not (j.get("premiacoes") or [])]
    if incompletos:
        log.info(f"~ {len(incompletos)} concurso(s) sem premiacao; "
                 f"completando ate {MAX_REPAROS} neste run")
        for i in sorted(incompletos, reverse=True)[:MAX_REPAROS]:
            if host_desistido(CAIXA_URL) and all(host_desistido(b) for b in ESPELHOS_API):
                log.info("~ Nenhuma fonte de premiacao disponivel - parando o reparo")
                break
            nova = buscar_jogo_caixa(int(banco[i]["concurso"]))
            if nova and (nova.get("premiacoes") or []):
                banco[i] = nova
            time.sleep(DELAY_REQ)
        restantes = sum(1 for j in banco if not (j.get("premiacoes") or []))
        if restantes:
            log.info(f"~ Faltam {restantes} com premiacao - rode de novo para continuar")

    falta = ultimo_real - len({int(j["concurso"]) for j in banco})
    if falta > 0:
        log.warning(f"! Ainda faltam {falta} concurso(s) - rode de novo para completar")

    return 0 if salvar_arquivos(banco, qtd_inicial) else 1

if __name__ == "__main__":
    sys.exit(atualizar())
