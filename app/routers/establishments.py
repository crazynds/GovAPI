"""Busca de estabelecimentos.

O banco guarda tudo em tipo numerico compacto (CNPJ em base 36, CNAE/UF/porte
como inteiro, telefone sem o +55 -- ver app/models.py). A traducao pros
formatos publicos acontece toda aqui: `_serialize` na saida. O contrato da API
e o mesmo de quando as colunas eram texto.

A busca e `/scan` (texto livre sobre `establishment_search`); `/by-cnpj` e a
consulta direta por CNPJ.
"""

import time

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import ceps as ceps_codec
from app import cnpj as cnpj_codec
from app.db import get_db
from app.models import (
    Cnae,
    Establishment,
    EstablishmentCnae,
    RegistrationStatusReason,
    LegalNature,
)
from app.regions import uf_code, uf_name
from app.schemas import (
    AddressOut,
    EstablishmentOut,
    EstablishmentScanPage,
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


# Linhas examinadas por consulta de varredura. Cada bloco e uma faixa do
# indice (municipality_id, cnpj) com o `@@` avaliado sobre um tsvector ja
# guardado: dezenas de ms, independente do tamanho da cidade.
SCAN_BLOCK = 20_000


def _scan_places(db: Session, ufs: list[str], municipality_codes: list[str]) -> list[int]:
    """`municipalities.id` do recorte, em ordem crescente (ordem da varredura)."""
    if (not ufs) == (not municipality_codes):
        raise HTTPException(
            422, "Informe `uf` (uma ou mais) OU `municipality_code` (um ou mais), nunca os dois nem nenhum."
        )

    if municipality_codes:
        ibge = []
        for raw in municipality_codes:
            digits = "".join(c for c in raw if c.isdigit())
            if not digits:
                raise HTTPException(422, f"Código IBGE de município inválido: {raw!r}")
            ibge.append(int(digits))
        rows = db.execute(
            text("SELECT id FROM municipalities WHERE ibge_code = ANY(:v) ORDER BY id"), {"v": ibge}
        )
    else:
        codes = []
        for uf in ufs:
            code = uf_code(uf)
            if code is None:
                raise HTTPException(422, f"UF desconhecida: {uf!r}")
            codes.append(code)
        rows = db.execute(
            text("SELECT id FROM municipalities WHERE uf = ANY(:v) ORDER BY id"), {"v": codes}
        )
    return [r[0] for r in rows]


def _parse_scan_cursor(cursor: str | None) -> tuple[int | None, int]:
    if not cursor:
        return None, 0
    try:
        place, cnpj = cursor.split(":")
        return int(place), int(cnpj)
    except ValueError as exc:
        raise HTTPException(422, "Cursor inválido.") from exc


@router.get("/scan", response_model=EstablishmentScanPage)
def scan(
    q: str | None = Query(
        None,
        description="Texto livre: casa razão social, nome fantasia e a descrição dos CNAEs da "
                    "empresa (ex: `clinica odontologica`). Todas as palavras precisam aparecer.",
    ),
    uf: list[str] | None = Query(None, description="Uma ou mais UFs. Exclusivo com `municipality_code`."),
    municipality_code: list[str] | None = Query(None, description="Códigos IBGE. Exclusivo com `uf`."),
    is_mei: bool | None = Query(None),
    is_simples: bool | None = Query(None),
    is_headquarters: bool | None = Query(None),
    only_with_cellphone: bool = Query(True),
    only_with_email: bool = Query(False),
    cursor: str | None = Query(None, description="`next_cursor` da resposta anterior."),
    limit: int = Query(50, ge=1, le=200, description="Máximo de empresas nesta resposta."),
    budget_ms: int = Query(
        3000, ge=100, le=285_000,
        description="Tempo máximo de varredura. A chamada volta antes se juntar `limit` empresas. "
                    "O teto fica abaixo dos 5 minutos de `APP_API_STATEMENT_TIMEOUT_MS`.",
    ),
    db: Session = Depends(get_db),
):
    """Varredura incremental e com tempo limitado.

    Em vez de montar o conjunto inteiro antes de devolver a primeira linha
    (o que estourava timeout em cidade grande), percorre as empresas dos
    municípios do recorte em ordem de `(municipality_id, cnpj)`, em blocos de
    `SCAN_BLOCK` linhas, aplicando os filtros linha a linha. Para quando juntar
    `limit` empresas ou esgotar `budget_ms`, e devolve `next_cursor` para
    continuar de onde parou. A resposta nunca depende do tamanho do recorte.
    """
    places = _scan_places(db, uf or [], municipality_code or [])
    place_id, after = _parse_scan_cursor(cursor)

    index = 0
    if place_id is not None:
        # Se o municipio do cursor saiu do recorte (base reconstruida),
        # recomeca do primeiro seguinte.
        index = next((i for i, p in enumerate(places) if p >= place_id), len(places))
        if index < len(places) and places[index] != place_id:
            after = 0

    text_query = (q or "").strip()

    deadline = time.monotonic() + budget_ms / 1000
    found: list[int] = []
    examined = 0

    while index < len(places) and len(found) < limit:
        block = db.execute(
            text(
                """
                WITH chunk AS MATERIALIZED (
                    SELECT s.* FROM establishment_search s
                    WHERE s.municipality_id = :place AND s.cnpj > :after
                    ORDER BY s.cnpj LIMIT :block
                ), q AS (
                    SELECT CASE WHEN :q = '' THEN NULL
                                ELSE websearch_to_tsquery('portuguese', f_unaccent(:q)) END AS tsq
                )
                SELECT
                    (SELECT count(*) FROM chunk) AS n,
                    (SELECT max(cnpj) FROM chunk) AS last_cnpj,
                    coalesce((
                        SELECT array_agg(c.cnpj ORDER BY c.cnpj)
                        FROM chunk c, q
                        WHERE (q.tsq IS NULL OR c.doc @@ q.tsq)
                          AND (NOT :cell OR c.has_cellphone)
                          AND (NOT :mail OR c.has_email)
                          AND (CAST(:mei AS boolean) IS NULL OR c.is_mei = CAST(:mei AS boolean))
                          AND (CAST(:simples AS boolean) IS NULL OR c.is_simples = CAST(:simples AS boolean))
                          AND (CAST(:hq AS boolean) IS NULL OR c.is_headquarters = CAST(:hq AS boolean))
                    ), '{}') AS hits
                """
            ),
            {
                "place": places[index],
                "after": after,
                "block": SCAN_BLOCK,
                "q": text_query,
                "cell": only_with_cellphone,
                "mail": only_with_email,
                "mei": is_mei,
                "simples": is_simples,
                "hq": is_headquarters,
            },
        ).mappings().one()

        examined += block["n"]
        hits: list[int] = list(block["hits"])
        room = limit - len(found)

        if len(hits) > room:
            # Passou do limite no meio do bloco: o cursor para no ultimo item
            # devolvido, entao o resto do bloco e reavaliado na proxima chamada.
            found.extend(hits[:room])
            after = hits[room - 1]
            break

        found.extend(hits)

        if block["n"] < SCAN_BLOCK:
            index += 1
            after = 0
        else:
            after = block["last_cnpj"]

        if time.monotonic() >= deadline:
            break

    exhausted = index >= len(places)
    next_cursor = None if exhausted else f"{places[index]}:{after}"

    rows = []
    if found:
        by_cnpj = {
            e.cnpj: e for e in db.query(Establishment).filter(Establishment.cnpj.in_(found)).all()
        }
        rows = [by_cnpj[c] for c in found if c in by_cnpj]

    return EstablishmentScanPage(
        data=_serialize_many(db, rows),
        examined=examined,
        next_cursor=next_cursor,
        exhausted=exhausted,
        places_scanned=min(index, len(places)),
        places_total=len(places),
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


