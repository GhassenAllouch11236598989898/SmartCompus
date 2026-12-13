"""SA-61 — Formations citées dans un message (« el licence info », « البريبا », « IIT-ING-GI »...).

Seules les formations **visibles par l'utilisateur** sont candidates (publiées pour un visiteur ; règles de
``services.formations``) : un brouillon n'est jamais révélé par l'agent. Une formation est reconnue par son code,
ou par son type (licence, prépa, ingénieur, master) et/ou son domaine (informatique, gestion, marketing...).
"""

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.llm.text import normalize
from app.models import Institution, Program, User
from app.models.catalog import ProgramStatus
from app.services.formations import readable_unpublished_ids

_W = r"(?<![\w])"
_E = r"(?![\w])"
_PREFIX = r"(?:[وبلف]?ال|[وبلف])?"  # préfixes arabes collés

TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "LICENCE": ("licence", "license", "ليسانس", "الليسانس"),
    "PREPA": ("prepa", "preparatoire", "cycle preparatoire", "بريبا", "تحضيري"),
    "INGENIERIE": ("ingenieur", "ingenieurs", "ingenierie", "cycle ing", "ing", "inge", "انجينيور", "مهندس",
                   "هندسه"),
    "MASTER": ("master", "mastere", "ماستر", "ماجستير"),
}
DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "informatique": ("informatique", "info", "انفو", "انفورماتيك", "اعلاميه"),
    "gestion": ("gestion", "جستيون", "تصرف"),
    "marketing": ("marketing", "ماركتينغ", "ماركتينج"),
    "civil": ("civil", "genie civil", "سيفيل"),
    "mp": ("mp", "maths physique", "math physique"),
}


@dataclass(frozen=True)
class ProgramRef:
    id: int
    code: str
    title: str
    institution: str
    type_code: str


def _has(text: str, words: tuple[str, ...]) -> bool:
    return any(re.search(f"{_W}{_PREFIX}{re.escape(normalize(w))}{_E}", text) for w in words)


def visible_programs(db: Session, user: User | None) -> list[ProgramRef]:
    stmt = select(Program).join(Institution).where(Program.status != ProgramStatus.archived)
    rows = db.scalars(stmt.order_by(Program.id)).unique().all()
    allowed = readable_unpublished_ids(user)
    refs = []
    for p in rows:
        if p.status != ProgramStatus.published and not (allowed is None or p.institution_id in allowed):
            continue
        refs.append(ProgramRef(p.id, p.code, p.title, p.institution.code, p.program_type.code))
    return refs


def _domains(title: str) -> set[str]:
    text = normalize(title)
    return {d for d, words in DOMAIN_KEYWORDS.items() if _has(text, words)}


# « la licence info ET la prépa », « el licence walla el prepa », « الليسانس ولا البريبا » : une formation par segment.
_SEPARATORS = re.compile(r"(?<![\w])(?:et|ou|w|walla|wala|wela|vs|versus|avec|m3a|ولا|و|مع)(?![\w])|[,;/+&]")


def resolve_programs(db: Session, user: User | None, message: str, *, require_type: bool = False) -> list[int]:
    """Identifiants des formations visibles citées dans le message (ordre d'apparition, sans doublon).

    ``require_type`` : un domaine seul (« j'aime l'informatique ») est un centre d'intérêt, pas une formation
    citée ; il faut alors un code ou un type de formation (licence, prépa, ingénieur, master).
    """
    text = normalize(message)
    programs = visible_programs(db, user)
    found: list[int] = []
    for segment in _SEPARATORS.split(text):
        found += [pid for pid in _resolve_segment(segment, programs, require_type) if pid not in found]
    return found or _resolve_segment(text, programs, require_type)


def _resolve_segment(text: str, programs: list[ProgramRef], require_type: bool = False) -> list[int]:
    by_code = [p.id for p in programs if re.search(f"{_W}{re.escape(p.code.lower())}{_E}", text)]
    if by_code:
        return by_code
    types = {t for t, words in TYPE_KEYWORDS.items() if _has(text, words)}
    domains = {d for d, words in DOMAIN_KEYWORDS.items() if _has(text, words)}
    institutions = {code for code in {p.institution for p in programs} if re.search(f"{_W}{code.lower()}{_E}", text)}
    if not types and (require_type or not domains):
        return []
    found = []
    for p in programs:
        if institutions and p.institution not in institutions:
            continue
        type_ok = p.type_code in types
        domain_ok = bool(domains & _domains(p.title))
        if (types and domains and type_ok and domain_ok) or (types and not domains and type_ok) \
                or (domains and not types and domain_ok):
            found.append(p.id)
    if not found and types and domains:  # « licence marketing » n'existe pas : on garde le type seul
        found = [p.id for p in programs if p.type_code in types
                 and (not institutions or p.institution in institutions)]
    return found
