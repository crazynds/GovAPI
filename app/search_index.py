"""Monta `establishment_search`, a "big string" indexada de cada empresa.

Cada linha carrega um `tsvector` com razao social, nome fantasia e a descricao
de TODOS os CNAEs da empresa (principal e secundarios). Assim "clinica
odontologica" casa tanto uma empresa chamada "Clinica Sorriso" (pelo CNAE de
atividade odontologica) quanto uma "Odontologia Silva" (pelo nome), sem o
cliente precisar saber codigo de CNAE nenhum.

Custo de montar e pago UMA vez por import. A leitura nao usa GIN: o indice
`(municipality_id, cnpj)` entrega as empresas de uma cidade em ordem de cnpj e
a rota `/establishments/scan` avalia o `@@` em fluxo (ver o router). Um GIN
sobre dezenas de milhoes de documentos custaria dezenas de GB e horas a cada
import, e so ajudaria o caso que o scan ja cobre.

A tabela e gravada FISICAMENTE ordenada por (municipality_id, cnpj): as linhas
de uma cidade ficam em paginas vizinhas, entao o scan le em sequencia. Sem isso
elas ficariam espalhadas pelo arquivo e cada bloco viraria milhares de leituras
aleatorias.

COMO O BUILD EVITA LEITURA ALEATORIA. `establishments` e `establishment_cnaes`
NAO estao em ordem de cnpj no disco (correlacao ~0,004 e ~0,17), entao buscar os
CNAEs de cada empresa por indice (um LATERAL por linha) vira ~74M leituras
aleatorias: medido em producao, 350 KB/s e mais de 7 horas sem terminar. Aqui os
CNAEs sao agregados por cnpj numa passada sequencial e juntados por HASH, e os
planos de indice e de nested loop ficam desligados na sessao para o planner nao
voltar ao caso lento.

SCRATCH. Com `scratch_tablespace` (um tablespace em disco rapido) os arquivos
temporarios do hash/sort e a tabela em construcao ficam la; no fim a tabela e o
indice voltam para o tablespace padrao, entao nada permanente depende do disco
de trabalho.
"""
import logging
import re
import time

from sqlalchemy import text

from app.db import engine

logger = logging.getLogger(__name__)

# Configuracao de texto do Postgres: stemming em portugues faz "odontologica"
# e "odontologia" cairem no mesmo radical.
TS_CONFIG = "portuguese"

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


