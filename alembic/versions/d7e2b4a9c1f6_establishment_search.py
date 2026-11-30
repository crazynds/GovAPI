"""tabela de busca textual por estabelecimento (a "big string")

Revision ID: d7e2b4a9c1f6
Revises: c9f3a6e1d5b7
Create Date: 2026-11-30

Cria `establishment_search`: uma linha por estabelecimento com um `tsvector`
(razao social + nome fantasia + descricao dos CNAEs principal e secundarios) e
as copias dos flags que a busca filtra. A tabela nasce VAZIA: quem a preenche e
`build-search-index` (ou o fim do `import`), que a reconstroi do zero e troca
num RENAME atomico, igual `establishments`.

`f_unaccent` existe porque `unaccent()` e STABLE e nao pode ser usada na
expressao de um indice/coluna gerada; o wrapper IMMUTABLE e o padrao.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd7e2b4a9c1f6'
down_revision: Union[str, None] = 'c9f3a6e1d5b7'
branch_labels: Union[Sequence[str], None] = None
depends_on: Union[Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS unaccent")
    op.execute("""
        CREATE OR REPLACE FUNCTION f_unaccent(text) RETURNS text
        LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT
        AS $$ SELECT public.unaccent('public.unaccent', $1) $$
    """)
    op.execute("""
        CREATE TABLE establishment_search (
            cnpj bigint NOT NULL,
            municipality_id integer,
            has_cellphone boolean NOT NULL,
            has_email boolean NOT NULL,
            is_mei boolean NOT NULL,
            is_simples boolean NOT NULL,
            is_headquarters boolean NOT NULL,
            doc tsvector NOT NULL
        )
    """)
    op.execute(
        "CREATE INDEX ix_establishment_search_municipality_cnpj "
        "ON establishment_search (municipality_id, cnpj)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS establishment_search")
    op.execute("DROP FUNCTION IF EXISTS f_unaccent(text)")
