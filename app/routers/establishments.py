"""Busca de estabelecimentos.

O banco guarda tudo em tipo numerico compacto (CNPJ em base 36, CNAE/UF/porte
como inteiro, telefone sem o +55 -- ver app/models.py). A traducao pros
formatos publicos acontece toda aqui: `_serialize` na saida. O contrato da API
e o mesmo de quando as colunas eram texto.

A busca e `/scan` (texto livre sobre `establishment_search`); `/by-cnpj` e a
consulta direta por CNPJ.
"""

import json
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import ceps as ceps_codec
from app import cnpj as cnpj_codec
from app.db import ApiSessionLocal, get_db
from app.models import (
    Cnae,
    Establishment,
    EstablishmentCnae,
    RegistrationStatusReason,
    LegalNature,
)
from app.regions import uf_name
from app.schemas import (
    AddressOut,
    EstablishmentOut,
)

router = APIRouter(prefix="/establishments", tags=["establishments"])

# Codigos oficiais de porte (Receita) -- ver layout do arquivo Empresas.
# Chaveadas pelo codigo numerico (como fica no banco); a API continua
# devolvendo/aceitando a forma "00"/"01"/... de dois digitos.
COMPANY_SIZE_LABELS = {
    0: "Não informado",
    1: "Micro company",
    3: "Empresa de pequeno porte",
    5: "Demais (médio/grande porte)",
}

# Codigos oficiais de situacao cadastral (Receita) -- ver layout do arquivo
# Estabelecimentos. Aceito tanto o codigo quanto o label como filtro.
STATUS_LABELS = {
    1: "nula",
    2: "ativa",
    3: "suspensa",
    4: "inapta",
    8: "baixada",
}


def _code(value: int | None, width: int = 2) -> str | None:
    """Codigo numerico -> a string com zero a esquerda que a API sempre expos."""
    return f"{value:0{width}d}" if value is not None else None


# Largura do `code` nas tabelas de referencia, que continuam em texto (sao de
# alguns milhares de linhas -- compactar nao pagaria, e o `code` e a interface
# publica). Precisamos dela pra reconstruir a string a partir do inteiro
# guardado em establishments e casar no indice, em vez de castar a coluna (o
# que descartaria o indice).
CODE_WIDTHS = {"cnae": 7, "legal_nature": 4, "reason": 2}


def _ceps_from_correios(db: Session, wanted: set[int]) -> dict[int, dict]:
    """Endereço dos Correios pelos CEPs da página atual, numa query só."""
    wanted = {c for c in wanted if c}
    if not wanted:
        return {}

    rows = db.execute(
        text(
            "SELECT cep, street, district, municipality, uf "
            "FROM postal_codes WHERE cep = ANY(:ceps)"
        ),
        {"ceps": list(wanted)},
    ).mappings().all()
    return {row["cep"]: dict(row) for row in rows}


def _address(e: Establishment, correios: dict[int, dict]) -> AddressOut:
    """Monta o endereço a partir de um dos dois caminhos possíveis.

    Ou o estabelecimento está vinculado a um CEP -- e aí o endereço vem das
    colunas mais o join com os Correios -- ou não está, e aí o registro bruto da
    Receita está inteiro em `address`. Ver _build_final_table.
    """
    if e.address:
        # Sem vínculo de CEP: CEP ausente, digitado errado ou fora da base dos
        # Correios. Município/UF ainda saem do código da Receita, que é
        # independente do CEP.
        raw = e.address
        return AddressOut(
            cep=raw.get("cep"),
            street=raw.get("street"),
            number=raw.get("number"),
            complement=raw.get("complement"),
            district=raw.get("district"),
            municipality=e.municipality.name if e.municipality else None,
            uf=uf_name(e.uf),
            source="receita",
        )

    cep_row = correios.get(e.cep) if e.cep else None
    return AddressOut(
        cep=ceps_codec.to_str(e.cep),
        # street/district só estão gravados quando o CEP não os resolve (CEP de
        # localidade); nos outros casos vêm do join, sem duplicar em ~63M linhas.
        street=e.street or (cep_row or {}).get("street"),
        number=e.address_number,
        complement=e.address_complement,
        district=e.district or (cep_row or {}).get("district"),
        municipality=(cep_row or {}).get("municipality") or (e.municipality.name if e.municipality else None),
        uf=(cep_row or {}).get("uf") or uf_name(e.uf),
        source="correios" if cep_row and not e.street else ("receita" if e.street or e.district else None),
    )


def _code_descriptions(db: Session, model, codes: set[int], width: int) -> dict[int, str]:
    """{codigo numerico: descricao} pras tabelas de referencia."""
    wanted = {c for c in codes if c is not None}
    if not wanted:
        return {}
    as_text = {f"{c:0{width}d}": c for c in wanted}
    rows = db.query(model.code, model.description).filter(model.code.in_(as_text)).all()
    return {as_text[code]: description for code, description in rows if code in as_text}


