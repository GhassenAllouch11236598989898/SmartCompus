"""SA-61 — Orientation : classement explicable des formations publiées selon le profil du candidat.

Le score (0-100) est calculé par des règles lisibles à partir des données OFFICIELLES du catalogue (conditions
d'admission, prérequis, débouchés, frais) et du profil mémorisé (niveau, section du bac, moyenne, intérêts,
contraintes). Chaque point gagné ou perdu est justifié : le LLM ne fait que reformuler ces justifications.
Le résultat est une **suggestion** : la décision d'admission reste humaine (SA-63).
"""

import re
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
INTEREST_KEYWORDS: dict[str, tuple[str, ...]] = {
    "informatique": ("informatique", "logiciel", "developpe", "programmation", "web", "bases de donnees"),
    "intelligence artificielle": ("intelligence artificielle", " ia", "data", "donnees"),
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
PROFILE_FIELDS = ("niveau", "section_bac", "moyenne", "interets")


@dataclass
class ProgramMatch:
    program_id: int
    code: str
    title: str
    institution: str
    score: int
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"program_id": self.program_id, "code": self.code, "title": self.title,
                "institution": self.institution, "score": self.score, "reasons": self.reasons,
                "warnings": self.warnings}


def level_rank(niveau: str | None) -> int | None:
    if not niveau:
        return None
    text = normalize(niveau)
    if "terminale" in text or "bachelier" in text:
        return 0
    if m := re.search(r"bac\+(\d)", text):
        return int(m.group(1))
    return None


def _average(profile: dict[str, Any]) -> Decimal | None:
    try:
        return Decimal(str(profile["moyenne"]).replace(",", "."))
    except (KeyError, ArithmeticError, ValueError):
        return None


def missing_fields(profile: dict[str, Any]) -> list[str]:
    return [f for f in PROFILE_FIELDS if not profile.get(f)]


def score_program(program: Program, profile: dict[str, Any]) -> ProgramMatch:
    """Score 0-100 d'une formation pour un profil, avec les raisons et les points d'attention."""
    match = ProgramMatch(program.id, program.code, program.title, program.institution.code, 50)
    rank = level_rank(profile.get("niveau"))
    entry = ENTRY_RANK.get(program.program_type.code, 0)
    if rank is not None:
        if rank < entry:
            match.score -= 40
            match.warnings.append(f"accessible à partir de bac+{entry} (niveau indiqué : {profile['niveau']})")
        elif entry == 0 and rank >= 2:
            match.score -= 10
            match.warnings.append("formation d'entrée après le bac : vérifier l'intérêt d'une passerelle")
        else:
            match.score += 10
            match.reasons.append("niveau d'études compatible")

    section = profile.get("section_bac")
    average = _average(profile)
    for condition in program.admission_conditions:
        sections = condition.eligible_bac_sections or []
        if section and sections:
            if normalize(section) in {normalize(s) for s in sections}:
                match.score += 15
                match.reasons.append(f"bac {section} accepté")
            else:
                match.score -= 30
                match.warnings.append(f"bac {section} non listé (sections acceptées : {', '.join(sections)})")
        if condition.minimum_average is not None and average is not None:
            minimum = condition.minimum_average
            if average >= minimum:
                match.score += 10
                match.reasons.append(f"moyenne {average:g}/20 ≥ minimum {minimum:g}/20")
            else:
                match.score -= 25
                match.warnings.append(f"moyenne {average:g}/20 < minimum {minimum:g}/20")

    interests = matching_interests(program, profile.get("interets") or [])
    if interests:
        match.score += min(30, 15 * len(interests))
        match.reasons.append("en lien avec vos intérêts : " + ", ".join(interests))

    if any("budget" in c for c in profile.get("contraintes") or []):
        years = sorted({f.academic_year for f in program.tuition_fees}, reverse=True)
        total = sum(f.amount for f in program.tuition_fees if years and f.academic_year == years[0])
        if total:
            match.reasons.append(f"frais {years[0]} : {total:,.0f} TND au total".replace(",", " "))
    match.score = max(0, min(100, match.score))
    return match


def matching_interests(program: Program, interests: list[str]) -> list[str]:
    """Intérêts du candidat retrouvés dans le titre, le contenu ou les débouchés de la formation."""
    corpus = " " + normalize(" ".join([program.title, program.summary or "", program.description or "",
                                       *(o.title for o in program.career_outcomes)]))
    return [i for i in interests if any(k in corpus for k in INTEREST_KEYWORDS.get(i, (normalize(i),)))]


def published_programs(db: Session, ids: list[int] | None = None) -> list[Program]:
    """Formations PUBLIÉES (l'orientation ne propose jamais un brouillon ni une formation archivée)."""
    stmt = (select(Program).where(Program.status == ProgramStatus.published)
            .options(selectinload(Program.admission_conditions), selectinload(Program.career_outcomes),
                     selectinload(Program.tuition_fees))
            .order_by(Program.id))
    if ids is not None:
        stmt = stmt.where(Program.id.in_(ids))
    return list(db.scalars(stmt).unique().all())


def rank_programs(db: Session, user: User | None, profile: dict[str, Any], *, limit: int = 3) -> list[ProgramMatch]:
    """Formations PUBLIÉES les plus compatibles (score > 0), avec leurs justifications."""
    del user  # l'orientation ne porte que sur les formations publiées, quel que soit l'utilisateur
    matches = sorted((score_program(p, profile) for p in published_programs(db)),
                     key=lambda m: (-m.score, m.program_id))
    return [m for m in matches if m.score > 0][:limit]
