
"""
LO TOLAB BRASIL - SYNC ENGINE V2
PARTE 1/2

Modalidades:
- Mega-Sena
- Quina
- Lotomania
- Timemania
- Dupla Sena
- Dia de Sorte
- Super Sete
- +Milionária

Fontes:
- Caixa Oficial
- Guidi API
- Vercel API
- Heroku API
"""

import os
import json
import time
import logging
import requests
from datetime import datetime
from pathlib import Path
from collections import defaultdict

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None


# ============================================================
# CONFIGURAÇÕES
# ============================================================

BASE_DIR = Path("data")

BASE_DIR.mkdir(parents=True, exist_ok=True)

ARQUIVO_RELATORIO = BASE_DIR / "sync_report.json"

MAX_TENTATIVAS = 3
TIMEOUT = 25
INTERVALO_RETRY = 2

MAX_LACUNAS_HISTORICO = 30

FONTES = {
    "caixa": {
        "prioridade": 1,
    },
    "guidi": {
        "prioridade": 2,
    },
    "vercel": {
        "prioridade": 3,
    },
    "heroku": {
        "prioridade": 4,
    },
}


# ============================================================
# MODALIDADES
# ============================================================

LOTERIAS = {
    "megasena": {
        "nome": "Mega-Sena",
        "arquivo": "megasena.json",
        "ultimos10": "megasena_ultimos_10.json",
    },
    "quina": {
        "nome": "Quina",
        "arquivo": "quina.json",
        "ultimos10": "quina_ultimos_10.json",
    },
    "lotomania": {
        "nome": "Lotomania",
        "arquivo": "lotomania.json",
        "ultimos10": "lotomania_ultimos_10.json",
    },
    "timemania": {
        "nome": "Timemania",
        "arquivo": "timemania.json",
        "ultimos10": "timemania_ultimos_10.json",
    },
    "duplasena": {
        "nome": "Dupla Sena",
        "arquivo": "duplasena.json",
        "ultimos10": "duplasena_ultimos_10.json",
    },
    "diadesorte": {
        "nome": "Dia de Sorte",
        "arquivo": "diadesorte.json",
        "ultimos10": "diadesorte_ultimos_10.json",
    },
    "supersete": {
        "nome": "Super Sete",
        "arquivo": "supersete.json",
        "ultimos10": "supersete_ultimos_10.json",
    },
    "maismilionaria": {
        "nome": "+Milionária",
        "arquivo": "maismilionaria.json",
        "ultimos10": "maismilionaria_ultimos_10.json",
    },
}


# ============================================================
# ENDPOINTS
# ============================================================

URL_CAIXA = (
    "https://servicebus2.caixa.gov.br"
    "/portaldeloterias/api"
)

URL_GUIDI = (
    "https://loteriascaixa-api.herokuapp.com/api"
)

URL_VERCEL = (
    "https://loteriascaixa-api.vercel.app/api"
)

URL_HEROKU = (
    "https://loteriascaixa-api.herokuapp.com/api"
)


# ============================================================
# LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("LotoLabSync")


# ============================================================
# CONTROLE DE FALHAS
# ============================================================

FALHAS = defaultdict(int)
CIRCUIT_BREAKER = defaultdict(float)

LIMITE_FALHAS = 3
TEMPO_BLOQUEIO = 120


def provedor_disponivel(chave):
    """
    Verifica se o provedor está liberado
    para receber novas requisições.
    """

    bloqueio = CIRCUIT_BREAKER[chave]

    if time.time() < bloqueio:
        return False

    return True


def registrar_sucesso(chave):
    FALHAS[chave] = 0
    CIRCUIT_BREAKER[chave] = 0


def registrar_falha(chave):
    FALHAS[chave] += 1

    if FALHAS[chave] >= LIMITE_FALHAS:
        CIRCUIT_BREAKER[chave] = (
            time.time() + TEMPO_BLOQUEIO
        )

        logger.warning(
            "Circuit breaker ativado: %s",
            chave
        )


