
"""
============================================================
LOTOLAB BRASIL - SYNC ENGINE V3
PARTE 1/4

Sistema de sincronização de resultados de loterias.

Fontes:
1. Caixa Oficial
2. LotoGestão
3. free-apiloterias
4. guilhermeasn/loteria.json
5. Guidi API

Modalidades:
- Mega-Sena
- Quina
- Lotomania
- Timemania
- Dupla Sena
- Dia de Sorte
- Super Sete
- +Milionária

Lotofácil NÃO faz parte deste projeto.
============================================================
"""

import os
import json
import time
import logging
import requests
import hashlib

from pathlib import Path
from datetime import datetime
from collections import defaultdict
from typing import Optional, Dict, List, Any


# ============================================================
# CONFIGURAÇÕES GERAIS
# ============================================================

VERSAO = "3.0.0"

BASE_DIR = Path("data")
BASE_DIR.mkdir(parents=True, exist_ok=True)

RELATORIO_PATH = BASE_DIR / "sync_report.json"

TIMEOUT = 25
MAX_TENTATIVAS = 3
INTERVALO_RETRY = 2

MAX_LACUNAS_HISTORICO = 30

INTERVALO_ENTRE_FONTES = 0.5

# Não desabilitar validação SSL.
VERIFICAR_SSL = True

# A consulta de histórico completo pode ser pesada.
# Ative apenas se desejar importar o histórico inicial.
IMPORTAR_HISTORICO_COMPLETO = False


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("LotoLabV3")


# ============================================================
# MODALIDADES
# ============================================================

LOTERIAS = {

    "megasena": {
        "nome": "Mega-Sena",
        "caixa": "megasena",
        "lotogestao": "mega-sena",
        "quantidade": 6,
        "minimo": 1,
        "maximo": 60,
        "arquivo": "megasena.json",
        "ultimos10": "megasena_ultimos_10.json",
    },

    "quina": {
        "nome": "Quina",
        "caixa": "quina",
        "lotogestao": "quina",
        "quantidade": 5,
        "minimo": 1,
        "maximo": 80,
        "arquivo": "quina.json",
        "ultimos10": "quina_ultimos_10.json",
    },

    "lotomania": {
        "nome": "Lotomania",
        "caixa": "lotomania",
        "lotogestao": "lotomania",
        "quantidade": 20,
        "minimo": 0,
        "maximo": 99,
        "arquivo": "lotomania.json",
        "ultimos10": "lotomania_ultimos_10.json",
    },

    "timemania": {
        "nome": "Timemania",
        "caixa": "timemania",
        "lotogestao": "timemania",
        "quantidade": 7,
        "minimo": 1,
        "maximo": 80,
        "arquivo": "timemania.json",
        "ultimos10": "timemania_ultimos_10.json",
    },

    "duplasena": {
        "nome": "Dupla Sena",
        "caixa": "duplasena",
        "lotogestao": "dupla-sena",
        "quantidade": 12,
        "minimo": 1,
        "maximo": 50,
        "arquivo": "duplasena.json",
        "ultimos10": "duplasena_ultimos_10.json",
    },

    "diadesorte": {
        "nome": "Dia de Sorte",
        "caixa": "diadesorte",
        "lotogestao": "dia-de-sorte",
        "quantidade": 7,
        "minimo": 1,
        "maximo": 31,
        "arquivo": "diadesorte.json",
        "ultimos10": "diadesorte_ultimos_10.json",
    },

    "supersete": {
        "nome": "Super Sete",
        "caixa": "supersete",
        "lotogestao": "super-sete",
        "quantidade": 7,
        "minimo": 0,
        "maximo": 9,
        "arquivo": "supersete.json",
        "ultimos10": "supersete_ultimos_10.json",
    },

    "maismilionaria": {
        "nome": "+Milionária",
        "caixa": "maismilionaria",
        "lotogestao": "mais-milionaria",
        "quantidade": 6,
        "minimo": 1,
        "maximo": 50,
        "arquivo": "maismilionaria.json",
        "ultimos10": "maismilionaria_ultimos_10.json",
    },
}


# ============================================================
# ENDEREÇOS DAS FONTES
# ============================================================

URL_CAIXA = (
    "https://servicebus2.caixa.gov.br"
    "/portaldeloterias/api"
)

URL_LOTOGESTAO = (
    "https://lotogestao.com.br"
)

URL_FREE_API = (
    "https://raw.githubusercontent.com/"
    "maickon/free-apiloterias/refs/heads/master/"
    "database"
)

URL_GUILHERME = (
    "https://raw.githubusercontent.com/"
    "guilhermeasn/loteria.json/master/data"
)

# Endpoint legado da Guidi.
# A disponibilidade deverá ser confirmada no teste.
URL_GUIDI = (
    "https://loteriascaixa-api.herokuapp.com/api"
)


# ============================================================
# PRIORIDADE DAS FONTES
# ============================================================

PRIORIDADE_FONTES = {
    "caixa": 1,
    "lotogestao": 2,
    "guidi": 3,
    "free_api": 4,
    "guilhermeasn": 5,
}


# ============================================================
# CONTROLE DE FALHAS
# ============================================================

FALHAS = defaultdict(int)
BLOQUEIOS = defaultdict(float)

LIMITE_FALHAS = 3
TEMPO_BLOQUEIO = 120


def fonte_disponivel(chave):
    """
    Verifica se a fonte está liberada.
    """

    return time.time() >= BLOQUEIOS[chave]


def registrar_sucesso(chave):
    FALHAS[chave] = 0
    BLOQUEIOS[chave] = 0


def registrar_falha(chave):
    FALHAS[chave] += 1

    if FALHAS[chave] >= LIMITE_FALHAS:

        BLOQUEIOS[chave] = (
            time.time() + TEMPO_BLOQUEIO
        )

        logger.warning(
            "Fonte temporariamente bloqueada: %s",
            chave
        )


# ============================================================
# SESSÃO HTTP
# ============================================================

SESSION = requests.Session()

SESSION.headers.update({

    "User-Agent": (
        "Mozilla/5.0 "
        "(compatible; LotoLabSync/3.0)"
    ),

    "Accept": "application/json",

    "Accept-Language": "pt-BR,pt;q=0.9",

})


# ============================================================
# REQUISIÇÃO HTTP PADRONIZADA
# ============================================================

def requisicao_json(
    url,
    chave,
    params=None,
    headers=None
):
    """
    Realiza requisição HTTP com:

    - Timeout
    - Retry
    - Verificação SSL
    - Circuit breaker
    - Tratamento de erros
    """

    if not fonte_disponivel(chave):

        logger.warning(
            "Fonte bloqueada: %s",
            chave
        )

        return None

    cabecalhos = {}

    if headers:
        cabecalhos.update(headers)

    for tentativa in range(
        1,
        MAX_TENTATIVAS + 1
    ):

        try:

            resposta = SESSION.get(

                url,

                params=params,

                headers=cabecalhos,

                timeout=TIMEOUT,

                verify=VERIFICAR_SSL

            )

            resposta.raise_for_status()

            dados = resposta.json()

            registrar_sucesso(chave)

            time.sleep(
                INTERVALO_ENTRE_FONTES
            )

            return dados

        except requests.exceptions.RequestException as erro:

            logger.warning(
                "%s | tentativa %s | %s",
                chave,
                tentativa,
                erro
            )

            registrar_falha(chave)

        except ValueError as erro:

            logger.warning(
                "%s | JSON inválido: %s",
                chave,
                erro
            )

            registrar_falha(chave)

        if tentativa < MAX_TENTATIVAS:

            time.sleep(
                INTERVALO_RETRY * tentativa
            )

    return None


