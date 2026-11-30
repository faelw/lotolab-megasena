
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