def _secondary_cnaes(db: Session, items: list[Establishment]) -> dict[int, list[int]]:
    """Os CNAEs secundarios das empresas da pagina, numa query so.

    Era uma coluna `integer[]` em `establishments`; virou linha em
    `establishment_cnaes` pra busca poder indexar (ver models.EstablishmentCnae).
    A leitura ficou uma query a mais por pagina, resolvida pelo prefixo `cnpj`
    da PK da tabela N:N sobre as ~25 empresas da resposta.

    "Secundario" e deduzido comparando com `establishments.main_cnae`, e nao lido
    de uma coluna `is_main`: a tabela N:N tem uma linha por CNAE DISTINTO da
    empresa (a PK garante), entao "todos menos o principal" e exatamente o que
    a coluna dizia -- sem guardar um booleano em dezenas de milhoes de linhas.
    """
    if not items:
        return {}

    main_by_cnpj = {e.cnpj: e.main_cnae for e in items}
    rows = (
        db.query(EstablishmentCnae.cnpj, EstablishmentCnae.cnae)
        .filter(EstablishmentCnae.cnpj.in_(main_by_cnpj))
        .all()
    )
    grouped: dict[int, list[int]] = {}
    for cnpj, cnae in rows:
        if cnae == main_by_cnpj.get(cnpj):
            continue
        grouped.setdefault(cnpj, []).append(cnae)
    # Ordem estavel na resposta: a tabela nao garante nenhuma, e o array antigo
    # saia na ordem do arquivo da Receita.
    for codes in grouped.values():
        codes.sort()
    return grouped


def _serialize(
    e: Establishment,
    secondary: list[int] | None = None,
    cnae_map: dict[int, str] | None = None,
    legal_nature_map: dict[int, str] | None = None,
    reason_map: dict[int, str] | None = None,
    correios: dict[int, dict] | None = None,
) -> EstablishmentOut:
    cnae_map = cnae_map or {}
    legal_nature_map = legal_nature_map or {}
    reason_map = reason_map or {}
    secondary = secondary or []
    cnae_width = CODE_WIDTHS["cnae"]

    return EstablishmentOut(
        # 14 posicoes sem pontuacao -- o DV e recalculado do corpo (nao e
        # guardado). Mesmo formato de quando a coluna era varchar(14).
        cnpj=cnpj_codec.full(e.cnpj),
        company_name=e.company_name,
        trade_name=e.trade_name,
        is_headquarters=e.is_headquarters,
        is_mei=e.is_mei,
        is_simples=e.is_simples,
        company_size=_code(e.company_size),
        company_size_label=COMPANY_SIZE_LABELS.get(e.company_size),
        legal_nature_code=_code(e.legal_nature, CODE_WIDTHS["legal_nature"]),
        legal_nature_description=legal_nature_map.get(e.legal_nature),
        main_cnae_code=_code(e.main_cnae, cnae_width),
        main_cnae_description=cnae_map.get(e.main_cnae),
        secondary_cnae_codes=[f"{c:0{cnae_width}d}" for c in secondary],
        secondary_cnae_descriptions=[cnae_map[c] for c in secondary if c in cnae_map],
        municipality_name=e.municipality.name if e.municipality else None,
        uf=uf_name(e.uf),
        email=e.email,
        phone=_e164(e.phone),
        cellphone=_e164(e.cellphone),
        cellphone_confidence=e.cellphone_confidence,
        opened_at=e.opened_at,
        registration_status=_code(e.registration_status),
        registration_status_label=STATUS_LABELS.get(e.registration_status),
        registration_status_reason_code=_code(e.registration_status_reason, CODE_WIDTHS["reason"]),
        registration_status_reason_description=reason_map.get(e.registration_status_reason),
        address=_address(e, correios or {}),
    )


def _e164(national: int | None) -> str | None:
    """O banco guarda so DDD+numero; o +55 e constante (base so tem Brasil)."""
    return f"+55{national}" if national else None


def _serialize_many(db: Session, items: list[Establishment]) -> list[EstablishmentOut]:
    secondary = _secondary_cnaes(db, items)

    cnae_codes: set[int] = set()
    legal_nature_codes: set[int] = set()
    reason_codes: set[int] = set()
    for e in items:
        if e.main_cnae is not None:
            cnae_codes.add(e.main_cnae)
        cnae_codes.update(secondary.get(e.cnpj, ()))
        if e.legal_nature is not None:
            legal_nature_codes.add(e.legal_nature)
        if e.registration_status_reason is not None:
            reason_codes.add(e.registration_status_reason)

    cnae_map = _code_descriptions(db, Cnae, cnae_codes, CODE_WIDTHS["cnae"])
    legal_nature_map = _code_descriptions(db, LegalNature, legal_nature_codes, CODE_WIDTHS["legal_nature"])
    reason_map = _code_descriptions(db, RegistrationStatusReason, reason_codes, CODE_WIDTHS["reason"])
    correios = _ceps_from_correios(db, {e.cep for e in items if e.cep})
    return [
        _serialize(e, secondary.get(e.cnpj), cnae_map, legal_nature_map, reason_map, correios)
        for e in items
    ]