# ============================================================
# UTILITÁRIOS DE CONCURSO
# ============================================================

def obter_numero_concurso(dados):
    """
    Extrai o número do concurso de diferentes
    estruturas de resposta.
    """

    if not isinstance(dados, dict):
        return 0

    campos = [

        "numero",

        "concurso",

        "numeroConcurso",

        "concurso_numero",

        "numero_concurso",

    ]

    for campo in campos:

        valor = dados.get(campo)

        if valor is not None:

            try:
                return int(valor)

            except (ValueError, TypeError):
                continue

    return 0


def ordenar_concursos(lista):

    return sorted(
        lista,
        key=obter_numero_concurso
    )


def deduplicar_concursos(lista):
    """
    Mantém um registro por número de concurso.
    """

    mapa = {}

    for item in lista:

        numero = obter_numero_concurso(
            item
        )

        if numero > 0:
            mapa[numero] = item

    return ordenar_concursos(
        list(mapa.values())
    )


# ============================================================
# ARQUIVOS JSON
# ============================================================

def ler_json(caminho, padrao=None):

    caminho = Path(caminho)

    if padrao is None:
        padrao = []

    if not caminho.exists():
        return padrao

    try:

        with open(
            caminho,
            "r",
            encoding="utf-8"
        ) as arquivo:

            return json.load(arquivo)

    except Exception as erro:

        logger.error(
            "Erro lendo arquivo %s: %s",
            caminho,
            erro
        )

        return padrao


def salvar_json(caminho, dados):
    """
    Escrita atômica para reduzir risco
    de corrupção dos arquivos.
    """

    caminho = Path(caminho)

    caminho.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temporario = caminho.with_suffix(
        caminho.suffix + ".tmp"
    )

    with open(
        temporario,
        "w",
        encoding="utf-8"
    ) as arquivo:

        json.dump(
            dados,
            arquivo,
            ensure_ascii=False,
            indent=2
        )

    temporario.replace(caminho)


# ============================================================
# HASH DE DADOS
# ============================================================

def calcular_hash(dados):
    """
    Cria hash SHA256 do conteúdo normalizado.
    """

    conteudo = json.dumps(
        dados,
        ensure_ascii=False,
        sort_keys=True
    )

    return hashlib.sha256(
        conteudo.encode("utf-8")
    ).hexdigest()


# ============================================================
# EXTRAÇÃO FLEXÍVEL DE LISTAS
# ============================================================

def extrair_lista(dados):
    """
    Reconhece listas em diferentes formatos
    de APIs.
    """

    if isinstance(dados, list):
        return dados

    if not isinstance(dados, dict):
        return []

    for chave in [

        "resultados",

        "concursos",

        "data",

        "dados",

        "items",

        "results",

    ]:

        valor = dados.get(chave)

        if isinstance(valor, list):
            return valor

    if obter_numero_concurso(dados) > 0:
        return [dados]

    return []


# ============================================================
# EXTRAÇÃO DE DEZENAS
# ============================================================

def extrair_dezenas(dados):
    """
    Identifica os campos mais comuns
    usados pelas APIs de loterias.
    """

    if not isinstance(dados, dict):
        return []

    campos = [

        "listaDezenas",

        "dezenas",

        "numeros",

        "lista_dezenas",

        "resultado",

        "numbers",

    ]

    for campo in campos:

        valor = dados.get(campo)

        if isinstance(valor, list):
            return valor

    return []


# ============================================================
# EXTRAÇÃO DA DATA
# ============================================================

def extrair_data(dados):

    if not isinstance(dados, dict):
        return None

    for campo in [

        "dataApuracao",

        "data",

        "data_sorteio",

        "dataConcurso",

        "date",

    ]:

        valor = dados.get(campo)

        if valor:
            return str(valor)

    return None


# ============================================================
# FIM DA PARTE 1
# ============================================================

# A PARTE 2 CONTINUA AQUI.




# ============================================================
# LOTOLAB BRASIL - SYNC ENGINE V3
# PARTE 2/4
#
# Continuação direta da PARTE 1.
# Não repetir as funções já declaradas.
# ============================================================


# ============================================================
# NORMALIZAÇÃO DE DEZENAS
# ============================================================

def normalizar_dezena(valor):
    """
    Converte dezenas para representação numérica.
    """

    if valor is None:
        return None

    try:
        texto = str(valor).strip()

        if not texto:
            return None

        return int(texto)

    except (ValueError, TypeError):
        return None


def normalizar_lista_dezenas(lista):
    """
    Normaliza uma lista de dezenas preservando
    a ordem original.
    """

    if not isinstance(lista, list):
        return []

    resultado = []

    for valor in lista:

        dezena = normalizar_dezena(valor)

        if dezena is not None:
            resultado.append(dezena)

    return resultado


# ============================================================
# EXTRAÇÃO DE INFORMAÇÕES COMPLEMENTARES
# ============================================================

def extrair_trevos(dados):

    if not isinstance(dados, dict):
        return []

    for campo in [
        "trevos",
        "listaTrevos",
        "listaTrevosSorteados",
        "trevosSorteados",
    ]:

        valor = dados.get(campo)

        if isinstance(valor, list):
            return normalizar_lista_dezenas(valor)

    return []


def extrair_segundo_sorteio(dados):

    if not isinstance(dados, dict):
        return []

    for campo in [
        "listaDezenasSegundoSorteio",
        "segundoSorteio",
        "segundo_sorteio",
        "dezenasSegundoSorteio",
        "lista_dezenas_segundo_sorteio",
    ]:

        valor = dados.get(campo)

        if isinstance(valor, list):
            return normalizar_lista_dezenas(valor)

    return []


def extrair_time_coracao(dados):

    if not isinstance(dados, dict):
        return None

    for campo in [
        "nomeTimeCoracao",
        "timeCoracao",
        "time_do_coracao",
        "time",
    ]:

        valor = dados.get(campo)

        if valor:
            return str(valor).strip()

    return None


# ============================================================
# NORMALIZAÇÃO DE UM CONCURSO
# ============================================================

