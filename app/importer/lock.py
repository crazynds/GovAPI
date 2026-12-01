"""Trava de execucao unica dos imports.

Dois `import-all` (ou um `import-all` e um `import-cnpj`) ao mesmo tempo
escrevem nas MESMAS tabelas de staging e disputam o mesmo disco. Visto na
pratica: o segundo processo refez merges de dezenas de milhoes de linhas ja
feitas pelo primeiro e, quando o primeiro trocou `partners_new` por `partners`,
o segundo caiu com `relation "partners_new" does not exist` -- alem de gravar
`failed` em `import_runs` por cima do andamento do primeiro.

A trava e um advisory lock de SESSAO do Postgres, numa conexao dedicada que fica
aberta ate o processo terminar. Nao ha o que esquecer de liberar: se o processo
morrer (Ctrl-C, kill, queda de rede), a conexao fecha e o Postgres solta a trava
sozinho, entao nunca sobra uma trava "presa" que exija limpeza manual.
"""
from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.db import engine

# Chave fixa e arbitraria; so precisa ser a mesma em todos os processos.
IMPORT_LOCK_KEY = 7_340_001

_connection: Connection | None = None


def acquire_import_lock() -> None:
    """Garante que este e o unico import rodando. Idempotente no mesmo processo.

    Levanta RuntimeError, sem esperar, se outro processo ja detem a trava.
    """
    global _connection
    if _connection is not None:
        return

    connection = engine.connect()
    acquired = connection.execute(
        text("SELECT pg_try_advisory_lock(:key)"), {"key": IMPORT_LOCK_KEY}
    ).scalar()
    # Termina a transacao aberta pelo SELECT: a trava e da SESSAO e continua
    # valendo, mas a conexao nao fica "idle in transaction" o import inteiro.
    connection.commit()

    if not acquired:
        connection.close()
        raise RuntimeError(
            "Já existe um import em andamento (outro `import-all`/`import-cnpj` segura a "
            "trava). Rodar dois ao mesmo tempo repete trabalho, disputa o disco e quebra o "
            "swap das tabelas. Espere o outro terminar ou pare-o antes."
        )

    _connection = connection
