"""SA-61 — Formations citées dans un message (« el licence info », « البريبا », « IIT-ING-GI »...).

Seules les formations **visibles par l'utilisateur** sont candidates (publiées pour un visiteur ; règles de
``services.formations``) : un brouillon n'est jamais révélé par l'agent. Une formation est reconnue par son code,
ou par son type (licence, prépa, ingénieur, master) et/ou son domaine (informatique, gestion, marketing...).

SA-65 : critères de recherche exprimés par le candidat (``search_criteria``) — sujet (« dans le domaine de
l'intelligence artificielle », « master en médecine »), établissement et type — et filtrage des formations
reconnues par ce sujet (``narrow_by_topic``) : « génie informatique » désigne le cycle ingénieur et non la licence,
et « master en médecine » ne désigne pas le seul master du catalogue.
"""

import re
import unicodedata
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
    "LICENCE": ("licence", "licences", "license", "ليسانس", "الليسانس"),
    "PREPA": ("prepa", "prepas", "preparatoire", "cycle preparatoire", "بريبا", "تحضيري"),
    "INGENIERIE": ("ingenieur", "ingenieurs", "ingenierie", "cycle ing", "ing", "inge", "انجينيور", "مهندس",
                   "هندسه"),
    "MASTER": ("master", "masters", "mastere", "ماستر", "ماجستير"),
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
    summary: str = ""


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
        refs.append(ProgramRef(p.id, p.code, p.title, p.institution.code, p.program_type.code, p.summary or ""))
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
        found += [pid for pid in _resolve_by_topic(segment, programs, require_type) if pid not in found]
    return found or _resolve_by_topic(text, programs, require_type)


def _resolve_by_topic(text: str, programs: list[ProgramRef], require_type: bool) -> list[int]:
    """SA-65 : formations du segment, filtrées par le sujet précisé (« master en médecine », « génie info »)."""
    return _narrow(_resolve_segment(text, programs, require_type), _topic(text), programs)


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


# ------------------------------------------------------------------ SA-65 : critères de recherche
@dataclass(frozen=True)
class SearchCriteria:
    query: str | None = None        # sujet demandé, tel qu'écrit par le candidat (recherche plein texte)
    institution: str | None = None  # IIT | ISB
    program_type: str | None = None  # LICENCE | PREPA | INGENIERIE | MASTER (un seul type cité)


_APOSTROPHES = str.maketrans({"’": "'", "`": "'", "´": "'", " ": " "})
_TOPIC_PATTERNS = [
    # « dans le domaine de l'intelligence artificielle », « la spécialité data science »
    re.compile(r"(?:domaines?|secteurs?|specialites?|specialisations?|filieres?|thematiques?)\s+"
               r"(?:de\s+la\s+|de\s+l'|du\s+|des\s+|de\s+|d'|en\s+)?(?P<t>[^?.!,;:]+)"),
    # « en lien avec le marketing », « orientées vers la data »
    re.compile(r"(?:en\s+lien\s+avec|liees?\s+(?:a|aux?)|autour\s+(?:de|du|des)|portant\s+sur|axees?\s+sur|"
               r"orientees?\s+(?:vers\s+)?|specialisees?\s+(?:en|dans))\s+(?:la\s+|le\s+|les\s+|l')?(?P<t>[^?.!,;:]+)"),
    # « master en médecine », « licence de droit », « formations en IA »
    re.compile(r"(?<![\w])(?:licences?|masters?|masteres?|ingenieurs?|ingenierie|cycles?(?:\s+ingenieurs?)?|"
               r"formations?|prepas?)\s+(?:en|de|d'|du|dans)\s+(?:la\s+|le\s+|les\s+|l')?(?P<t>[^?.!,;:]+)"),
    # « conditions d'admission en génie informatique », « frais pour la licence »
    re.compile(r"(?:admission|conditions?|frais|tarifs?|prix|cout\w*)\s+(?:d'admission\s+|de\s+scolarite\s+|"
               r"d'inscription\s+)?(?:en|pour)\s+(?:la\s+|le\s+|les\s+|l')?(?P<t>[^?.!,;:]+)"),
]
# Fin du sujet : établissement, formule de politesse, seconde question (« ... et leurs frais »).
_TOPIC_END = re.compile(r"\s+(?:(?:a|au|aux|de|du|en|dans|pour|chez)\s+(?:l')?(?:iit|isb)(?![\w])|svp(?![\w])|"
                        r"stp(?![\w])|s'il\s+vous\s+plait|merci(?![\w])|(?:et|ou)\s+(?:leurs?|les|quels?|quelles?|"
                        r"combien|comment|quand)(?![\w])|(?:disponibles?|proposees?|offertes?|existantes?)(?![\w])"
                        r"|(?:qui|que|dont)(?![\w])).*$")
