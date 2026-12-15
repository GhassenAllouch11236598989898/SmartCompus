"""SA-61 / SA-66 — Orientation : classement explicable des formations publiées selon le profil du candidat.

Chaque formation PUBLIÉE est comparée au profil mémorisé à partir des données OFFICIELLES du catalogue :

* **Conditions obligatoires vérifiables** : niveau d'entrée (type de formation), sections du bac acceptées, moyenne
  minimale. Chacune est *satisfaite*, *non satisfaite* ou *inconnue* — une information manquante n'est JAMAIS
  considérée comme satisfaite.
* **Prérequis et étapes non vérifiables automatiquement** (prérequis du catalogue, QCM, entretien, étude du
  dossier) : listés tels quels ; c'est l'établissement qui les apprécie.
* **Préférences** (domaine, intérêts, objectif, établissement souhaité, modalités) : elles ne changent que le score.

Catégorie : ``incompatible`` (une condition obligatoire non satisfaite), ``potentiel`` (aucune n'est contredite mais
au moins une est inconnue), ``compatible`` (toutes satisfaites). Classement reproductible : catégorie, puis score
(0-100), puis identifiant. Chaque point gagné ou perdu est justifié : le LLM ne fait que reformuler ces
justifications. Le résultat est une **suggestion** : la décision d'admission reste humaine (SA-63).
"""

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.llm.text import normalize
from app.models import Program, User
from app.models.catalog import ProgramStatus

# Niveau d'entrée attendu par type de formation (rang : 0 = bac, 2 = bac+2, 3 = bac+3).
ENTRY_RANK = {"LICENCE": 0, "PREPA": 0, "INGENIERIE": 2, "MASTER": 3}
ENTRY_LABEL = {0: "baccalauréat", 2: "bac+2", 3: "bac+3"}
INTEREST_KEYWORDS: dict[str, tuple[str, ...]] = {
    "informatique": ("informatique", "logiciel", "developpe", "programmation", "web", "bases de donnees"),
    # SA-66 : « data » seul (« data marketing ») ne désigne pas l'IA
    "intelligence artificielle": ("intelligence artificielle", " ia", "data scien", "machine learning",
                                  "apprentissage automatique"),
    "data": ("data", "donnees"),
    "développement web": ("web", "mobile", "developpe"),
    "réseaux et sécurité": ("reseau", "securite", "cloud", "devops"),
    "robotique": ("robot", "embarque"),
    "mathématiques": ("mathematiques", "physique", "preparatoire"),
    "physique": ("physique",),
    "gestion": ("gestion", "management", "comptab", "finance"),
    "marketing": ("marketing", "commerce", "digital"),
    "finance et comptabilité": ("finance", "comptab"),
}
# SA-66 : informations demandées au candidat, dans l'ordre des questions.
PROFILE_FIELDS = ("diplome", "niveau", "domaine", "section_bac", "moyenne", "objectif")
SELECTION_STEPS = {"qcm": "QCM", "interview": "entretien", "entrance_exam": "concours",
                   "dossier_review": "étude du dossier", "equivalence": "demande d'équivalence"}
CATEGORY_ORDER = {"compatible": 0, "potentiel": 1, "incompatible": 2}
_WORD = re.compile(r"[^\W\d_]+")


@dataclass
class ProgramMatch:
    program_id: int
    code: str
    title: str
    institution: str
    score: int
    reasons: list[str] = field(default_factory=list)      # points forts (préférences + conditions satisfaites)
    warnings: list[str] = field(default_factory=list)     # points d'attention (conditions non satisfaites/inconnues)
    # --- SA-66 : explication détaillée
    status: str = "compatible"                             # compatible | potentiel | incompatible
    matches: list[str] = field(default_factory=list)      # correspondances avec le profil (préférences)
    satisfied: list[str] = field(default_factory=list)    # conditions obligatoires satisfaites
    unknown: list[str] = field(default_factory=list)      # conditions obligatoires impossibles à vérifier (info manquante)
    unmet: list[str] = field(default_factory=list)        # conditions obligatoires non satisfaites
    to_check: list[str] = field(default_factory=list)     # prérequis du catalogue appréciés par l'établissement
    steps: list[str] = field(default_factory=list)        # étapes de sélection (QCM, entretien...)
    outcomes: list[str] = field(default_factory=list)     # débouchés du catalogue officiel
    domain_match: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"program_id": self.program_id, "code": self.code, "title": self.title,
                "institution": self.institution, "score": self.score, "reasons": self.reasons,
                "warnings": self.warnings, "status": self.status, "matches": self.matches,
                "satisfied": self.satisfied, "unknown": self.unknown, "unmet": self.unmet,
                "to_check": self.to_check, "steps": self.steps, "outcomes": self.outcomes}


