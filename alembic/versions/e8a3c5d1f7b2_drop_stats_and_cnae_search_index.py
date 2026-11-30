"""remove o /stats, seus agregados e o indice de busca antigo

Revision ID: e8a3c5d1f7b2
Revises: d7e2b4a9c1f6
Create Date: 2026-11-30

A busca passou a entrar por `establishment_search` (texto livre, varrida
cidade por cidade em `/establishments/scan`). Ficaram sem leitor:

- `ix_establishment_cnaes_municipality_cnae_cnpj`: o indice mais caro do import
  (uma linha por CNAE de cada empresa). `establishment_cnaes` so e lida pela PK
  (cnpj, cnae), para os CNAEs secundarios de uma pagina de resultado.
- `establishments_stats` e `establishments_cnae_stats`: agregados do /stats, que
  deixou de existir. Cada um custava uma varredura completa por import.
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'e8a3c5d1f7b2'
down_revision: Union[str, None] = 'd7e2b4a9c1f6'
branch_labels: Union[Sequence[str], None] = None
depends_on: Union[Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_establishment_cnaes_municipality_cnae_cnpj")
    op.execute("DROP TABLE IF EXISTS establishments_stats")
    op.execute("DROP TABLE IF EXISTS establishments_cnae_stats")


def downgrade() -> None:
    # Os agregados e o indice eram reconstruidos inteiros pelo import; recriar
    # vazio aqui so daria a falsa impressao de que existem. Rode um import.
    pass