# ============================================================
# UTILITÁRIOS
# ============================================================

def numero_concurso(item):
    """
    Extrai o número do concurso de diferentes formatos.
    """

    if not isinstance(item, dict):
        return 0

    campos = [
        "concurso",
        "numero",
        "numeroConcurso",
        "concurso_numero",
    ]

    for campo in campos:
        valor = item.get(campo)

        if valor is not None:
            try:
                return int(valor)
            except (ValueError, TypeError):
                pass

    return 0


def ordenar_por_concurso(lista):
    return sorted(
        lista,
        key=numero_concurso
    )


def deduplicar_por_concurso(lista):
    """
    Remove concursos duplicados.
    """

    mapa = {}

    for item in lista:
        numero = numero_concurso(item)

        if numero > 0:
            mapa[numero] = item

    return ordenar_por_concurso(
        list(mapa.values())
    )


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
            "Erro lendo %s: %s",
            caminho,
            erro
        )

        return padrao


def salvar_json(caminho, dados):
    """
    Salva JSON de forma atômica.
    Evita deixar o arquivo incompleto
    se a execução for interrompida.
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


def extrair_lista(dados):
    """
    Converte diferentes respostas de APIs
    em uma lista de concursos.
    """

    if isinstance(dados, list):
        return dados

    if isinstance(dados, dict):

        for chave in [
            "resultados",
            "concursos",
            "data",
            "dados",
        ]:
            valor = dados.get(chave)

            if isinstance(valor, list):
                return valor

        if numero_concurso(dados) > 0:
            return [dados]

    return []


# ============================================================
# REQUISIÇÕES HTTP
# ============================================================

def requisicao_json(
    url,
    chave,
    params=None,
    headers=None
):
    """
    Requisição com tentativas automáticas,
    timeout e controle de falhas.
    """

    if not provedor_disponivel(chave):
        logger.warning(
            "Provedor temporariamente bloqueado: %s",
            chave
        )

        return None

    headers = headers or {}

    headers.setdefault(
        "User-Agent",
        "Mozilla/5.0 LotoLabSync/2.0"
    )

    for tentativa in range(
        1,
        MAX_TENTATIVAS + 1
    ):

        try:

            if curl_requests:
                resposta = curl_requests.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=TIMEOUT,
                    impersonate="chrome"
                )

            else:
                resposta = requests.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=TIMEOUT
                )

            resposta.raise_for_status()

            dados = resposta.json()

            registrar_sucesso(chave)

            return dados

        except Exception as erro:

            logger.warning(
                "%s | tentativa %s/%s | %s",
                chave,
                tentativa,
                MAX_TENTATIVAS,
                erro
            )

            registrar_falha(chave)

            if tentativa < MAX_TENTATIVAS:
                time.sleep(
                    INTERVALO_RETRY * tentativa
                )

    return None


# ============================================================
# NORMALIZAÇÃO CAIXA
# ============================================================

def formatar_padrao_caixa(dados):
    """
    Padroniza campos comuns da Caixa.
    """

    if not isinstance(dados, dict):
        return None

    numero = numero_concurso(dados)

    if numero <= 0:
        return None

    dezenas = (
        dados.get("listaDezenas")
        or dados.get("dezenas")
        or []
    )

    dezenas = [
        str(d).zfill(2)
        for d in dezenas
    ]

    resultado = {
        "concurso": numero,
        "data": (
            dados.get("dataApuracao")
            or dados.get("data")
        ),
        "dezenas": dezenas,
        "origem": "caixa",
        "atualizado_em": datetime.now().isoformat(),
    }

    campos_extras = [
        "localSorteio",
        "nomeMunicipioUFSorteio",
        "valorArrecadado",
        "valorEstimadoProximoConcurso",
        "valorAcumuladoProximoConcurso",
        "numeroConcursoAnterior",
        "numeroConcursoProximo",
        "listaRateioPremio",
        "indicadorConcursoEspecial",
    ]

    for campo in campos_extras:
        if campo in dados:
            resultado[campo] = dados[campo]

    return resultado


# ============================================================
# NORMALIZAÇÃO GUIDI
# ============================================================

def formatar_padrao_guidi(dados):
    """
    Padroniza respostas da Guidi API.
    """

    if not isinstance(dados, dict):
        return None

    numero = numero_concurso(dados)

    if numero <= 0:
        return None

    dezenas = (
        dados.get("dezenas")
        or dados.get("listaDezenas")
        or dados.get("numeros")
        or []
    )

    dezenas = [
        str(d).zfill(2)
        for d in dezenas
    ]

    resultado = {
        "concurso": numero,
        "data": (
            dados.get("data")
            or dados.get("dataApuracao")
        ),
        "dezenas": dezenas,
        "origem": "guidi",
        "atualizado_em": datetime.now().isoformat(),
    }

    for campo in [
        "premiacoes",
        "rateio",
        "acumulado",
        "valorAcumulado",
        "valorEstimadoProximoConcurso",
        "local",
        "timeCoracao",
        "mesSorte",
    ]:

        if campo in dados:
            resultado[campo] = dados[campo]

    return resultado


# ============================================================
# NORMALIZAÇÃO GENÉRICA
# ============================================================

def normalizar_item_generico(dados, origem):
    """
    Normaliza dados provenientes dos espelhos.
    """

    if not isinstance(dados, dict):
        return None

    numero = numero_concurso(dados)

    if numero <= 0:
        return None

    if origem == "caixa":
        return formatar_padrao_caixa(dados)

    if origem == "guidi":
        return formatar_padrao_guidi(dados)

    dezenas = (
        dados.get("dezenas")
        or dados.get("listaDezenas")
        or dados.get("numeros")
        or []
    )

    if not isinstance(dezenas, list):
        dezenas = []

    dezenas = [
        str(d).zfill(2)
        for d in dezenas
    ]

    resultado = {
        "concurso": numero,
        "data": (
            dados.get("data")
            or dados.get("dataApuracao")
        ),
        "dezenas": dezenas,
        "origem": origem,
        "atualizado_em": datetime.now().isoformat(),
    }

    for campo, valor in dados.items():

        if campo not in resultado:
            resultado[campo] = valor

    return resultado


# ============================================================
# RESUMO DO CONCURSO
# ============================================================

def resumir(item):
    """
    Gera uma estrutura compacta
    para os arquivos de histórico.
    """

    if not isinstance(item, dict):
        return None

    numero = numero_concurso(item)

    if numero <= 0:
        return None

    resultado = dict(item)

    resultado["concurso"] = numero

    return resultado


# ============================================================
# CONSULTA DE CONCURSO ESPECÍFICO
# ============================================================

def buscar_concurso_especifico(
    modalidade,
    concurso,
    fonte
):
    """
    Consulta um concurso específico
    em uma das quatro fontes.
    """

    chave = f"{fonte}_{modalidade}"

    if fonte == "caixa":

        url = (
            f"{URL_CAIXA}/{modalidade}/{concurso}"
        )

        dados = requisicao_json(
            url,
            chave,
            headers={
                "Accept": "application/json",
                "Referer": "https://loterias.caixa.gov.br/",
            }
        )

    elif fonte == "guidi":

        url = (
            f"{URL_GUIDI}/{modalidade}/{concurso}"
        )

        dados = requisicao_json(
            url,
            chave
        )

    elif fonte == "vercel":

        url = (
            f"{URL_VERCEL}/{modalidade}/{concurso}"
        )

        dados = requisicao_json(
            url,
            chave
        )

    elif fonte == "heroku":

        url = (
            f"{URL_HEROKU}/{modalidade}/{concurso}"
        )

        dados = requisicao_json(
            url,
            chave
        )

    else:
        return None

    if not dados:
        return None

    if fonte == "caixa":
        return formatar_padrao_caixa(dados)

    if fonte == "guidi":
        return formatar_padrao_guidi(dados)

    return normalizar_item_generico(
        dados,
        fonte
    )


# ============================================================
# CONSULTA DE LOTE
# ============================================================

def buscar_lote_fonte(
    modalidade,
    fonte
):
    """
    Busca o histórico disponibilizado
    por determinada fonte.
    """

    chave = f"{fonte}_{modalidade}"

    if fonte == "caixa":
        return []

    if fonte == "guidi":

        url = f"{URL_GUIDI}/{modalidade}"

    elif fonte == "vercel":

        url = f"{URL_VERCEL}/{modalidade}"

    elif fonte == "heroku":

        url = f"{URL_HEROKU}/{modalidade}"

    else:
        return []

    dados = requisicao_json(
        url,
        chave
    )

    lista = extrair_lista(dados)

    normalizados = []

    for item in lista:

        resultado = normalizar_item_generico(
            item,
            fonte
        )

        if resultado:
            normalizados.append(resultado)

    return deduplicar_por_concurso(
        normalizados
    )


# ============================================================
# PARTE 2 CONTINUA AQUI
# ============================================================

# ============================================================
# BUSCAR MELHOR CONCURSO
# ============================================================

def buscar_melhor_concurso(modalidade):
    """
    Consulta todas as fontes disponíveis e seleciona
    o maior número de concurso encontrado.

    Em caso de empate, respeita a prioridade:
    Caixa > Guidi > Vercel > Heroku.
    """

    candidatos = []

    for fonte in [
        "caixa",
        "guidi",
        "vercel",
        "heroku",
    ]:

        try:

            if fonte == "caixa":

                url = f"{URL_CAIXA}/{modalidade}"

                dados = requisicao_json(
                    url,
                    f"{fonte}_{modalidade}",
                    headers={
                        "Accept": "application/json",
                        "Referer": "https://loterias.caixa.gov.br/",
                    }
                )

                if dados:

                    item = normalizar_item_generico(
                        dados,
                        fonte
                    )

                    if item:
                        candidatos.append(item)

            else:

                lote = buscar_lote_fonte(
                    modalidade,
                    fonte
                )

                if lote:

                    maior = max(
                        lote,
                        key=numero_concurso
                    )

                    candidatos.append(maior)

        except Exception as erro:

            logger.exception(
                "Erro consultando %s para %s: %s",
                fonte,
                modalidade,
                erro
            )

    if not candidatos:
        logger.warning(
            "%s: nenhuma fonte retornou concurso válido",
            modalidade
        )

        return None

    candidatos.sort(
        key=lambda item: (
            numero_concurso(item),
            -FONTES.get(
                item.get("origem"),
                {"prioridade": 99}
            )["prioridade"]
        ),
        reverse=True
    )

    melhor = candidatos[0]

    logger.info(
        "%s: concurso selecionado %s | fonte: %s",
        modalidade,
        numero_concurso(melhor),
        melhor.get("origem")
    )

    return melhor


# ============================================================
# OBTER CONCURSO EM TODAS AS FONTES
# ============================================================

def buscar_concurso_em_todas_fontes(
    modalidade,
    concurso
):
    """
    Tenta encontrar um concurso específico
    nas quatro fontes.
    """

    for fonte in [
        "caixa",
        "guidi",
        "vercel",
        "heroku",
    ]:

        try:

            item = buscar_concurso_especifico(
                modalidade,
                concurso,
                fonte
            )

            if item and numero_concurso(item) == concurso:
                return item

        except Exception as erro:

            logger.warning(
                "Falha buscando %s em %s: %s",
                concurso,
                fonte,
                erro
            )

    return None


# ============================================================
# MONTAR ÚLTIMOS 10 CONCURSOS
# ============================================================

def montar_ultimos_10(
    modalidade,
    concurso_atual
):
    """
    Gera uma lista com os dez concursos consecutivos
    anteriores ou iguais ao concurso atual.

    Não grava uma lista incompleta.
    """

    if not concurso_atual:
        return []

    numero_atual = numero_concurso(
        concurso_atual
    )

    if numero_atual <= 0:
        return []

    caminho = (
        BASE_DIR /
        LOTERIAS[modalidade]["ultimos10"]
    )

    historico = ler_json(caminho, [])

    mapa = {}

    for item in historico:

        numero = numero_concurso(item)

        if numero > 0:
            mapa[numero] = item

    # Inclui o concurso mais recente selecionado.
    mapa[numero_atual] = resumir(
        concurso_atual
    )

    # Calcula os dez concursos esperados.
    esperados = list(
        range(
            max(1, numero_atual - 9),
            numero_atual + 1
        )
    )

    # Busca somente os concursos que estão faltando.
    faltantes = [
        numero
        for numero in esperados
        if numero not in mapa
    ]

    for numero in faltantes:

        logger.info(
            "%s: recuperando concurso faltante %s",
            modalidade,
            numero
        )

        item = buscar_concurso_em_todas_fontes(
            modalidade,
            numero
        )

        if item:
            mapa[numero] = resumir(item)

    # Confere se todos os dez concursos existem.
    resultado = [
        mapa[numero]
        for numero in esperados
        if numero in mapa
    ]

    if len(resultado) != 10:

        logger.warning(
            "%s: últimos dez incompletos (%s/10). "
            "Arquivo anterior preservado.",
            modalidade,
            len(resultado)
        )

        return []

    resultado = ordenar_por_concurso(
        resultado
    )

    # Validação da sequência.
    numeros = [
        numero_concurso(item)
        for item in resultado
    ]

    if numeros != esperados:

        logger.error(
            "%s: sequência inválida nos últimos dez",
            modalidade
        )

        return []

    salvar_json(
        caminho,
        resultado
    )

    logger.info(
        "%s: últimos dez atualizados: %s até %s",
        modalidade,
        numeros[0],
        numeros[-1]
    )

    return resultado


# ============================================================
# ATUALIZAR HISTÓRICO COMPLETO
# ============================================================

def atualizar_historico(
    modalidade,
    concurso_atual
):
    """
    Atualiza o histórico incremental.

    Preserva concursos anteriores e adiciona
    o concurso mais recente.
    """

    caminho = (
        BASE_DIR /
        LOTERIAS[modalidade]["arquivo"]
    )

    historico = ler_json(caminho, [])

    if not isinstance(historico, list):
        historico = []

    mapa = {}

    for item in historico:

        numero = numero_concurso(item)

        if numero > 0:
            mapa[numero] = item

    # Inclui o concurso atual.
    numero_atual = numero_concurso(
        concurso_atual
    )

    if numero_atual > 0:

        mapa[numero_atual] = resumir(
            concurso_atual
        )

    # Recupera lacunas recentes do histórico.
    if mapa:

        maior = max(mapa.keys())

        menor = max(
            1,
            maior - MAX_LACUNAS_HISTORICO
        )

        for numero in range(
            menor,
            maior + 1
        ):

            if numero in mapa:
                continue

            logger.info(
                "%s: recuperando lacuna histórica %s",
                modalidade,
                numero
            )

            item = buscar_concurso_em_todas_fontes(
                modalidade,
                numero
            )

            if item:
                mapa[numero] = resumir(item)

    resultado = ordenar_por_concurso(
        list(mapa.values())
    )

    salvar_json(
        caminho,
        resultado
    )

    logger.info(
        "%s: histórico atualizado com %s concursos",
        modalidade,
        len(resultado)
    )

    return resultado


# ============================================================
# PROCESSAR UMA MODALIDADE
# ============================================================

def processar_loteria(modalidade):
    """
    Executa o ciclo completo de sincronização
    de uma modalidade.
    """

    inicio = time.time()

    relatorio = {
        "modalidade": modalidade,
        "nome": LOTERIAS[modalidade]["nome"],
        "status": "iniciado",
        "concurso_anterior": None,
        "concurso_atual": None,
        "fonte": None,
        "historico": 0,
        "ultimos_10": 0,
        "duracao_segundos": 0,
        "erros": [],
    }

    logger.info(
        "========================================"
    )

    logger.info(
        "INICIANDO %s",
        LOTERIAS[modalidade]["nome"]
    )

    try:

        caminho_historico = (
            BASE_DIR /
            LOTERIAS[modalidade]["arquivo"]
        )

        historico_anterior = ler_json(
            caminho_historico,
            []
        )

        if historico_anterior:

            relatorio["concurso_anterior"] = max(
                numero_concurso(item)
                for item in historico_anterior
            )

        # Consulta todas as fontes.
        concurso_atual = buscar_melhor_concurso(
            modalidade
        )

        if not concurso_atual:

            relatorio["status"] = "sem_dados"

            relatorio["erros"].append(
                "Nenhuma fonte retornou concurso válido"
            )

            return relatorio

        numero_atual = numero_concurso(
            concurso_atual
        )

        relatorio["concurso_atual"] = numero_atual

        relatorio["fonte"] = concurso_atual.get(
            "origem"
        )

        # Atualiza histórico.
        historico = atualizar_historico(
            modalidade,
            concurso_atual
        )

        relatorio["historico"] = len(
            historico
        )

        # Atualiza os últimos dez.
        ultimos = montar_ultimos_10(
            modalidade,
            concurso_atual
        )

        relatorio["ultimos_10"] = len(
            ultimos
        )

        if len(ultimos) == 10:
            relatorio["status"] = "sucesso"

        else:
            relatorio["status"] = (
                "parcial_ultimos_10"
            )

            relatorio["erros"].append(
                "Não foi possível completar os dez concursos consecutivos"
            )

    except Exception as erro:

        logger.exception(
            "Erro processando %s",
            modalidade
        )

        relatorio["status"] = "erro"

        relatorio["erros"].append(
            str(erro)
        )

    finally:

        relatorio["duracao_segundos"] = round(
            time.time() - inicio,
            2
        )

    logger.info(
        "%s finalizado: %s",
        modalidade,
        relatorio["status"]
    )

    return relatorio


# ============================================================
# RELATÓRIO GERAL
# ============================================================

def salvar_relatorio(relatorios):
    """
    Salva relatório completo da execução.
    """

    total = len(relatorios)

    sucessos = sum(
        1
        for item in relatorios
        if item["status"] == "sucesso"
    )

    erros = sum(
        1
        for item in relatorios
        if item["status"] == "erro"
    )

    parciais = sum(
        1
        for item in relatorios
        if item["status"] == "parcial_ultimos_10"
    )

    dados = {
        "executado_em": datetime.now().isoformat(),
        "total_modalidades": total,
        "sucessos": sucessos,
        "parciais": parciais,
        "erros": erros,
        "resultados": relatorios,
    }

    salvar_json(
        ARQUIVO_RELATORIO,
        dados
    )

    logger.info(
        "Relatório salvo em %s",
        ARQUIVO_RELATORIO
    )


# ============================================================
# EXECUÇÃO PRINCIPAL
# ============================================================

def main():

    logger.info(
        "========================================"
    )

    logger.info(
        "LOTOLAB BRASIL - SYNC ENGINE V2"
    )

    logger.info(
        "Iniciando sincronização das modalidades"
    )

    relatorios = []

    for modalidade in LOTERIAS:

        resultado = processar_loteria(
            modalidade
        )

        relatorios.append(resultado)

    salvar_relatorio(
        relatorios
    )

    sucessos = sum(
        1
        for item in relatorios
        if item["status"] == "sucesso"
    )

    logger.info(
        "========================================"
    )

    logger.info(
        "SINCRONIZAÇÃO FINALIZADA"
    )

    logger.info(
        "Modalidades: %s",
        len(LOTERIAS)
    )

    logger.info(
        "Sucessos: %s",
        sucessos
    )

    logger.info(
        "========================================"
    )


# ============================================================
# INICIALIZAÇÃO
# ============================================================

if __name__ == "__main__":
    main()
