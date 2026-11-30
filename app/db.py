from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

# Engine do import e do CLI: SEM teto de statement. O banco tem um
# `statement_timeout` padrao (ALTER DATABASE) que protege contra consulta
# infinita, e aqui a conexao o desliga -- um INSERT/CREATE INDEX de dezenas de
# milhoes de linhas leva horas de proposito.
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    connect_args={"options": "-c statement_timeout=0"},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


# Engine so da API: a conexao ja nasce com `statement_timeout` (e
# `idle_in_transaction_session_timeout`), entao nenhuma rota consegue deixar
# uma consulta rodando indefinidamente no Postgres depois que o cliente
# desistiu. O import e o CLI continuam em `engine`/`SessionLocal`, sem teto.
api_engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    connect_args={
        "options": (
            f"-c statement_timeout={settings.api_statement_timeout_ms} "
            f"-c idle_in_transaction_session_timeout={settings.api_idle_in_transaction_timeout_ms}"
        )
    },
)
ApiSessionLocal = sessionmaker(bind=api_engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = ApiSessionLocal()
    try:
        yield db
    finally:
        db.close()