def level_rank(niveau: str | None) -> int | None:
    if not niveau:
        return None
    text = normalize(niveau)
    if "terminale" in text or "bachelier" in text or text == "bac":
        return 0
    if m := re.search(r"bac\s*\+\s*(\d)", text):
        return int(m.group(1))
    return None


def _average(profile: dict[str, Any]) -> Decimal | None:
    try:
        return Decimal(str(profile["moyenne"]).replace(",", "."))
    except (KeyError, ArithmeticError, ValueError):
        return None


def missing_fields(profile: dict[str, Any], skipped: Collection[str] = ()) -> list[str]:
    """Informations à demander, dans l'ordre (SA-66) ; jamais une information connue ni une question refusée.

    La section du bac n'est demandée qu'aux bacheliers et lycéens : elle conditionne les formations post-bac.
    """
    rank = level_rank(profile.get("niveau"))
    missing = []
    if not profile.get("diplome") and rank is None:  # « je suis en terminale » suffit à situer le candidat
        missing.append("diplome")
    elif rank is None:
        missing.append("niveau")  # « licence en cours » : en quelle année ?
    if not (profile.get("domaine") or profile.get("interets")):
        missing.append("domaine")
    if rank == 0 and not profile.get("section_bac"):
        missing.append("section_bac")
    if not profile.get("moyenne"):
        missing.append("moyenne")
    if not profile.get("objectif"):
        missing.append("objectif")
    return [f for f in missing if f not in skipped]


def profile_ready(profile: dict[str, Any], skipped: Collection[str] = ()) -> bool:
    """Assez d'informations pour recommander : un niveau d'études connu et un domaine (ou des intérêts), sauf si
    le candidat a dit ne pas encore savoir quel domaine choisir."""
    return level_rank(profile.get("niveau")) is not None and bool(
        profile.get("domaine") or profile.get("interets") or "domaine" in skipped)


# ------------------------------------------------------------------ conditions obligatoires
def _check_level(m: ProgramMatch, entry: int, profile: dict[str, Any]) -> None:
    niveau = profile.get("niveau")
    rank = level_rank(niveau)
    required = f"niveau requis : {ENTRY_LABEL.get(entry, f'bac+{entry}')}"
    if rank is None:
        m.unknown.append(f"{required} (votre niveau n'est pas encore connu)")
    elif "terminale" in normalize(niveau or ""):
        if entry == 0:
            m.unknown.append(f"{required} (à obtenir : vous êtes en terminale)")
        else:
            m.unmet.append(f"{required} (vous êtes en terminale)")
    elif rank < entry:
        m.unmet.append(f"{required} (votre niveau : {niveau})")
        m.score -= 40
    else:
        m.satisfied.append(f"{required} (votre niveau : {niveau})")
        m.score += 10
        if entry == 0 and rank >= 2:
            m.score -= 20
            m.warnings.append("formation d'entrée après le bac : niveau inférieur à votre diplôme")


def _check_conditions(m: ProgramMatch, program: Program, profile: dict[str, Any]) -> None:
    section, average = profile.get("section_bac"), _average(profile)
    if not program.admission_conditions:  # une information absente du catalogue n'est jamais réputée remplie
        m.unknown.append("conditions d'admission non publiées dans le catalogue officiel")
    for condition in sorted(program.admission_conditions, key=lambda c: (c.position, c.id)):
        if step := SELECTION_STEPS.get(condition.kind.value):
            if step not in m.steps:
                m.steps.append(step)
        sections = condition.eligible_bac_sections or []
        if sections:
            label = f"bac {' / '.join(sections)}"
            if not section:
                m.unknown.append(f"{label} (votre section du bac n'est pas connue)")
            elif normalize(section) in {normalize(s) for s in sections}:
                m.satisfied.append(f"{label} (votre bac : {section})")
                m.score += 15
            else:
                m.unmet.append(f"{label} (votre bac : {section})")
                m.score -= 30
        if condition.minimum_average is not None:
            minimum = condition.minimum_average
            if average is None:
                m.unknown.append(f"moyenne minimale {minimum:g}/20 (votre moyenne n'est pas connue)")
            elif average >= minimum:
                m.satisfied.append(f"moyenne minimale {minimum:g}/20 (votre moyenne : {average:g}/20)")
                m.score += 10
            else:
                m.unmet.append(f"moyenne minimale {minimum:g}/20 (votre moyenne : {average:g}/20)")
                m.score -= 25
    for prereq in sorted(program.prerequisites, key=lambda p: (p.position, p.id)):
        m.to_check.append(prereq.label if prereq.is_mandatory else f"{prereq.label} (recommandé)")


# ------------------------------------------------------------------ préférences
def _words(text: str) -> set[str]:
    return {w[:5] for w in _WORD.findall(normalize(text)) if len(w) > 3}