_TOPIC_STOPWORDS = frozenset({
    "a", "au", "aux", "de", "des", "du", "d", "en", "et", "l", "la", "le", "les", "ou", "un", "une", "pour", "dans",
    "sur", "avec", "cette", "cet", "ce", "ces", "mon", "ma", "mes", "votre", "vos", "notre", "leur", "leurs",
    "formation", "formations", "filiere", "filieres", "domaine", "domaines", "programme", "programmes", "cursus",
    "parcours", "etudes", "annee", "annees", "an", "ans", "premiere", "deuxieme", "troisieme", "semestre",
    "semestres", "dinars", "dinar", "tnd", "euros", "iit", "isb", "demo", "moi", "nous", "vous", "toi", "je",
    "tu", "il", "elle", "on", "y", "meilleur", "meilleure", "meilleurs", "meilleures", "bon", "bonne",
    *(w for words in TYPE_KEYWORDS.values() for w in words if " " not in w),
})
_WORD = re.compile(r"[^\W\d_]+")


def _fold(text: str) -> str:
    """Minuscules et sans accents, **caractère par caractère** : les positions restent celles du texte d'origine."""
    out = []
    for c in text.translate(_APOSTROPHES):
        decomposed = unicodedata.normalize("NFD", c.lower())
        out.append(decomposed[0] if decomposed else c)
    return "".join(out)


def topic_words(query: str | None) -> list[str]:
    """Mots significatifs d'un sujet (sans articles, types de formation, établissements ni nombres)."""
    return [w for w in _WORD.findall(_fold(query or "")) if w not in _TOPIC_STOPWORDS]


def _topic(message: str) -> str | None:
    original = message.translate(_APOSTROPHES)
    folded = _fold(original)
    for pattern in _TOPIC_PATTERNS:
        if (m := pattern.search(folded)) is None:
            continue
        start, end = m.span("t")
        tail = _TOPIC_END.search(folded, start, end)
        topic = original[start:tail.start() if tail else end].strip(" '\"-")
        topic = re.sub(r"^(?:la|le|les|l')\s*", "", topic, flags=re.IGNORECASE).strip()
        if topic_words(topic):
            return topic[:100]
    return None


def search_criteria(message: str) -> SearchCriteria:
    """Critères de recherche d'une formation exprimés dans le message (aucun accès à la base)."""
    text = normalize(message)
    institutions = {code.upper() for code in ("iit", "isb") if re.search(f"{_W}{code}{_E}", text)}
    types = {t for t, words in TYPE_KEYWORDS.items() if _has(text, words)}
    return SearchCriteria(query=_topic(message),
                          institution=institutions.pop() if len(institutions) == 1 else None,
                          program_type=types.pop() if len(types) == 1 else None)


def _stem(word: str) -> str:
    """Racine grossière : sans pluriel en « s », 5 lettres au plus (« maths » -> « math », « informatique » -> « infor »)."""
    return (word[:-1] if word.endswith("s") and len(word) > 3 else word)[:5]


def _topic_score(words: list[str], program: ProgramRef) -> int:
    tokens = _WORD.findall(_fold(f"{program.title} {program.summary}"))
    return sum(any(t.startswith(_stem(w)) for t in tokens) for w in words)


def _narrow(program_ids: list[int], query: str | None, programs: list[ProgramRef]) -> list[int]:
    """Garde les formations reconnues qui correspondent le mieux au sujet demandé (titre et résumé).

    Aucune ne correspond (« master en médecine » alors que le seul master est en marketing) : liste vide, pour que
    l'agent cherche dans le catalogue et dise que la formation n'existe pas, au lieu de répondre sur une autre.
    """
    words = topic_words(query)
    if not words or not program_ids:
        return program_ids
    refs = {p.id: p for p in programs}
    scores = {pid: _topic_score(words, refs[pid]) for pid in program_ids if pid in refs}
    best = max(scores.values(), default=0)
    return [pid for pid in program_ids if best and scores.get(pid) == best]