def normalizar_concurso(dados, modalidade, fonte="desconhecida"):
    """
    Transforma diferentes formatos de APIs
    em uma estrutura única do LotoLab.

    Não altera os dados originais recebidos.
    """

    if not isinstance(dados, dict):
        return None

    config = LOTERIAS.get(modalidade)

    if not config:
        return None

    numero = obter_numero_concurso(dados)

    if numero <= 0:
        return None

    dezenas = normalizar_lista_dezenas(
        extrair_dezenas(dados)
    )

    segundo_sorteio = extrair_segundo_sorteio(
        dados
    )

    # Dupla Sena:
    # Algumas fontes apresentam os dois sorteios
    # em campos separados.
    if modalidade == "duplasena":

        if not segundo_sorteio:

            if len(dezenas) == 12:
                segundo_sorteio = dezenas[6:]
                dezenas = dezenas[:6]

        dezenas_completas = (
            dezenas + segundo_sorteio
        )

    else:

        dezenas_completas = dezenas

    # Trevos da +Milionária são separados
    # das seis dezenas principais.
    trevos = extrair_trevos(dados)

    data = extrair_data(dados)

    resultado = {

        "modalidade": modalidade,

        "nome": config["nome"],

        "concurso": numero,

        "data": data,

        "dezenas": dezenas,

        "fonte": fonte,

        "atualizado_em": datetime.now().isoformat(),

        "validado": False,

    }

    if modalidade == "duplasena":

        resultado["segundo_sorteio"] = (
            segundo_sorteio
        )

        resultado["dezenas_completas"] = (
            dezenas_completas
        )

    if modalidade == "maismilionaria":

        resultado["trevos"] = trevos

    if modalidade == "timemania":

        resultado["time_coracao"] = (
            extrair_time_coracao(dados)
        )

    # Preservar rateio e informações complementares.
    campos_extras = [

        "listaRateioPremio",
        "premiacoes",
        "rateio",
        "valorEstimadoProximoConcurso",
        "valorAcumuladoProximoConcurso",
        "numeroConcursoAnterior",
        "numeroConcursoProximo",
        "localSorteio",
        "nomeMunicipioUFSorteio",
        "acumulado",
        "valorArrecadado",
        "quantidadeGanhadores",
        "observacao",

    ]

    for campo in campos_extras:

        if campo in dados:
            resultado[campo] = dados[campo]

    return resultado


# ============================================================
# VALIDAÇÃO ESTRUTURAL
# ============================================================

def validar_lista_dezenas(
    dezenas,
    quantidade,
    minimo,
    maximo
):
    """
    Valida quantidade, intervalo e duplicidade.
    """

    if not isinstance(dezenas, list):
        return False

    if len(dezenas) != quantidade:
        return False

    if len(set(dezenas)) != len(dezenas):
        return False

    for dezena in dezenas:

        if not isinstance(dezena, int):
            return False

        if dezena < minimo or dezena > maximo:
            return False

    return True


def validar_concurso(resultado, modalidade):
    """
    Validação específica de cada modalidade.
    """

    if not isinstance(resultado, dict):
        return False

    config = LOTERIAS.get(modalidade)

    if not config:
        return False

    numero = resultado.get("concurso")

    if not isinstance(numero, int) or numero <= 0:
        return False

    minimo = config["minimo"]
    maximo = config["maximo"]

    # Dupla Sena possui dois sorteios independentes.
    if modalidade == "duplasena":

        primeiro = resultado.get("dezenas", [])

        segundo = resultado.get(
            "segundo_sorteio", []
        )

        if not validar_lista_dezenas(
            primeiro, 6, minimo, maximo
        ):
            return False

        if not validar_lista_dezenas(
            segundo, 6, minimo, maximo
        ):
            return False

        return True

    dezenas = resultado.get("dezenas", [])

    if not validar_lista_dezenas(
        dezenas,
        config["quantidade"],
        minimo,
        maximo
    ):
        return False

    # Validação adicional da +Milionária.
    if modalidade == "maismilionaria":

        trevos = resultado.get("trevos", [])

        if not validar_lista_dezenas(
            trevos, 2, 1, 6
        ):
            return False

    resultado["validado"] = True

    return True


# ============================================================
# VALIDAÇÃO DE SEQUÊNCIA DE CONCURSOS
# ============================================================

def identificar_lacunas(lista):
    """
    Identifica números de concursos ausentes.
    """

    numeros = sorted({

        obter_numero_concurso(item)

        for item in lista

        if obter_numero_concurso(item) > 0

    })

    if len(numeros) < 2:
        return []

    lacunas = []

    for anterior, atual in zip(
        numeros,
        numeros[1:]
    ):

        if atual - anterior > 1:

            for numero in range(
                anterior + 1,
                atual
            ):

                lacunas.append(numero)

    return lacunas


def verificar_sequencia(lista):
    """
    Retorna informações sobre a continuidade
    dos concursos.
    """

    ordenados = deduplicar_concursos(lista)

    numeros = [
        obter_numero_concurso(item)
        for item in ordenados
    ]

    lacunas = identificar_lacunas(
        ordenados
    )

    return {

        "total": len(ordenados),

        "primeiro": numeros[0] if numeros else None,

        "ultimo": numeros[-1] if numeros else None,

        "lacunas": lacunas,

        "sequencia_completa": len(lacunas) == 0,

    }


# ============================================================
# ADAPTADOR 1 - CAIXA OFICIAL
# ============================================================

def buscar_caixa_concurso(modalidade, numero=None):
    """
    Consulta um concurso na API oficial da Caixa.

    numero=None consulta o concurso mais recente.
    """

    config = LOTERIAS.get(modalidade)

    if not config:
        return None

    slug = config["caixa"]

    url = f"{URL_CAIXA}/{slug}"

    if numero is not None:
        url += f"/{int(numero)}"

    dados = requisicao_json(
        url,
        chave="caixa"
    )

    if not isinstance(dados, dict):
        return None

    resultado = normalizar_concurso(
        dados,
        modalidade,
        fonte="caixa"
    )

    if not resultado:
        return None

    if not validar_concurso(
        resultado,
        modalidade
    ):
        logger.warning(
            "Caixa retornou concurso inválido: %s %s",
            modalidade,
            numero
        )

        return None

    return resultado


def buscar_caixa_ultimo(modalidade):
    """
    Obtém o concurso mais recente publicado
    pela Caixa.
    """

    return buscar_caixa_concurso(
        modalidade,
        numero=None
    )


def buscar_caixa_historico(
    modalidade,
    limite=MAX_LACUNAS_HISTORICO
):
    """
    Busca concursos anteriores ao mais recente.

    Esta função não importa o histórico inteiro.
    """

    ultimo = buscar_caixa_ultimo(modalidade)

    if not ultimo:
        return []

    numero_atual = ultimo["concurso"]

    resultados = [ultimo]

    for deslocamento in range(
        1,
        limite + 1
    ):

        numero = numero_atual - deslocamento

        if numero <= 0:
            break

        resultado = buscar_caixa_concurso(
            modalidade,
            numero
        )

        if resultado:
            resultados.append(resultado)

    return deduplicar_concursos(
        resultados
    )


# ============================================================
# ADAPTADOR 2 - LOTOGESTÃO
# ============================================================

