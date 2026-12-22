"""O pool da API sobrevive a uma conexão derrubada pelo servidor, como quando o Neon suspende o banco.

Rodar: RODAR_INTEGRACAO=1 pytest tests/test_pool_banco.py (precisa do Postgres e de scripts/preparar_banco.py;
não precisa da ingestão). O admin derruba a conexão do app com pg_terminate_backend.
"""
import os

import pytest

pytestmark = [
    pytest.mark.integracao,
    pytest.mark.skipif(os.environ.get("RODAR_INTEGRACAO") != "1", reason="defina RODAR_INTEGRACAO=1"),
]


def test_pool_da_api_troca_a_conexao_derrubada_pelo_servidor():
    from dotenv import load_dotenv

    from api.servicos import criar_pool
    from rag.banco import conectar
    from rag.registro import Registro

    load_dotenv()
    admin = conectar(admin=True)
    pool = criar_pool(os.environ["DATABASE_URL"], max_size=1)  # uma conexão só: a derrubada é a que volta
    try:
        with pool.connection() as conexao:
            pid = conexao.execute("SELECT pg_backend_pid()").fetchone()[0]
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        # Sem o check do pool, esta chamada recebe a conexão morta, banco_ok() devolve False e a API, 503.
        assert Registro(pool).banco_ok()
        with pool.connection() as conexao:
            assert conexao.execute("SELECT pg_backend_pid()").fetchone()[0] != pid
    finally:
        pool.close()
        admin.close()