def _check_preferences(m: ProgramMatch, program: Program, profile: dict[str, Any],
                       domain_ids: Collection[int]) -> None:
    interests = list(dict.fromkeys([*(profile.get("interets") or []), *([profile["domaine"]]
                                                                         if profile.get("domaine") else [])]))
    found = matching_interests(program, interests)
    if program.id in domain_ids and profile.get("domaine") and profile["domaine"] not in found:
        found.append(profile["domaine"])  # recherche plein texte du catalogue (SA-65)
    if found:
        m.domain_match = True
        m.score += min(30, 15 * len(found))
        m.matches.append("en lien avec votre domaine / vos intérêts : " + ", ".join(found))
    elif interests:
        m.warnings.append("sans lien direct avec le domaine souhaité (" + ", ".join(interests) + ")")
    if objectif := profile.get("objectif"):
        goal = _words(objectif)
        related = [o.title for o in program.career_outcomes if goal & _words(o.title)]
        if related:
            m.score += 10
            m.matches.append(f"débouchés en lien avec votre objectif ({objectif}) : " + ", ".join(related))
    for pref in profile.get("preferences") or []:
        if pref.startswith("établissement : "):
            wanted = pref.split(": ", 1)[1]
            if program.institution.code == wanted:
                m.score += 10
                m.matches.append(f"à l'{wanted}, l'établissement souhaité")
            else:
                m.score -= 10
                m.warnings.append(f"à l'{program.institution.code}, pas à l'{wanted} (établissement souhaité)")
        elif pref == "enseignement hybride ou en ligne" and program.study_mode.value in ("hybrid", "online"):
            m.score += 5
            m.matches.append("enseignement hybride ou à distance, comme souhaité")
    if any("budget" in c for c in profile.get("contraintes") or []):
        years = sorted({f.academic_year for f in program.tuition_fees}, reverse=True)
        total = sum(f.amount for f in program.tuition_fees if years and f.academic_year == years[0])
        if total:
            m.matches.append(f"frais {years[0]} : {total:,.0f} TND au total".replace(",", " "))


def score_program(program: Program, profile: dict[str, Any], *, domain_ids: Collection[int] = ()) -> ProgramMatch:
    """Évaluation d'une formation pour un profil : catégorie, score 0-100 et justifications."""
    m = ProgramMatch(program.id, program.code, program.title, program.institution.code, 50)
    _check_level(m, ENTRY_RANK.get(program.program_type.code, 0), profile)
    _check_conditions(m, program, profile)
    _check_preferences(m, program, profile, domain_ids)
    m.outcomes = [o.title for o in program.career_outcomes]
    m.status = "incompatible" if m.unmet else "potentiel" if m.unknown else "compatible"
    m.reasons = [*m.matches, *m.satisfied]
    m.warnings = [*(f"condition non remplie : {u}" for u in m.unmet),
                  *(f"à vérifier : {u}" for u in m.unknown), *m.warnings]
    m.score = max(0, min(100, m.score))
    return m


def matching_interests(program: Program, interests: list[str]) -> list[str]:
    """Intérêts du candidat retrouvés dans le titre, le contenu ou les débouchés de la formation."""
    corpus = " " + normalize(" ".join([program.title, program.summary or "", program.description or "",
                                       *(o.title for o in program.career_outcomes)]))
    return [i for i in interests if any(k in corpus for k in INTEREST_KEYWORDS.get(i, (normalize(i),)))]


def published_programs(db: Session, ids: list[int] | None = None) -> list[Program]:
    """Formations PUBLIÉES (l'orientation ne propose jamais un brouillon ni une formation archivée)."""
    stmt = (select(Program).where(Program.status == ProgramStatus.published)
            .options(selectinload(Program.admission_conditions), selectinload(Program.career_outcomes),
                     selectinload(Program.tuition_fees), selectinload(Program.prerequisites))
            .order_by(Program.id))
    if ids is not None:
        stmt = stmt.where(Program.id.in_(ids))
    return list(db.scalars(stmt).unique().all())


def evaluate_programs(db: Session, profile: dict[str, Any], *,
                      domain_ids: Collection[int] = ()) -> list[ProgramMatch]:
    """Toutes les formations publiées, de la plus à la moins adaptée (catégorie, score, identifiant)."""
    return sorted((score_program(p, profile, domain_ids=domain_ids) for p in published_programs(db)),
                  key=lambda m: (CATEGORY_ORDER[m.status], -m.score, m.program_id))


def rank_programs(db: Session, user: User | None, profile: dict[str, Any], *, limit: int = 3,
                  domain_ids: Collection[int] = ()) -> list[ProgramMatch]:
    """Formations PUBLIÉES accessibles (compatibles ou potentiellement compatibles), avec leurs justifications."""
    del user  # l'orientation ne porte que sur les formations publiées, quel que soit l'utilisateur
    return [m for m in evaluate_programs(db, profile, domain_ids=domain_ids) if m.status != "incompatible"][:limit]