def buscar_lotogestao(modalidade):
    """
    Consulta a Lotogestão.

    Como os caminhos internos do site podem mudar,
    os endpoints candidatos ficam centralizados aqui.

    Uma resposta inválida nunca substitui a Caixa.
    """

    config = LOTERIAS.get(modalidade)

    if not config:
        return []

    slug = config["lotogestao"]

    endpoints = [

        f"{URL_LOTOGESTAO}/api/{slug}",

        f"{URL_LOTOGESTAO}/api/concursos/{slug}",

        f"{URL_LOTOGESTAO}/resultados/{slug}",

    ]

    for url in endpoints:

        dados = requisicao_json(
            url,
            chave="lotogestao"
        )

        lista = extrair_lista(dados)

        if not lista and isinstance(dados, dict):
            lista = [dados]

        resultados = []

        for item in lista:

            resultado = normalizar_concurso(
                item,
                modalidade,
                fonte="lotogestao"
            )

            if resultado and validar_concurso(
                resultado,
                modalidade
            ):
                resultados.append(resultado)

        if resultados:
            return deduplicar_concursos(
                resultados
            )

    return []


# ============================================================
# ADAPTADOR 3 - FREE API LOTERIAS
# ============================================================

def buscar_free_api(modalidade):
    """
    Consulta o repositório free-apiloterias.

    Testa diferentes nomes de arquivo para
    tolerar mudanças na estrutura do repositório.
    """

    config = LOTERIAS.get(modalidade)

    if not config:
        return []

    slug = config["caixa"]

    candidatos = [

        f"{slug}.json",

        f"{modalidade}.json",

        f"{config['lotogestao']}.json",

    ]

    for arquivo in candidatos:

        url = f"{URL_FREE_API}/{arquivo}"

        dados = requisicao_json(
            url,
            chave="free_api"
        )

        lista = extrair_lista(dados)

        resultados = []

        for item in lista:

            resultado = normalizar_concurso(
                item,
                modalidade,
                fonte="free_api"
            )

            if resultado and validar_concurso(
                resultado,
                modalidade
            ):
                resultados.append(resultado)

        if resultados:

            return deduplicar_concursos(
                resultados
            )

    return []


# ============================================================
# ADAPTADOR 4 - GUILHERME ASN
# ============================================================

def buscar_guilhermeasn(modalidade):
    """
    Consulta a base pública do GitHub.

    Testa nomes alternativos de arquivos.
    """

    config = LOTERIAS.get(modalidade)

    if not config:
        return []

    candidatos = [

        f"{config['caixa']}.json",

        f"{modalidade}.json",

        f"{config['lotogestao']}.json",

    ]

    for arquivo in candidatos:

        url = f"{URL_GUILHERME}/{arquivo}"

        dados = requisicao_json(
            url,
            chave="guilhermeasn"
        )

        lista = extrair_lista(dados)

        resultados = []

        for item in lista:

            resultado = normalizar_concurso(
                item,
                modalidade,
                fonte="guilhermeasn"
            )

            if resultado and validar_concurso(
                resultado,
                modalidade
            ):
                resultados.append(resultado)

        if resultados:

            return deduplicar_concursos(
                resultados
            )

    return []


# ============================================================
# ADAPTADOR 5 - GUIDI API
# ============================================================

def buscar_guidi(modalidade):
    """
    Consulta a API legada da Guidi.

    A API pode estar indisponível ou descontinuada.
    """

    config = LOTERIAS.get(modalidade)

    if not config:
        return []

    slug = config["caixa"]

    endpoints = [

        f"{URL_GUIDI}/{slug}",

        f"{URL_GUIDI}/{config['lotogestao']}",

    ]

    for url in endpoints:

        dados = requisicao_json(
            url,
            chave="guidi"
        )

        lista = extrair_lista(dados)

        if not lista and isinstance(dados, dict):
            lista = [dados]

        resultados = []

        for item in lista:

            resultado = normalizar_concurso(
                item,
                modalidade,
                fonte="guidi"
            )

            if resultado and validar_concurso(
                resultado,
                modalidade
            ):
                resultados.append(resultado)

        if resultados:

            return deduplicar_concursos(
                resultados
            )

    return []


# ============================================================
# LOTOLAB BRASIL - SYNC ENGINE V3
# PARTE 3/4
#
# MOTOR DE SINCRONIZAÇÃO INTELIGENTE
# ============================================================


# ============================================================
# CONFIGURAÇÕES DE SINCRONIZAÇÃO
# ============================================================

QUANTIDADE_ULTIMOS = 10

MAX_CONCURSOS_RECUPERACAO = 30

MIN_FONTES_CONFIAVEIS = 1

PRESERVAR_HISTORICO = True

ATUALIZAR_ULTIMOS10_SEMPRE = True

VALIDAR_CONFLITOS = True


# ============================================================
# CAMINHOS DOS ARQUIVOS
# ============================================================

def caminho_historico(modalidade):

    config = LOTERIAS[modalidade]

    return BASE_DIR / config["arquivo"]


def caminho_ultimos10(modalidade):

    config = LOTERIAS[modalidade]

    return BASE_DIR / config["ultimos10"]


def caminho_raw(modalidade):

    return (
        BASE_DIR
        / "raw"
        / f"{modalidade}_raw.json"
    )


def caminho_conflitos(modalidade):

    return (
        BASE_DIR
        / "conflitos"
        / f"{modalidade}_conflitos.json"
    )


# ============================================================
# CARREGAMENTO DOS HISTÓRICOS
# ============================================================

def carregar_historico(modalidade):

    caminho = caminho_historico(modalidade)

    dados = ler_json(caminho, [])

    if isinstance(dados, dict):

        dados = extrair_lista(dados)

    if not isinstance(dados, list):
        dados = []

    validos = []

    for item in dados:

        if not isinstance(item, dict):
            continue

        numero = obter_numero_concurso(item)

        if numero <= 0:
            continue

        validos.append(item)

    return deduplicar_concursos(validos)


def carregar_raw(modalidade):

    caminho = caminho_raw(modalidade)

    dados = ler_json(caminho, [])

    if not isinstance(dados, list):
        return []

    return dados


# ============================================================
# COMPARAÇÃO ENTRE RESULTADOS
# ============================================================

def assinatura_resultado(resultado, modalidade):
    """
    Cria uma assinatura comparável do resultado.
    """

    if modalidade == "duplasena":

        primeiro = sorted(
            resultado.get("dezenas", [])
        )

        segundo = sorted(
            resultado.get("segundo_sorteio", [])
        )

        return {
            "primeiro": primeiro,
            "segundo": segundo
        }

    assinatura = {
        "dezenas": sorted(
            resultado.get("dezenas", [])
        )
    }

    if modalidade == "maismilionaria":

        assinatura["trevos"] = sorted(
            resultado.get("trevos", [])
        )

    return assinatura


def resultados_equivalentes(
    resultado_a,
    resultado_b,
    modalidade
):

    if not resultado_a or not resultado_b:
        return False

    assinatura_a = assinatura_resultado(
        resultado_a,
        modalidade
    )

    assinatura_b = assinatura_resultado(
        resultado_b,
        modalidade
    )

    return assinatura_a == assinatura_b


# ============================================================
# PRIORIDADE DAS FONTES
# ============================================================

def prioridade_fonte(nome):

    return PRIORIDADE_FONTES.get(
        nome,
        999
    )