def build_search_table(scratch_tablespace: str | None = None) -> None:
    """Reconstroi `establishment_search_new` e troca por `establishment_search`.

    So le `establishments`, `establishment_cnaes` e `cnaes`: roda sozinho, sem
    staging, entao da pra executar a qualquer momento (`build-search-index`) e
    nao exige reimportar a base da Receita.

    Usa uma conexao propria em AUTOCOMMIT: os `SET` da sessao (memoria, planos,
    tablespace de temporarios) precisam sobreviver aos comandos seguintes, e com
    uma sessao do ORM cada commit devolve a conexao ao pool.
    """
    if scratch_tablespace is not None and not _IDENTIFIER.match(scratch_tablespace):
        raise ValueError(f"Nome de tablespace invalido: {scratch_tablespace!r}")

    t0 = time.monotonic()
    where = f' TABLESPACE "{scratch_tablespace}"' if scratch_tablespace else ""

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:

        def run(sql: str) -> None:
            conn.execute(text(sql))

        run("SET maintenance_work_mem = '2GB'")
        run("SET work_mem = '1GB'")
        # Gather no SELECT: o to_tsvector de 74M linhas e CPU, e o disco de
        # trabalho agora aguenta leitura em paralelo.
        run("SET max_parallel_workers_per_gather = 3")
        # Nada de acesso por indice nem nested loop neste build: sao os planos
        # que viram milhoes de leituras aleatorias (ver o docstring do modulo).
        run("SET enable_nestloop = off")
        run("SET enable_indexscan = off")
        run("SET enable_indexonlyscan = off")
        if scratch_tablespace:
            run(f'SET temp_tablespaces = "{scratch_tablespace}"')

        # Sobras de uma tentativa anterior (inclusive o estagio da versao antiga).
        run("DROP TABLE IF EXISTS establishment_search_stage")
        run("DROP TABLE IF EXISTS establishment_search_new")
        run(f"""
            CREATE UNLOGGED TABLE establishment_search_new (
                cnpj bigint NOT NULL,
                municipality_id integer,
                has_cellphone boolean NOT NULL,
                has_email boolean NOT NULL,
                is_mei boolean NOT NULL,
                is_simples boolean NOT NULL,
                is_headquarters boolean NOT NULL,
                doc tsvector NOT NULL
            ){where}
        """)
        run("ALTER TABLE establishment_search_new SET (fillfactor = 100)")

        # As descricoes dos CNAEs sao ~1.3k linhas: viram um mapa {int -> texto}
        # que cabe num hash, em vez de um join por texto contra 200M+ linhas.
        run("DROP TABLE IF EXISTS cnae_search_text")
        run("""
            CREATE TEMP TABLE cnae_search_text AS
            SELECT code::integer AS cnae, description
            FROM cnaes
            WHERE code ~ '^[0-9]+$'
        """)
        run("CREATE UNIQUE INDEX ON cnae_search_text (cnae)")
        run("ANALYZE cnae_search_text")

        # UMA passada: agrega os CNAEs por empresa (leitura sequencial), junta
        # com `establishments` por hash e ja grava ordenado por (cidade, cnpj).
        run(f"""
            INSERT INTO establishment_search_new
                (cnpj, municipality_id, has_cellphone, has_email, is_mei, is_simples,
                 is_headquarters, doc)
            SELECT
                e.cnpj,
                e.municipality_id,
                e.cellphone IS NOT NULL,
                e.email IS NOT NULL,
                e.is_mei,
                e.is_simples,
                e.is_headquarters,
                to_tsvector('{TS_CONFIG}', f_unaccent(
                    coalesce(e.company_name, '') || ' ' ||
                    coalesce(e.trade_name, '') || ' ' ||
                    coalesce(c.descriptions, '')
                ))
            FROM establishments e
            LEFT JOIN (
                SELECT ec.cnpj, string_agg(t.description, ' ') AS descriptions
                FROM establishment_cnaes ec
                JOIN cnae_search_text t ON t.cnae = ec.cnae
                GROUP BY ec.cnpj
            ) c ON c.cnpj = e.cnpj
            ORDER BY e.municipality_id, e.cnpj
        """)
        logger.info("establishment_search_new carregada e ordenada em %.1fs", time.monotonic() - t0)

        run(
            "CREATE INDEX ix_establishment_search_new_municipality_cnpj "
            f"ON establishment_search_new (municipality_id, cnpj){where}"
        )
        logger.info("indice criado em %.1fs", time.monotonic() - t0)

        if scratch_tablespace:
            # Ainda UNLOGGED: a copia para o tablespace padrao nao passa pelo WAL.
            run("ALTER TABLE establishment_search_new SET TABLESPACE pg_default")
            run("ALTER INDEX ix_establishment_search_new_municipality_cnpj SET TABLESPACE pg_default")
            logger.info("tabela e indice movidos para o tablespace padrao em %.1fs", time.monotonic() - t0)

        run("ALTER TABLE establishment_search_new SET LOGGED")

        run("BEGIN")
        run("ALTER TABLE IF EXISTS establishment_search RENAME TO establishment_search_old")
        run("ALTER TABLE establishment_search_new RENAME TO establishment_search")
        run("DROP TABLE IF EXISTS establishment_search_old")
        run(
            "ALTER INDEX IF EXISTS ix_establishment_search_new_municipality_cnpj "
            "RENAME TO ix_establishment_search_municipality_cnpj"
        )
        run("COMMIT")

        run("ANALYZE establishment_search")

    logger.info("establishment_search pronta em %.1fs", time.monotonic() - t0)
