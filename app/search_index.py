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
elas ficariam espalhadas pelo arquivo (na ordem de `establishments`) e cada
bloco viraria milhares de leituras aleatorias no HD.
"""
import logging
import time

from sqlalchemy import text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Configuracao de texto do Postgres: stemming em portugues faz "odontologica"
# e "odontologia" cairem no mesmo radical.
TS_CONFIG = "portuguese"


def build_search_table(db: Session) -> None:
    """Reconstroi `establishment_search_new` e troca por `establishment_search`.

    So le `establishments`, `establishment_cnaes` e `cnaes`: roda sozinho, sem
    staging, entao da pra executar a qualquer momento (`build-search-index`) e
    nao exige reimportar a base da Receita.
    """
    t0 = time.monotonic()
    db.execute(text("SET maintenance_work_mem = '1GB'"))
    db.execute(text("SET work_mem = '256MB'"))
    db.execute(text("DROP TABLE IF EXISTS establishment_search_new"))
    db.execute(text("""
        CREATE UNLOGGED TABLE establishment_search_new (
            cnpj bigint NOT NULL,
            municipality_id integer,
            has_cellphone boolean NOT NULL,
            has_email boolean NOT NULL,
            is_mei boolean NOT NULL,
            is_simples boolean NOT NULL,
            is_headquarters boolean NOT NULL,
            doc tsvector NOT NULL
        )
    """))
    db.execute(text("ALTER TABLE establishment_search_new SET (fillfactor = 100)"))
    # Estagio: recebe as linhas na ordem de `cnpj`, a mesma em que
    # `establishments` e `establishment_cnaes` sao lidas (PK), entao o LATERAL
    # abaixo anda quase em sequencia. Ordenar ja aqui por cidade quebraria isso
    # e viraria dezenas de milhoes de leituras aleatorias no HD.
    db.execute(text("DROP TABLE IF EXISTS establishment_search_stage"))
    db.execute(text("CREATE UNLOGGED TABLE establishment_search_stage (LIKE establishment_search_new)"))
    db.commit()

    # As descricoes dos CNAEs sao ~1.3k linhas: viram um mapa {int -> texto}
    # que cabe num hash, em vez de um join por texto contra 70M+ linhas.
    db.execute(text("DROP TABLE IF EXISTS cnae_search_text"))
    db.execute(text("""
        CREATE TEMP TABLE cnae_search_text AS
        SELECT code::integer AS cnae, description
        FROM cnaes
        WHERE code ~ '^[0-9]+$'
    """))
    db.execute(text("CREATE UNIQUE INDEX ON cnae_search_text (cnae)"))
    db.execute(text("ANALYZE cnae_search_text"))

    db.execute(text(f"""
        INSERT INTO establishment_search_stage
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
        LEFT JOIN LATERAL (
            SELECT string_agg(t.description, ' ') AS descriptions
            FROM establishment_cnaes ec
            JOIN cnae_search_text t ON t.cnae = ec.cnae
            WHERE ec.cnpj = e.cnpj
        ) c ON true
    """))
    db.commit()
    logger.info("establishment_search_stage carregada em %.1fs", time.monotonic() - t0)

    # Segunda passada: grava a tabela final ja ordenada por (cidade, cnpj). As
    # linhas de uma cidade ficam contiguas no arquivo, entao um bloco de 20.000
    # linhas do scan le paginas vizinhas (sequencial) em vez de espalhadas pelo
    # HD. O sort e externo (spill em disco, sequencial) e `work_mem` alto so
    # nesta sessao reduz o numero de passadas.
    db.execute(text("SET work_mem = '1GB'"))
    db.execute(text("""
        INSERT INTO establishment_search_new
        SELECT * FROM establishment_search_stage
        ORDER BY municipality_id, cnpj
    """))
    db.execute(text("DROP TABLE establishment_search_stage"))
    db.commit()
    logger.info("establishment_search_new ordenada em %.1fs", time.monotonic() - t0)

    db.execute(text(
        "CREATE INDEX ix_establishment_search_new_municipality_cnpj "
        "ON establishment_search_new (municipality_id, cnpj)"
    ))
    db.commit()
    db.execute(text("ALTER TABLE establishment_search_new SET LOGGED"))
    db.commit()

    db.execute(text("ALTER TABLE IF EXISTS establishment_search RENAME TO establishment_search_old"))
    db.execute(text("ALTER TABLE establishment_search_new RENAME TO establishment_search"))
    db.execute(text("DROP TABLE IF EXISTS establishment_search_old"))
    db.execute(text(
        "ALTER INDEX IF EXISTS ix_establishment_search_new_municipality_cnpj "
        "RENAME TO ix_establishment_search_municipality_cnpj"
    ))
    db.commit()

    db.execute(text("ANALYZE establishment_search"))
    db.commit()
    logger.info("establishment_search pronta em %.1fs", time.monotonic() - t0)
