"""Monta o que a API usa a partir de variáveis de ambiente: pool do Postgres, embedder, Groq e agente.

Separado de app.py para os testes da API trocarem tudo isto por versões falsas.
"""
import logging
import os
from dataclasses import dataclass, field

from rag.agente import Agente, FontesPool
from rag.registro import Limites, Registro

log = logging.getLogger("api")
MAX_ESPERA_GROQ = 8.0  # segundos somados de espera pelo limite por minuto antes de devolver 503
MOTORES = ("manual", "langgraph")


@dataclass
class Servicos:
    agente: object  # algo com perguntar(pergunta) -> RespostaAgente; com conversa=True, aceita thread_id
    registro: object  # algo com contar, gravar e banco_ok, como rag.registro.Registro
    sal: str
    limites: Limites = field(default_factory=Limites)
    confiar_proxy: bool = False  # True atrás do proxy da nuvem, que informa o IP em X-Forwarded-For
    fechar: object = None
    acervo: object = None  # o que as ferramentas MCP consultam (mcp_ufg.ferramentas.AcervoPool)
    registro_mcp: object = None  # tokens, limite e rastreio do MCP (mcp_ufg.http.RegistroMCP)


def _inteiro(nome: str, padrao: int) -> int:
    return int(os.environ.get(nome) or padrao)


def criar_agente(motor: str, fontes, cliente, pool=None):
    """AGENTE_MOTOR=manual (padrão) ou langgraph. Só o langgraph aceita conversa (thread_id).

    Com o pool do Postgres, a memória das conversas fica no banco (rag/memoria.py) e sobrevive ao app ir a
    zero réplicas. Sem pool (testes), fica no processo.
    """
    if motor == "manual":
        return Agente(fontes, cliente)
    if motor == "langgraph":
        from rag.agente_grafo import AgenteGrafo, checkpointer_em_memoria

        if pool is None:
            return AgenteGrafo(fontes, cliente, checkpointer=checkpointer_em_memoria())
        from rag.memoria import checkpointer_postgres, limpar_conversas_antigas

        saver = checkpointer_postgres(pool)
        try:  # o app sobe de novo a cada vez que sai do zero: um bom momento para a limpeza
            log.info("conversas antigas apagadas: %d", limpar_conversas_antigas(pool, saver))
        except Exception:  # sem limpeza a demo continua funcionando; só cresce mais devagar
            log.exception("falha ao apagar conversas antigas")
        return AgenteGrafo(fontes, cliente, checkpointer=saver)
    raise ValueError(f"AGENTE_MOTOR inválido: {motor!r} (use um de {MOTORES})")


def criar_pool(url: str, max_size: int = 4):
    from pgvector.psycopg import register_vector
    from psycopg_pool import ConnectionPool

    return ConnectionPool(
        url, min_size=1, max_size=max_size, open=True,
        # prepare_threshold None: o pooler do Neon (PgBouncer em modo transação) não guarda comandos preparados
        kwargs={"autocommit": True, "prepare_threshold": None},
        configure=register_vector,
        # Testa a conexão antes de entregá-la e abre outra se ela tiver caído. O Neon grátis suspende o banco
        # depois de 5 min parado e fecha as conexões; sem isto, a primeira requisição depois da pausa pegava a
        # conexão morta e devolvia 503 (visto no MCP da demo em 22/12/2026). Custa uma ida e volta ao banco.
        check=ConnectionPool.check_connection)


def servicos_do_ambiente() -> Servicos:
    from rag.embeddings import Embedder
    from rag.llm import ClienteGroq

    pool = criar_pool(os.environ["DATABASE_URL"])
    embedder = Embedder("int8")
    embedder.pergunta("aquecimento")  # a primeira inferência do ONNX é mais lenta; paga no início
    fontes = FontesPool(pool, embedder)
    agente = criar_agente(os.environ.get("AGENTE_MOTOR") or "manual", fontes, ClienteGroq(max_espera=MAX_ESPERA_GROQ),
                          pool)
    limites = Limites(_inteiro("LIMITE_POR_MINUTO", 5), _inteiro("LIMITE_POR_DIA", 30),
                      _inteiro("LIMITE_TOTAL_POR_DIA", 50))
    from mcp_ufg.ferramentas import AcervoPool
    from mcp_ufg.http import RegistroMCP

    return Servicos(agente, Registro(pool), os.environ["SAL_CLIENTE"], limites,
                    os.environ.get("CONFIAR_PROXY") == "1", pool.close, AcervoPool(fontes, pool), RegistroMCP(pool))