def ordenar_por_prioridade(lista):

    return sorted(
        lista,
        key=lambda item: prioridade_fonte(
            item.get("fonte", "")
        )
    )


# ============================================================
# CONSULTA DE TODAS AS FONTES
# ============================================================

def consultar_todas_fontes(modalidade):
    """
    Consulta todas as fontes disponíveis.

    Retorna os resultados separados por fonte.
    """

    fontes = {

        "caixa": buscar_caixa_ultimo,

        "lotogestao": buscar_lotogestao,

        "guidi": buscar_guidi,

        "free_api": buscar_free_api,

        "guilhermeasn": buscar_guilhermeasn,

    }

    respostas = {}

    for nome, funcao in fontes.items():

        try:

            dados = funcao(modalidade)

            if isinstance(dados, dict):

                dados = [dados]

            if not isinstance(dados, list):
                dados = []

            respostas[nome] = deduplicar_concursos(
                dados
            )

            logger.info(
                "%s | %s | %s registros",
                modalidade,
                nome,
                len(respostas[nome])
            )

        except Exception as erro:

            logger.exception(
                "Falha consultando %s: %s",
                nome,
                erro
            )

            respostas[nome] = []

    return respostas


# ============================================================
# SELEÇÃO DO RESULTADO MAIS CONFIÁVEL
# ============================================================

def selecionar_resultado_confiavel(
    resultados,
    modalidade
):
    """
    Seleciona o resultado pela prioridade da fonte.

    A Caixa tem prioridade absoluta quando retorna
    um resultado estruturalmente válido.
    """

    candidatos = []

    for fonte, lista in resultados.items():

        for item in lista:

            if not validar_concurso(
                item,
                modalidade
            ):
                continue

            candidatos.append(item)

    if not candidatos:
        return None

    candidatos = ordenar_por_prioridade(
        candidatos
    )

    # O maior número de concurso disponível
    # também é considerado para detectar atualização.
    maior_numero = max(
        item["concurso"]
        for item in candidatos
    )

    candidatos_mais_recentes = [

        item for item in candidatos

        if item["concurso"] == maior_numero

    ]

    candidatos_mais_recentes = ordenar_por_prioridade(
        candidatos_mais_recentes
    )

    return candidatos_mais_recentes[0]


# ============================================================
# DETECÇÃO DE DIVERGÊNCIAS
# ============================================================

def detectar_conflitos(resultados, modalidade):
    """
    Compara os resultados de mesmo concurso
    entre as diferentes fontes.
    """

    por_concurso = defaultdict(list)

    for fonte, lista in resultados.items():

        for item in lista:

            numero = item.get("concurso")

            if numero:
                por_concurso[numero].append(item)

    conflitos = []

    for numero, candidatos in por_concurso.items():

        if len(candidatos) < 2:
            continue

        referencia = candidatos[0]

        for candidato in candidatos[1:]:

            if not resultados_equivalentes(
                referencia,
                candidato,
                modalidade
            ):

                conflitos.append({

                    "concurso": numero,

                    "fonte_a": referencia.get("fonte"),

                    "fonte_b": candidato.get("fonte"),

                    "resultado_a": assinatura_resultado(
                        referencia,
                        modalidade
                    ),

                    "resultado_b": assinatura_resultado(
                        candidato,
                        modalidade
                    ),

                    "detectado_em": datetime.now().isoformat(),

                })

    return conflitos


def salvar_conflitos(modalidade, conflitos):

    if not conflitos:
        return

    caminho = caminho_conflitos(modalidade)

    anteriores = ler_json(caminho, [])

    if not isinstance(anteriores, list):
        anteriores = []

    mapa = {}

    for item in anteriores + conflitos:

        chave = (
            item.get("concurso"),
            item.get("fonte_a"),
            item.get("fonte_b"),
            json.dumps(
                item.get("resultado_a"),
                sort_keys=True
            ),
            json.dumps(
                item.get("resultado_b"),
                sort_keys=True
            )
        )

        mapa[chave] = item

    salvar_json(
        caminho,
        list(mapa.values())
    )


# ============================================================
# PRESERVAÇÃO DOS DADOS RAW
# ============================================================

def atualizar_raw(modalidade, respostas):
    """
    Preserva as respostas das fontes separadamente.

    Não substitui o histórico consolidado.
    """

    caminho = caminho_raw(modalidade)

    raw_anterior = carregar_raw(modalidade)

    novos = []

    for fonte, lista in respostas.items():

        for item in lista:

            registro = {

                "fonte": fonte,

                "modalidade": modalidade,

                "concurso": item.get("concurso"),

                "coletado_em": datetime.now().isoformat(),

                "dados": item,

            }

            registro["hash"] = calcular_hash(
                registro["dados"]
            )

            novos.append(registro)

    mapa = {}

    for item in raw_anterior + novos:

        chave = (

            item.get("fonte"),

            item.get("concurso"),

            item.get("hash")

        )

        mapa[chave] = item

    salvar_json(
        caminho,
        list(mapa.values())
    )

    return len(novos)


# ============================================================
# RECUPERAÇÃO DE CONCURSOS AUSENTES
# ============================================================

def recuperar_lacunas(
    modalidade,
    historico,
    ultimo_concurso
):
    """
    Procura concursos ausentes consultando a Caixa.

    Mantém os registros antigos.
    """

    mapa = {

        obter_numero_concurso(item): item

        for item in historico

    }

    if not ultimo_concurso:
        return []

    numero_atual = ultimo_concurso

    numero_mais_antigo = max(
        1,
        numero_atual - MAX_CONCURSOS_RECUPERACAO
    )

    recuperados = []

    for numero in range(
        numero_mais_antigo,
        numero_atual + 1
    ):

        if numero in mapa:
            continue

        logger.info(
            "%s | Recuperando concurso %s",
            modalidade,
            numero
        )

        resultado = buscar_caixa_concurso(
            modalidade,
            numero
        )

        if resultado:

            recuperados.append(resultado)

            mapa[numero] = resultado

    return recuperados


# ============================================================
# MESCLAGEM SEGURA DOS HISTÓRICOS
# ============================================================

def mesclar_historicos(
    historico_antigo,
    novos_resultados,
    modalidade
):
    """
    Mescla sem apagar registros existentes.

    A Caixa prevalece em caso de conflito de fonte.
    """

    mapa = {}

    for item in historico_antigo:

        numero = obter_numero_concurso(item)

        if numero > 0:
            mapa[numero] = item

    novos_resultados = ordenar_por_prioridade(
        novos_resultados
    )

    for item in novos_resultados:

        numero = obter_numero_concurso(item)

        if numero <= 0:
            continue

        if not validar_concurso(
            item,
            modalidade
        ):
            continue

        anterior = mapa.get(numero)

        if anterior is None:

            mapa[numero] = item

            continue

        fonte_anterior = anterior.get(
            "fonte",
            "desconhecida"
        )

        fonte_nova = item.get(
            "fonte",
            "desconhecida"
        )

        if prioridade_fonte(fonte_nova) < prioridade_fonte(
            fonte_anterior
        ):

            mapa[numero] = item

        elif resultados_equivalentes(
            anterior,
            item,
            modalidade
        ):

            # Preserva dados anteriores e atualiza
            # metadados da fonte mais confiável.
            combinado = dict(anterior)

            combinado.update(item)

            mapa[numero] = combinado

    return ordenar_concursos(
        list(mapa.values())
    )