# A cada SCAN_BLOCK linhas examinadas a varredura emite um checkpoint (o ultimo
# cnpj examinado), que e tambem o cursor para reabrir a chamada se ela cair.
SCAN_BLOCK = 20_000

# Os resultados saem em lotes: assim que juntam SCAN_FLUSH_HITS, ou passa
# SCAN_FLUSH_SECONDS desde o primeiro do lote, ou chega um checkpoint. Lote e nao
# linha a linha porque serializar uma empresa custa 3 consultas auxiliares
# (CNAEs secundarios, descricoes, enderecos), que em lote saem uma vez so.
SCAN_FLUSH_HITS = 25
SCAN_FLUSH_SECONDS = 1.0

# Linhas por FETCH do cursor. O `statement_timeout` vale POR FETCH, e um FETCH
# so volta quando junta esse tanto de linhas emitidas (resultado ou checkpoint):
# pequeno para nenhum FETCH esperar muitos blocos.
SCAN_FETCH_SIZE = 10

# Uma unica consulta por cidade, lida por cursor do lado do servidor. O indice
# (municipality_id, cnpj) entrega as linhas ja em ordem de cnpj, entao o
# row_number() e o filtro rodam em fluxo: o primeiro resultado sai antes de a
# cidade terminar de ser lida. So saem as linhas que casam e uma a cada
# SCAN_BLOCK (o checkpoint). O ORDER BY de fora so garante a ordem, sem sort
# extra (a janela ja entrega ordenado).
SCAN_SQL = """
WITH q AS MATERIALIZED (
    SELECT CASE WHEN %(q)s = '' THEN NULL
                ELSE websearch_to_tsquery('portuguese', f_unaccent(%(q)s)) END AS tsq
)
SELECT t.cnpj, t.hit, t.rn FROM (
    SELECT s.cnpj,
           (q.tsq IS NULL OR s.doc @@ q.tsq)
             AND (NOT %(cell)s OR s.has_cellphone)
             AND (NOT %(mail)s OR s.has_email)
             AND (%(mei)s IS NULL OR s.is_mei = %(mei)s)
             AND (%(simples)s IS NULL OR s.is_simples = %(simples)s)
             AND (%(hq)s IS NULL OR s.is_headquarters = %(hq)s) AS hit,
           row_number() OVER (ORDER BY s.cnpj) AS rn
    FROM establishment_search s CROSS JOIN q
    WHERE s.municipality_id = %(place)s AND s.cnpj > %(after)s
) t
WHERE t.hit OR t.rn %% %(block)s = 0
ORDER BY t.cnpj
"""


def _scan_place(db: Session, municipality_code: str) -> int:
    """`municipalities.id` da cidade (codigo IBGE de 7 digitos)."""
    digits = "".join(c for c in municipality_code if c.isdigit())
    if not digits:
        raise HTTPException(422, f"Código IBGE de município inválido: {municipality_code!r}")

    place = db.execute(
        text("SELECT id FROM municipalities WHERE ibge_code = :v"), {"v": int(digits)}
    ).scalar()
    if place is None:
        raise HTTPException(404, f"Município não encontrado: {municipality_code!r}")
    return place


def _parse_scan_cursor(cursor: str | None) -> int:
    """O cursor e o ultimo `cnpj` examinado na cidade."""
    if not cursor:
        return 0
    try:
        return int(cursor)
    except ValueError as exc:
        raise HTTPException(422, "Cursor inválido.") from exc


def _ndjson(event: dict) -> str:
    return json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"


def _hits_event(db: Session, cnpjs: list[int]) -> dict:
    by_cnpj = {e.cnpj: e for e in db.query(Establishment).filter(Establishment.cnpj.in_(cnpjs)).all()}
    rows = [by_cnpj[c] for c in cnpjs if c in by_cnpj]
    return {
        "type": "hits",
        "data": [item.model_dump(mode="json") for item in _serialize_many(db, rows)],
        "cursor": str(cnpjs[-1]),
    }