# ============================================================
# ATUALIZAÇÃO DOS ÚLTIMOS 10 CONCURSOS
# ============================================================

def atualizar_ultimos10(modalidade, historico):
    """
    Gera um arquivo independente contendo
    exatamente os dez concursos mais recentes
    disponíveis no histórico.

    Nunca utiliza apenas os últimos registros
    recebidos de uma API.
    """

    ordenados = deduplicar_concursos(
        historico
    )

    ordenados = sorted(
        ordenados,
        key=obter_numero_concurso,
        reverse=True
    )

    ultimos = ordenados[:QUANTIDADE_ULTIMOS]

    # Arquivo em ordem cronológica crescente.
    ultimos = sorted(
        ultimos,
        key=obter_numero_concurso
    )

    salvar_json(
        caminho_ultimos10(modalidade),
        ultimos
    )

    return ultimos


# ============================================================
# SINCRONIZAÇÃO INDIVIDUAL
# ============================================================

def sincronizar_modalidade(modalidade):
    """
    Executa sincronização completa de uma modalidade.
    """

    logger.info(
        "================================================"
    )

    logger.info(
        "INICIANDO: %s",
        modalidade
    )

    historico_antigo = carregar_historico(
        modalidade
    )

    respostas = consultar_todas_fontes(
        modalidade
    )

    # Preserva os dados brutos coletados.
    quantidade_raw = atualizar_raw(
        modalidade,
        respostas
    )

    # Identifica divergências.
    conflitos = detectar_conflitos(
        respostas,
        modalidade
    )

    salvar_conflitos(
        modalidade,
        conflitos
    )

    # Seleciona o concurso mais recente confiável.
    ultimo = selecionar_resultado_confiavel(
        respostas,
        modalidade
    )

    if not ultimo:

        logger.warning(
            "%s | Nenhuma fonte retornou resultado válido",
            modalidade
        )

        # Mesmo sem conexão, não apaga os dados.
        atualizar_ultimos10(
            modalidade,
            historico_antigo
        )

        return {

            "modalidade": modalidade,

            "status": "sem_atualizacao",

            "historico": len(historico_antigo),

            "conflitos": len(conflitos),

            "raw": quantidade_raw,

        }

    numero_ultimo = ultimo["concurso"]

    # Junta resultados de todas as fontes.
    novos = []

    for lista in respostas.values():
        novos.extend(lista)

    # Recupera lacunas recentes.
    recuperados = recuperar_lacunas(
        modalidade,
        historico_antigo,
        numero_ultimo
    )

    novos.extend(recuperados)

    # Inclui o resultado selecionado.
    novos.append(ultimo)

    historico_final = mesclar_historicos(
        historico_antigo,
        novos,
        modalidade
    )

    # Preserva histórico existente.
    if PRESERVAR_HISTORICO:

        numeros_antigos = {

            obter_numero_concurso(item)

            for item in historico_antigo

        }

        numeros_finais = {

            obter_numero_concurso(item)

            for item in historico_final

        }

        faltantes = numeros_antigos - numeros_finais

        if faltantes:

            logger.error(
                "%s | Proteção de histórico acionada",
                modalidade
            )

            return {

                "modalidade": modalidade,

                "status": "historico_inconsistente",

                "historico": len(historico_antigo),

                "conflitos": len(conflitos),

            }

    # Salva somente se houver histórico válido.
    if historico_final:

        salvar_json(
            caminho_historico(modalidade),
            historico_final
        )

    # Atualiza arquivo dos dez concursos.
    ultimos10 = atualizar_ultimos10(
        modalidade,
        historico_final
    )

    sequencia = verificar_sequencia(
        historico_final
    )

    resultado_sync = {

        "modalidade": modalidade,

        "status": "sucesso",

        "concurso_mais_recente": numero_ultimo,

        "historico_anterior": len(historico_antigo),

        "historico_atual": len(historico_final),

        "novos_registros": max(
            0,
            len(historico_final) - len(historico_antigo)
        ),

        "recuperados": len(recuperados),

        "ultimos10": len(ultimos10),

        "lacunas": sequencia["lacunas"],

        "conflitos": len(conflitos),

        "raw": quantidade_raw,

        "sincronizado_em": datetime.now().isoformat(),

    }

    logger.info(
        "%s | Último concurso: %s",
        modalidade,
        numero_ultimo
    )

    logger.info(
        "%s | Histórico: %s registros",
        modalidade,
        len(historico_final)
    )

    logger.info(
        "%s | Últimos 10: %s registros",
        modalidade,
        len(ultimos10)
    )

    return resultado_sync


# ============================================================
# SINCRONIZAÇÃO DE TODAS AS MODALIDADES
# ============================================================

def sincronizar_todas_modalidades():
    """
    Executa a sincronização de todas as modalidades.
    """

    relatorio = {

        "versao": VERSAO,

        "inicio": datetime.now().isoformat(),

        "modalidades": {},

    }

    for modalidade in LOTERIAS:

        try:

            resultado = sincronizar_modalidade(
                modalidade
            )

            relatorio["modalidades"][modalidade] = (
                resultado
            )

        except Exception as erro:

            logger.exception(
                "Erro sincronizando %s",
                modalidade
            )

            relatorio["modalidades"][modalidade] = {

                "status": "erro",

                "mensagem": str(erro),

            }

    relatorio["fim"] = datetime.now().isoformat()

    salvar_json(
        RELATORIO_PATH,
        relatorio
    )

    return relatorio


# ============================================================
# FIM DA PARTE 3
# ============================================================

# A PARTE 4 CONTINUA AQUI.



# ============================================================
# LOTOLAB BRASIL - SYNC ENGINE V3
# PARTE 4/4
#
# EXECUTOR PRINCIPAL
# DIAGNOSTICO
# AUDITORIA
# TESTES
# RELATORIO FINAL
# ============================================================

import argparse
import sys


# ============================================================
# CORREÇÃO DE VALIDAÇÃO - SUPER SETE E DUPLA SENA
# ============================================================