def _scan_events(place: int, after: int, limit: int, params: dict):
    """Gera as linhas NDJSON da varredura de uma cidade.

    A sessao e propria do gerador: o `get_db` da rota fecharia antes de a
    resposta em fluxo terminar de ser lida.
    """
    db = ApiSessionLocal()
    try:
        cur = db.connection().connection.cursor(name="establishment_scan")
        cur.itersize = SCAN_FETCH_SIZE
        cur.execute(SCAN_SQL, {**params, "place": place, "after": after, "block": SCAN_BLOCK})

        buffer: list[int] = []
        buffered_at = 0.0
        cursor = after
        emitted = 0

        for cnpj, hit, rn in cur:
            if hit:
                if not buffer:
                    buffered_at = time.monotonic()
                buffer.append(cnpj)
                emitted += 1

            reached = emitted >= limit
            block_end = rn % SCAN_BLOCK == 0

            if buffer and (
                reached
                or block_end
                or len(buffer) >= SCAN_FLUSH_HITS
                or time.monotonic() - buffered_at >= SCAN_FLUSH_SECONDS
            ):
                yield _ndjson(_hits_event(db, buffer))
                cursor = buffer[-1]
                buffer = []

            if reached:
                # O cursor para no ultimo resultado devolvido: nada depois
                # dele foi entregue, entao reabrir daqui nao perde linha.
                yield _ndjson({"type": "done", "cursor": str(cursor), "exhausted": False})
                return

            if block_end:
                cursor = cnpj
                yield _ndjson({"type": "checkpoint", "cursor": str(cnpj), "examined": SCAN_BLOCK})

        if buffer:
            yield _ndjson(_hits_event(db, buffer))
        yield _ndjson({"type": "done", "cursor": None, "exhausted": True})
    finally:
        db.close()


@router.get("/scan")
def scan(
    q: str | None = Query(
        None,
        description="Texto livre: casa razão social, nome fantasia e a descrição dos CNAEs da "
                    "empresa (ex: `clinica odontologica`). Todas as palavras precisam aparecer.",
    ),
    municipality_code: str = Query(
        ...,
        description="Código IBGE da cidade (7 dígitos). Obrigatório e único: a varredura é de UMA "
                    "cidade por chamada. Para um estado, o cliente percorre as cidades.",
    ),
    is_mei: bool | None = Query(None),
    is_simples: bool | None = Query(None),
    is_headquarters: bool | None = Query(None),
    only_with_cellphone: bool = Query(True),
    only_with_email: bool = Query(False),
    cursor: str | None = Query(None, description="Último `cursor` recebido; reabre a varredura dali."),
    limit: int = Query(50, ge=1, le=1000, description="Máximo de empresas nesta chamada."),
):
    """Varredura de UMA cidade, em fluxo NDJSON (`application/x-ndjson`).

    Cada linha e um evento:

    - `{"type":"hits","data":[...],"cursor":"<cnpj>"}`: empresas que casaram,
      assim que o banco as acha (em lotes pequenos).
    - `{"type":"checkpoint","cursor":"<cnpj>","examined":20000}`: um bloco
      inteiro de 20.000 linhas examinado; `cursor` e o ultimo cnpj dele.
    - `{"type":"done","cursor":"<cnpj>"|null,"exhausted":bool}`: fim. `exhausted`
      e true quando a cidade acabou; senao a chamada parou no `limit`.

    O `cursor` do ultimo evento recebido reabre a varredura de onde parou
    (`?cursor=`), entao uma conexao que caia no meio nao perde nem repete
    trabalho alem do ultimo bloco. Um stream que termina sem `done` caiu.
    """
    with ApiSessionLocal() as db:
        place = _scan_place(db, municipality_code)
    after = _parse_scan_cursor(cursor)

    params = {
        "q": (q or "").strip(),
        "cell": only_with_cellphone,
        "mail": only_with_email,
        "mei": is_mei,
        "simples": is_simples,
        "hq": is_headquarters,
    }
    return StreamingResponse(
        _scan_events(place, after, limit, params), media_type="application/x-ndjson"
    )


@router.get("/by-cnpj", response_model=list[EstablishmentOut])
def by_cnpjs(
    cnpjs: list[str] = Query(...),
    only_with_cellphone: bool = Query(False),
    db: Session = Depends(get_db),
):
    # Aceita com ou sem pontuação, completo (14) ou só a raiz (8). Antes a
    # comparação era direta contra a coluna de texto, então só a forma crua de
    # 14 posições casava -- e um CNPJ pontuado devolvia lista vazia sem erro.
    try:
        values = [cnpj_codec.parse(raw) for raw in cnpjs]
    except ValueError as exc:
        raise HTTPException(422, f"CNPJ inválido: {exc}") from exc

    query = db.query(Establishment).filter(Establishment.cnpj.in_(values))
    if only_with_cellphone:
        query = query.filter(Establishment.cellphone.isnot(None))
    return _serialize_many(db, query.all())