def validar_concurso(resultado, modalidade):
    """
    Validação definitiva das modalidades.

    Super Sete permite repetição de algarismos,
    pois cada coluna possui sorteio independente.

    Dupla Sena possui dois sorteios de seis dezenas.
    """

    if not isinstance(resultado, dict):
        return False

    config = LOTERIAS.get(modalidade)

    if not config:
        return False

    numero = resultado.get("concurso")

    if not isinstance(numero, int) or numero <= 0:
        return False

    minimo = config["minimo"]
    maximo = config["maximo"]

    if modalidade == "duplasena":

        primeiro = resultado.get("dezenas", [])

        segundo = resultado.get(
            "segundo_sorteio", []
        )

        valido_1 = validar_lista_dezenas(
            primeiro, 6, minimo, maximo
        )

        valido_2 = validar_lista_dezenas(
            segundo, 6, minimo, maximo
        )

        resultado["validado"] = (
            valido_1 and valido_2
        )

        return resultado["validado"]

    dezenas = resultado.get("dezenas", [])

    # Super Sete permite algarismos repetidos.
    if modalidade == "supersete":

        if not isinstance(dezenas, list):
            return False

        if len(dezenas) != 7:
            return False

        for dezena in dezenas:

            if not isinstance(dezena, int):
                return False

            if dezena < 0 or dezena > 9:
                return False

        resultado["validado"] = True

        return True

    valido = validar_lista_dezenas(
        dezenas,
        config["quantidade"],
        minimo,
        maximo
    )

    if not valido:
        return False

    if modalidade == "maismilionaria":

        trevos = resultado.get("trevos", [])

        if not validar_lista_dezenas(
            trevos, 2, 1, 6
        ):
            return False

    resultado["validado"] = True

    return True


# ============================================================
# AUDITORIA DO HISTÓRICO
# ============================================================

def auditar_historico(modalidade):
    """
    Verifica a integridade do arquivo principal.
    """

    historico = carregar_historico(
        modalidade
    )

    problemas = []

    numeros = [
        obter_numero_concurso(item)
        for item in historico
    ]

    if not historico:

        problemas.append(
            "Histórico vazio"
        )

    if len(numeros) != len(set(numeros)):

        problemas.append(
            "Existem concursos duplicados"
        )

    if numeros != sorted(numeros):

        problemas.append(
            "Histórico fora de ordem cronológica"
        )

    invalidos = []

    for item in historico:

        if not validar_concurso(
            item,
            modalidade
        ):

            invalidos.append(
                obter_numero_concurso(item)
            )

    if invalidos:

        problemas.append(
            f"Concursos inválidos: {invalidos}"
        )

    sequencia = verificar_sequencia(
        historico
    )

    if sequencia["lacunas"]:

        problemas.append(
            "Existem lacunas no histórico"
        )

    return {

        "modalidade": modalidade,

        "total": len(historico),

        "primeiro_concurso": (
            numeros[0] if numeros else None
        ),

        "ultimo_concurso": (
            numeros[-1] if numeros else None
        ),

        "lacunas": sequencia["lacunas"],

        "invalidos": invalidos,

        "problemas": problemas,

        "integro": len(problemas) == 0,

    }


# ============================================================
# AUDITORIA DOS ÚLTIMOS 10
# ============================================================

def auditar_ultimos10(modalidade):
    """
    Compara o arquivo dos últimos dez concursos
    com os dez registros mais recentes do histórico.
    """

    historico = carregar_historico(
        modalidade
    )

    caminho = caminho_ultimos10(
        modalidade
    )

    ultimos_arquivo = ler_json(
        caminho,
        []
    )

    if not isinstance(ultimos_arquivo, list):
        ultimos_arquivo = []

    esperados = sorted(
        historico,
        key=obter_numero_concurso,
        reverse=True
    )[:QUANTIDADE_ULTIMOS]

    esperados = sorted(
        esperados,
        key=obter_numero_concurso
    )

    numeros_esperados = [
        obter_numero_concurso(item)
        for item in esperados
    ]

    numeros_arquivo = [
        obter_numero_concurso(item)
        for item in ultimos_arquivo
    ]

    correto = (
        numeros_esperados == numeros_arquivo
    )

    return {

        "modalidade": modalidade,

        "quantidade_esperada": len(
            numeros_esperados
        ),

        "quantidade_arquivo": len(
            numeros_arquivo
        ),

        "concursos_esperados": numeros_esperados,

        "concursos_arquivo": numeros_arquivo,

        "correto": correto,

    }


# ============================================================
# RECONSTRUÇÃO DOS ARQUIVOS
# ============================================================

def reconstruir_arquivos(modalidade):
    """
    Reconstrói o arquivo dos últimos dez
    a partir do histórico principal.

    Não consulta a internet.
    """

    historico = carregar_historico(
        modalidade
    )

    if not historico:

        return {

            "status": "sem_historico",

            "modalidade": modalidade,

        }

    ultimos = atualizar_ultimos10(
        modalidade,
        historico
    )

    auditoria = auditar_ultimos10(
        modalidade
    )

    return {

        "status": (
            "sucesso"
            if auditoria["correto"]
            else "erro"
        ),

        "modalidade": modalidade,

        "historico": len(historico),

        "ultimos10": len(ultimos),

        "auditoria": auditoria,

    }


# ============================================================
# DIAGNÓSTICO DAS FONTES
# ============================================================

def diagnosticar_fontes(modalidade):
    """
    Consulta as fontes e verifica quais retornam
    dados estruturalmente válidos.
    """

    respostas = consultar_todas_fontes(
        modalidade
    )

    diagnostico = {}

    for fonte, lista in respostas.items():

        validos = []

        for item in lista:

            if validar_concurso(
                item,
                modalidade
            ):

                validos.append(item)

        numeros = [
            item["concurso"]
            for item in validos
        ]

        diagnostico[fonte] = {

            "disponivel": len(validos) > 0,

            "registros": len(validos),

            "ultimo_concurso": (
                max(numeros)
                if numeros
                else None
            ),

            "concursos": numeros[-10:],

        }

    selecionado = selecionar_resultado_confiavel(
        respostas,
        modalidade
    )

    return {

        "modalidade": modalidade,

        "fontes": diagnostico,

        "concurso_selecionado": (
            selecionado["concurso"]
            if selecionado
            else None
        ),

        "diagnosticado_em": datetime.now().isoformat(),

    }


# ============================================================
# TESTES AUTOMÁTICOS
# ============================================================

def executar_testes_locais():
    """
    Testes sem conexão com a internet.
    """

    resultados = []

    def registrar(nome, condicao):

        resultados.append({

            "teste": nome,

            "resultado": (
                "APROVADO"
                if condicao
                else "FALHOU"
            ),

        })

    # Teste de quantidade Mega-Sena.
    registrar(
        "Mega-Sena com seis dezenas",

        validar_lista_dezenas(
            [1, 10, 20, 30, 40, 60],
            6, 1, 60
        )
    )

    # Teste de duplicidade.
    registrar(
        "Mega-Sena sem duplicidade",

        not validar_lista_dezenas(
            [1, 10, 10, 30, 40, 60],
            6, 1, 60
        )
    )

    # Teste de Lotomania.
    registrar(
        "Lotomania aceita zero",

        validar_lista_dezenas(
            list(range(20)),
            20, 0, 99
        )
    )

    # Teste de Super Sete.
    super_sete = {

        "concurso": 100,

        "dezenas": [1, 1, 3, 4, 4, 8, 9],

    }

    registrar(
        "Super Sete aceita algarismos repetidos",

        validar_concurso(
            super_sete,
            "supersete"
        )
    )

    # Teste de Dupla Sena.
    dupla_sena = {

        "concurso": 100,

        "dezenas": [1, 2, 3, 4, 5, 6],

        "segundo_sorteio": [
            10, 11, 12, 13, 14, 15
        ],

    }

    registrar(
        "Dupla Sena com dois sorteios",

        validar_concurso(
            dupla_sena,
            "duplasena"
        )
    )

    registrar(
        "Dupla Sena marca registro validado",

        dupla_sena.get("validado") is True
    )

    # Teste de +Milionária.
    mais_milionaria = {

        "concurso": 100,

        "dezenas": [1, 5, 10, 20, 30, 50],

        "trevos": [2, 5],

    }

    registrar(
        "+Milionária com dois trevos",

        validar_concurso(
            mais_milionaria,
            "maismilionaria"
        )
    )

    # Teste de deduplicação.
    lista = [

        {"numero": 10},

        {"numero": 11},

        {"numero": 10},

    ]

    deduplicada = deduplicar_concursos(
        lista
    )

    registrar(
        "Deduplicação de concursos",

        len(deduplicada) == 2
    )

    # Teste de lacunas.
    lacunas = identificar_lacunas([

        {"numero": 10},

        {"numero": 11},

        {"numero": 13},

    ])

    registrar(
        "Detecção de concurso ausente",

        lacunas == [12]
    )

    # Teste de comparação.
    a = {

        "concurso": 100,

        "dezenas": [1, 2, 3, 4, 5, 6],

    }

    b = {

        "concurso": 100,

        "dezenas": [6, 5, 4, 3, 2, 1],

    }

    registrar(
        "Comparação independente da ordem",

        resultados_equivalentes(
            a,
            b,
            "megasena"
        )
    )

    aprovados = sum(
        1
        for item in resultados
        if item["resultado"] == "APROVADO"
    )

    total = len(resultados)

    relatorio = {

        "total_testes": total,

        "aprovados": aprovados,

        "falhas": total - aprovados,

        "status": (
            "APROVADO"
            if aprovados == total
            else "FALHOU"
        ),

        "testes": resultados,

        "executado_em": datetime.now().isoformat(),

    }

    salvar_json(
        BASE_DIR / "testes_sync.json",
        relatorio
    )

    for item in resultados:

        logger.info(
            "TESTE | %s | %s",
            item["teste"],
            item["resultado"]
        )

    logger.info(
        "TESTES: %s/%s aprovados",
        aprovados,
        total
    )

    return relatorio


# ============================================================
# AUDITORIA GERAL
# ============================================================

def auditar_todas_modalidades():

    resultado = {}

    for modalidade in LOTERIAS:

        resultado[modalidade] = {

            "historico": auditar_historico(
                modalidade
            ),

            "ultimos10": auditar_ultimos10(
                modalidade
            ),

        }

    return resultado


# ============================================================
# RELATÓRIO FINAL
# ============================================================

def gerar_relatorio_final(
    sincronizacao=None,
    auditoria=None,
    testes=None
):

    relatorio = {

        "sistema": "LotoLab Brasil",

        "versao": VERSAO,

        "executado_em": datetime.now().isoformat(),

        "sincronizacao": sincronizacao or {},

        "auditoria": auditoria or {},

        "testes": testes or {},

    }

    salvar_json(
        BASE_DIR / "sync_report_final.json",
        relatorio
    )

    return relatorio


# ============================================================
# EXECUTOR COMPLETO
# ============================================================

def executar_sistema():
    """
    Executa sincronização, auditoria e testes.
    """

    logger.info(
        "============================================"
    )

    logger.info(
        "LOTOLAB BRASIL - SYNC ENGINE V3"
    )

    logger.info(
        "INICIANDO SISTEMA COMPLETO"
    )

    # 1. Sincronização.
    sincronizacao = sincronizar_todas_modalidades()

    # 2. Auditoria.
    auditoria = auditar_todas_modalidades()

    # 3. Testes locais.
    testes = executar_testes_locais()

    # 4. Relatório consolidado.
    relatorio = gerar_relatorio_final(
        sincronizacao,
        auditoria,
        testes
    )

    logger.info(
        "============================================"
    )

    logger.info(
        "PROCESSAMENTO FINALIZADO"
    )

    logger.info(
        "Relatório: %s",
        BASE_DIR / "sync_report_final.json"
    )

    return relatorio


# ============================================================
# EXECUÇÃO INDIVIDUAL
# ============================================================

def executar_modalidade(modalidade):
    """
    Sincroniza uma modalidade e executa auditoria.
    """

    sincronizacao = sincronizar_modalidade(
        modalidade
    )

    auditoria = {

        "historico": auditar_historico(
            modalidade
        ),

        "ultimos10": auditar_ultimos10(
            modalidade
        ),

    }

    return gerar_relatorio_final(
        {modalidade: sincronizacao},
        {modalidade: auditoria}
    )


# ============================================================
# INTERFACE DE LINHA DE COMANDO
# ============================================================

def main():

    parser = argparse.ArgumentParser(

        description=(
            "LotoLab Brasil - Sync Engine V3"
        )

    )

    parser.add_argument(

        "--modalidade",

        choices=list(LOTERIAS.keys()),

        help="Sincronizar somente uma modalidade"

    )

    parser.add_argument(

        "--diagnostico",

        action="store_true",

        help="Diagnosticar as fontes disponíveis"

    )

    parser.add_argument(

        "--reconstruir",

        action="store_true",

        help="Reconstruir os arquivos dos últimos dez"

    )

    parser.add_argument(

        "--testes",

        action="store_true",

        help="Executar testes locais"

    )

    parser.add_argument(

        "--sem-sync",

        action="store_true",

        help="Não executar sincronização"

    )

    args = parser.parse_args()

    if args.testes:

        executar_testes_locais()

        return

    if args.reconstruir:

        modalidades = (

            [args.modalidade]
            if args.modalidade
            else list(LOTERIAS.keys())

        )

        for modalidade in modalidades:

            resultado = reconstruir_arquivos(
                modalidade
            )

            logger.info(
                "RECONSTRUÇÃO | %s",
                resultado
            )

        return

    if args.diagnostico:

        modalidades = (

            [args.modalidade]
            if args.modalidade
            else list(LOTERIAS.keys())

        )

        for modalidade in modalidades:

            resultado = diagnosticar_fontes(
                modalidade
            )

            logger.info(
                "DIAGNÓSTICO | %s",
                json.dumps(
                    resultado,
                    ensure_ascii=False
                )
            )

        return

    if args.sem_sync:

        auditoria = auditar_todas_modalidades()

        gerar_relatorio_final(
            auditoria=auditoria
        )

        logger.info(
            "Auditoria concluída sem sincronização."
        )

        return

    if args.modalidade:

        executar_modalidade(
            args.modalidade
        )

    else:

        executar_sistema()


# ============================================================
# INICIALIZAÇÃO
# ============================================================

if __name__ == "__main__":

    try:

        main()

    except KeyboardInterrupt:

        logger.warning(
            "Execução interrompida pelo usuário."
        )

        sys.exit(130)

    except Exception as erro:

        logger.exception(
            "ERRO FATAL NO SYNC ENGINE: %s",
            erro
        )

        sys.exit(1)


# ============================================================
# FIM DO LOTOLAB BRASIL - SYNC ENGINE V3
# ============================================================
