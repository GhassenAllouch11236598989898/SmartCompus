"""SA-74 — service de préinscription : vœux du candidat, contrôle d'éligibilité, soumission, examen humain.

Règles :

- **Propriété** : une préinscription est lue à travers son dossier et le compte du candidat connecté ; celle d'un
  autre candidat répond 404 (existence non révélée).
- **Dossier** : créé automatiquement (ou réutilisé) pour la campagne d'admission OUVERTE (dates comprises) de
  l'établissement de la formation. Hors campagne : 409 ``campaign_closed``.
- **Vœux** : au plus ``preinscription_max_choices`` préinscriptions en cours par dossier ; une seule par formation et par dossier
  (un vœu annulé est définitif pour la campagne : 409 ``preinscription_cancelled``).
- **Éligibilité** : contrôle INDICATIF (profil complet, section du bac, moyenne minimale, niveau requis) recalculé à la
  demande et FIGÉ à la soumission (``eligibility``). Seul un profil incomplet bloque la soumission : un écart aux
  conditions est signalé au responsable, qui décide.
- **Statuts** : brouillon modifiable puis soumis ; annulation par le candidat (``draft`` / ``submitted``) ; examen et
  décision (``validated`` / ``rejected`` motivé) par un responsable HUMAIN de l'établissement (trigger
  ``assert_human_responsable``). Transitions verrouillées en base (``guard_preinscription_transition``).
- **Traçabilité** : ``audit_log`` (sans donnée personnelle), ``status_history`` (trigger), notification in-app au
  candidat à la soumission et à la décision.
"""

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.llm.text import normalize
from app.models import (
    AdmissionCampaign,
    AuditLog,
    Candidate,
    Dossier,
    Notification,
    Preinscription,
    Program,
    User,
)
from app.models.applications import (
    DOSSIER_FINAL_STATUSES,
    PREINSCRIPTION_ACTIVE_STATUSES,
    ActorType,
    DossierStatus,
    EducationLevel,
    PreinscriptionStatus,
)
from app.models.catalog import AdmissionConditionKind, CampaignStatus, PrerequisiteKind, ProgramStatus
from app.models.identity import RoleCode
from app.schemas.preinscriptions import (
    STATUS_LABELS,
    CandidateRef,
    EligibilityCheck,
    EligibilityOut,
    PreinscriptionCreate,
    PreinscriptionOut,
    PreinscriptionPatch,
    ProgramRef,
    ReviewOut,
    ReviewPreinscriptionOut,
)
from app.services.formations import managed_institution_ids

ENTITY = "preinscriptions"
REVIEWER_ROLES = (RoleCode.responsable_iit, RoleCode.responsable_isb)
_CANCELLABLE = (PreinscriptionStatus.draft, PreinscriptionStatus.submitted)
_DECIDABLE = (PreinscriptionStatus.submitted, PreinscriptionStatus.under_review)

# Niveaux d'études ordonnés (comparaison avec le niveau requis par la formation).
LEVEL_ORDER = {"lycee": 0, "bac": 1, "bac_plus_1": 2, "bac_plus_2": 3, "bac_plus_3": 4, "bac_plus_4_or_more": 5}
LEVEL_LABELS = {"lycee": "lycée", "bac": "bac", "bac_plus_1": "bac+1", "bac_plus_2": "bac+2", "bac_plus_3": "bac+3",
                "bac_plus_4_or_more": "bac+4 ou plus", "other": "autre"}
PROFILE_LABELS = {"education_level": "niveau d'études", "bac_section": "section du bac", "bac_year": "année du bac",
                  "bac_average": "moyenne du bac"}
_STEP_LABELS = {
    AdmissionConditionKind.dossier_review: "Étude du dossier par l'établissement",
    AdmissionConditionKind.qcm: "QCM de positionnement",
    AdmissionConditionKind.interview: "Entretien (rendez-vous à réserver)",
    AdmissionConditionKind.entrance_exam: "Concours / épreuve d'admission",
    AdmissionConditionKind.equivalence: "Demande d'équivalence (candidats venant d'un autre établissement)",
}


def _now() -> datetime:
    return datetime.now(UTC)


def _value(x: Any) -> Any:
    return getattr(x, "value", x)


def _set_actor(db: Session, user: User | None) -> None:
    db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(user.id) if user else ""})


def _audit(db: Session, user: User, action: str, pre: Preinscription, details: dict[str, Any] | None = None) -> None:
    db.add(AuditLog(actor_type=ActorType.user, actor_user_id=user.id, action=f"preinscription.{action}",
                    entity_type=ENTITY, entity_id=pre.id,
                    details={"status": _value(pre.status), "program_id": pre.program_id, **(details or {})}))


def _notify(db: Session, user_id: int, dossier_id: int, kind: str, subject: str, template: str) -> None:
    db.add(Notification(user_id=user_id, dossier_id=dossier_id, kind=kind, channel="in_app", template_code=template,
                        subject=subject[:255]))


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError("Modification refusée : données incohérentes ou déjà enregistrées.") from None


# ------------------------------------------------------------------------- périmètre
def candidate_for(db: Session, user: User) -> Candidate:
    candidate = db.scalars(select(Candidate).where(Candidate.user_id == user.id)).first()
    if candidate is None:
        raise ConflictError("Profil candidat introuvable pour ce compte.", code="candidate_profile_missing")
    return candidate


def open_campaign(db: Session, institution_id: int) -> AdmissionCampaign | None:
    now = _now()
    return db.scalars(select(AdmissionCampaign).where(
        AdmissionCampaign.institution_id == institution_id, AdmissionCampaign.status == CampaignStatus.open,
        AdmissionCampaign.opens_at <= now, AdmissionCampaign.closes_at >= now,
    ).order_by(AdmissionCampaign.closes_at, AdmissionCampaign.id)).first()


def active_dossier(db: Session, candidate: Candidate, campaign: AdmissionCampaign, *, create: bool = True
                   ) -> Dossier | None:
    dossier = db.scalars(select(Dossier).where(
        Dossier.candidate_id == candidate.id, Dossier.campaign_id == campaign.id,
        Dossier.status.not_in(DOSSIER_FINAL_STATUSES))).first()
    if dossier is None and create:
        dossier = Dossier(candidate_id=candidate.id, campaign_id=campaign.id, status=DossierStatus.open)
        db.add(dossier)
        db.flush()
    return dossier


def published_program(db: Session, program_id: int) -> Program:
    program = db.get(Program, program_id)
    if program is None or program.status != ProgramStatus.published:
        raise UnprocessableError("Formation introuvable dans le catalogue publié.",
                                 details=[{"loc": ["body", "formation_id"], "msg": "formation inexistante",
                                           "type": "reference"}])
    return program


def owned(db: Session, user: User, pre_id: int, *, lock: bool = False) -> Preinscription:
    stmt = (select(Preinscription).join(Dossier, Dossier.id == Preinscription.dossier_id)
            .join(Candidate, Candidate.id == Dossier.candidate_id)
            .where(Preinscription.id == pre_id, Candidate.user_id == user.id))
    if lock:
        stmt = stmt.with_for_update(of=Preinscription)
    pre = db.scalars(stmt).first()
    if pre is None:
        raise NotFoundError(f"Préinscription {pre_id} introuvable.")
    return pre


def _active_count(db: Session, dossier_id: int, exclude: int | None = None) -> int:
    stmt = select(func.count()).select_from(Preinscription).where(
        Preinscription.dossier_id == dossier_id, Preinscription.status.in_(PREINSCRIPTION_ACTIVE_STATUSES))
    if exclude is not None:
        stmt = stmt.where(Preinscription.id != exclude)
    return db.scalar(stmt) or 0


# ------------------------------------------------------------------------- éligibilité
_LEVEL_PATTERNS = [
    (re.compile(r"bac\s*\+\s*([1-5])"), None),
    (re.compile(r"\b(?:master|mastere)\b"), "bac_plus_4_or_more"),
    (re.compile(r"\blicence\b"), "bac_plus_3"),
    (re.compile(r"\b(?:cycle preparatoire|prepa|l2)\b"), "bac_plus_2"),
    (re.compile(r"\bbaccalaureat\b|\bbac\b"), "bac"),
]


def required_level(label: str) -> str | None:
    """Niveau minimal lu dans le libellé d'un prérequis (« Bac+2 scientifique validé » -> bac_plus_2)."""
    norm = normalize(label)
    for pattern, level in _LEVEL_PATTERNS:
        if m := pattern.search(norm):
            if level is None:
                n = int(m.group(1))
                return "bac_plus_4_or_more" if n >= 4 else f"bac_plus_{n}"
            return level
    return None


def _section_matches(section: str, eligible: list[str]) -> bool:
    s = normalize(section)
    return any(normalize(e) in s or s in normalize(e) for e in eligible)


def eligibility(db: Session, candidate: Candidate, program: Program) -> EligibilityOut:
    """Contrôle indicatif du profil enregistré face aux conditions publiées de la formation."""
    profile = candidate.profile
    level = _value(profile.education_level) if profile and profile.education_level else None
    checks: list[EligibilityCheck] = []
    needs_bac = level not in (None, "lycee")
    required = ["education_level"] + (["bac_section", "bac_year", "bac_average"] if needs_bac else [])
    missing = [f for f in required if profile is None or getattr(profile, f) in (None, "")]
    checks.append(EligibilityCheck(
        code="profile_complete", label="Profil académique complet",
        status="blocking" if missing else "ok",
        detail=("À compléter : " + ", ".join(PROFILE_LABELS[f] for f in missing)) if missing else None))

    campaign = open_campaign(db, program.institution_id)
    checks.append(EligibilityCheck(
        code="campaign_open", label="Campagne d'admission ouverte", status="ok" if campaign else "blocking",
        detail=f"{campaign.name} (jusqu'au {campaign.closes_at:%d/%m/%Y})" if campaign else
        "Aucune campagne ouverte pour cet établissement."))

    for prereq in sorted(program.prerequisites, key=lambda p: p.position):
        if prereq.kind not in (PrerequisiteKind.level, PrerequisiteKind.diploma) or not prereq.is_mandatory:
            continue
        need = required_level(prereq.label)
        if need is None:
            continue
        if level is None or level == "other":
            status, detail = "missing", "Niveau d'études non renseigné ou non comparable."
        elif LEVEL_ORDER[level] >= LEVEL_ORDER[need]:
            status, detail = "ok", f"Niveau déclaré : {LEVEL_LABELS[level]}."
        elif level == "lycee" and need == "bac":
            status, detail = "warning", "Admission sous réserve d'obtention du baccalauréat."
        else:
            status, detail = "warning", (f"Niveau déclaré ({LEVEL_LABELS[level]}) inférieur au niveau requis "
                                         f"({LEVEL_LABELS[need]}).")
        checks.append(EligibilityCheck(code="required_level", label=prereq.label, status=status, detail=detail))

    steps: list[str] = []
    year = campaign.academic_year if campaign else None
    for cond in sorted(program.admission_conditions, key=lambda c: c.position):
        if cond.academic_year and year and cond.academic_year != year:
            continue
        if cond.eligible_bac_sections:
            if not profile or not profile.bac_section:
                status, detail = "missing", "Section du bac non renseignée."
            elif _section_matches(profile.bac_section, cond.eligible_bac_sections):
                status, detail = "ok", f"Section : {profile.bac_section}."
            else:
                status, detail = "warning", (f"Section {profile.bac_section} hors des sections indiquées : "
                                             + ", ".join(cond.eligible_bac_sections) + ".")
            checks.append(EligibilityCheck(code="bac_section", label="Section du baccalauréat", status=status,
                                           detail=detail))
        if cond.minimum_average is not None:
            average = profile.bac_average if profile else None
            if average is None:
                status, detail = "missing", "Moyenne non renseignée."
            elif average >= cond.minimum_average:
                status, detail = "ok", f"Moyenne déclarée {average}/20 ≥ {cond.minimum_average}/20."
            else:
                status, detail = "warning", f"Moyenne déclarée {average}/20 < {cond.minimum_average}/20 indiqués."
            checks.append(EligibilityCheck(code="minimum_average", label=cond.description, status=status,
                                           detail=detail))
        if (step := _STEP_LABELS.get(cond.kind)) and step not in steps:
            steps.append(step)

    statuses = {c.status for c in checks}
    if "blocking" in statuses:
        verdict = "incomplete" if missing else "not_eligible"
    elif "warning" in statuses:
        verdict = "to_verify"
    elif "missing" in statuses:
        verdict = "incomplete"
    else:
        verdict = "eligible"
    return EligibilityOut(verdict=verdict, can_submit="blocking" not in statuses, checks=checks,
                          missing_profile_fields=missing, other_steps=steps, computed_at=_now())


# ------------------------------------------------------------------------- vues
def _program_ref(program: Program) -> ProgramRef:
    return ProgramRef(id=program.id, code=program.code, title=program.title,
                      institution_code=program.institution.code)


def next_steps(pre: Preinscription, elig: EligibilityOut | None) -> list[str]:
    status = _value(pre.status)
    if status == "draft":
        if elig and elig.missing_profile_fields:
            return ["Compléter votre profil : " + ", ".join(PROFILE_LABELS[f] for f in elig.missing_profile_fields),
                    "Soumettre la préinscription"]
        return ["Relire votre préinscription puis la soumettre"]
    if status in ("submitted", "under_review"):
        steps = ["Attendre l'examen de votre préinscription par l'établissement"]
        return steps + (elig.other_steps if elig else [])
    if status == "validated":
        return ["Préinscription validée : suivre les étapes communiquées par l'établissement"] + \
            [s for s in (elig.other_steps if elig else []) if s != _STEP_LABELS[AdmissionConditionKind.dossier_review]]
    return []


def view(db: Session, pre: Preinscription, *, live: bool = True) -> PreinscriptionOut:
    elig = EligibilityOut.model_validate(pre.eligibility) if pre.eligibility else None
    if elig is None and live and _value(pre.status) == "draft":
        elig = eligibility(db, pre.dossier.candidate, pre.program)
    reviewer = db.get(User, pre.reviewed_by) if pre.reviewed_by else None
    review = (ReviewOut(reviewed_by=reviewer.full_name if reviewer else None, reviewed_at=pre.reviewed_at,
                        comment=pre.review_comment) if pre.reviewed_at else None)
    return PreinscriptionOut(
        id=pre.id, dossier_id=pre.dossier_id, formation=_program_ref(pre.program), status=pre.status,
        status_label=STATUS_LABELS[_value(pre.status)], choice_rank=pre.choice_rank, motivation=pre.motivation,
        editable=_value(pre.status) == "draft", submitted_at=pre.submitted_at, cancelled_at=pre.cancelled_at,
        cancellation_reason=pre.cancellation_reason, review=review, eligibility=elig,
        next_steps=next_steps(pre, elig), created_at=pre.created_at, updated_at=pre.updated_at)


def review_view(db: Session, pre: Preinscription) -> ReviewPreinscriptionOut:
    base = view(db, pre, live=False)
    candidate = pre.dossier.candidate
    profile = candidate.profile
    return ReviewPreinscriptionOut(**base.model_dump(), candidate=CandidateRef(
        candidate_id=candidate.id, full_name=f"{candidate.first_name} {candidate.last_name}",
        education_level=_value(profile.education_level) if profile and profile.education_level else None,
        bac_section=profile.bac_section if profile else None,
        bac_average=float(profile.bac_average) if profile and profile.bac_average is not None else None))


# ------------------------------------------------------------------------- candidat
def create(db: Session, user: User, body: PreinscriptionCreate) -> PreinscriptionOut:
    candidate = candidate_for(db, user)
    program = published_program(db, body.formation_id)
    campaign = open_campaign(db, program.institution_id)
    if campaign is None:
        raise ConflictError("Aucune campagne d'admission ouverte pour cet établissement.", code="campaign_closed")
    dossier = active_dossier(db, candidate, campaign)
    existing = db.scalars(select(Preinscription).where(Preinscription.dossier_id == dossier.id,
                                                       Preinscription.program_id == program.id)
                          .with_for_update()).first()
    if existing is not None and _value(existing.status) == "cancelled":
        raise ConflictError("Cette préinscription a été annulée : elle ne peut pas être rouverte pour cette "
                            "campagne. Contactez l'établissement.", code="preinscription_cancelled",
                            details={"preinscription_id": existing.id})
    if existing is not None:
        raise ConflictError("Une préinscription à cette formation existe déjà dans votre dossier.",
                            code="preinscription_exists", details={"preinscription_id": existing.id})
    limit = get_settings().preinscription_max_choices
    if _active_count(db, dossier.id) >= limit:
        raise ConflictError(f"Nombre maximal de vœux atteint ({limit}) : annulez un vœu avant d'en ajouter un.",
                            code="too_many_choices")
    _set_actor(db, user)
    rank = (db.scalar(select(func.max(Preinscription.choice_rank)).where(
        Preinscription.dossier_id == dossier.id, Preinscription.status.in_(PREINSCRIPTION_ACTIVE_STATUSES))) or 0) + 1
    pre = Preinscription(dossier_id=dossier.id, program_id=program.id, status=PreinscriptionStatus.draft,
                         choice_rank=rank, motivation=body.motivation)
    db.add(pre)
    db.flush()
    _audit(db, user, "create", pre)
    _commit(db)
    db.refresh(pre)
    return view(db, pre)


def list_mine(db: Session, user: User) -> list[PreinscriptionOut]:
    candidate = candidate_for(db, user)
    rows = db.scalars(select(Preinscription).join(Dossier, Dossier.id == Preinscription.dossier_id)
                      .where(Dossier.candidate_id == candidate.id)
                      .order_by(Preinscription.dossier_id.desc(), Preinscription.choice_rank, Preinscription.id))
    return [view(db, p) for p in rows]


def get_mine(db: Session, user: User, pre_id: int) -> PreinscriptionOut:
    return view(db, owned(db, user, pre_id))


def check_mine(db: Session, user: User, pre_id: int) -> EligibilityOut:
    pre = owned(db, user, pre_id)
    return eligibility(db, pre.dossier.candidate, pre.program)


def check_program(db: Session, user: User, program_id: int) -> EligibilityOut:
    """Éligibilité avant même de créer le vœu (utilisée aussi par l'agent)."""
    return eligibility(db, candidate_for(db, user), published_program(db, program_id))


def update(db: Session, user: User, pre_id: int, body: PreinscriptionPatch) -> PreinscriptionOut:
    pre = owned(db, user, pre_id, lock=True)
    if _value(pre.status) != "draft":
        raise ConflictError("Seule une préinscription en brouillon peut être modifiée.", code="preinscription_locked")
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise UnprocessableError("Aucune modification fournie.")
    if "motivation" in changes:
        pre.motivation = changes["motivation"]
    if changes.get("choice_rank") is not None:
        pre.choice_rank = changes["choice_rank"]
    _set_actor(db, user)
    _audit(db, user, "update", pre, {"fields": sorted(changes)})
    _commit(db)
    db.refresh(pre)
    return view(db, pre)


def submit(db: Session, user: User, pre_id: int) -> PreinscriptionOut:
    pre = owned(db, user, pre_id, lock=True)
    if _value(pre.status) != "draft":
        raise ConflictError(f"Préinscription déjà soumise ou traitée ({STATUS_LABELS[_value(pre.status)]}).",
                            code="preinscription_locked")
    if _value(pre.program.status) != "published":
        raise ConflictError("Cette formation n'est plus ouverte aux candidatures.", code="program_unavailable")
    elig = eligibility(db, pre.dossier.candidate, pre.program)
    if not elig.can_submit:
        raise UnprocessableError("La préinscription ne peut pas encore être soumise.",
                                 details=[c.model_dump() for c in elig.checks if c.status == "blocking"])
    _set_actor(db, user)
    pre.status, pre.submitted_at = PreinscriptionStatus.submitted, _now()
    pre.eligibility = elig.model_dump(mode="json")
    if _value(pre.dossier.status) == "open":
        pre.dossier.status = DossierStatus.in_progress
    _audit(db, user, "submit", pre, {"verdict": elig.verdict})
    _notify(db, user.id, pre.dossier_id, "confirmation",
            f"Préinscription soumise : {pre.program.title}", "preinscription_submitted")
    _commit(db)
    db.refresh(pre)
    return view(db, pre)


def cancel(db: Session, user: User, pre_id: int, reason: str) -> PreinscriptionOut:
    pre = owned(db, user, pre_id, lock=True)
    if pre.status not in _CANCELLABLE:
        raise ConflictError("Une préinscription en cours d'examen ou décidée ne peut plus être annulée.",
                            code="preinscription_locked")
    _set_actor(db, user)
    pre.status, pre.cancelled_at, pre.cancellation_reason = PreinscriptionStatus.cancelled, _now(), reason
    _audit(db, user, "cancel", pre)
    _commit(db)
    db.refresh(pre)
    return view(db, pre)


# ------------------------------------------------------------------------- responsable
def _scope(user: User) -> list[int] | None:
    scope = managed_institution_ids(user)
    if scope is not None and not scope:
        raise ForbiddenError("Aucun établissement dans votre périmètre.")
    return scope


def _reviewable(db: Session, user: User, pre_id: int, *, lock: bool = False) -> Preinscription:
    scope = _scope(user)
    stmt = select(Preinscription).join(Program, Program.id == Preinscription.program_id).where(
        Preinscription.id == pre_id)
    if scope is not None:
        stmt = stmt.where(Program.institution_id.in_(scope))
    if lock:
        stmt = stmt.with_for_update(of=Preinscription)
    pre = db.scalars(stmt).first()
    if pre is None or _value(pre.status) == "draft":  # un brouillon reste privé au candidat
        raise NotFoundError(f"Préinscription {pre_id} introuvable.")
    return pre


def list_for_review(db: Session, user: User, status: PreinscriptionStatus | None,
                    program_id: int | None = None) -> list[ReviewPreinscriptionOut]:
    scope = _scope(user)
    stmt = (select(Preinscription).join(Program, Program.id == Preinscription.program_id)
            .where(Preinscription.status != PreinscriptionStatus.draft))
    if scope is not None:
        stmt = stmt.where(Program.institution_id.in_(scope))
    if status is not None:
        stmt = stmt.where(Preinscription.status == status)
    if program_id is not None:
        stmt = stmt.where(Preinscription.program_id == program_id)
    rows = db.scalars(stmt.order_by(Preinscription.submitted_at, Preinscription.id).limit(500))
    return [review_view(db, p) for p in rows]


def get_for_review(db: Session, user: User, pre_id: int) -> ReviewPreinscriptionOut:
    return review_view(db, _reviewable(db, user, pre_id))


def start_review(db: Session, user: User, pre_id: int) -> ReviewPreinscriptionOut:
    pre = _reviewable(db, user, pre_id, lock=True)
    if _value(pre.status) != "submitted":
        raise ConflictError(f"Examen impossible (statut : {STATUS_LABELS[_value(pre.status)]}).",
                            code="invalid_status")
    _set_actor(db, user)
    pre.status = PreinscriptionStatus.under_review
    _audit(db, user, "review_start", pre)
    _commit(db)
    db.refresh(pre)
    return review_view(db, pre)


def decide(db: Session, user: User, pre_id: int, decision: str, comment: str | None) -> ReviewPreinscriptionOut:
    pre = _reviewable(db, user, pre_id, lock=True)
    if pre.status not in _DECIDABLE:
        raise ConflictError(f"Décision impossible (statut : {STATUS_LABELS[_value(pre.status)]}).",
                            code="invalid_status")
    if decision == "rejected" and len((comment or "").strip()) < 10:
        raise UnprocessableError("Un motif d'au moins 10 caractères est obligatoire pour refuser.",
                                 details=[{"loc": ["body", "comment"], "msg": "motif obligatoire",
                                           "type": "value_error"}])
    _set_actor(db, user)
    pre.status = PreinscriptionStatus(decision)
    pre.reviewed_by, pre.reviewed_at, pre.review_comment = user.id, _now(), comment
    _audit(db, user, "decide", pre, {"decision": decision})
    label = "validée" if decision == "validated" else "refusée"
    _notify(db, pre.dossier.candidate.user_id, pre.dossier_id, "decision",
            f"Préinscription {label} : {pre.program.title}", f"preinscription_{decision}")
    _commit(db)
    db.refresh(pre)
    return review_view(db, pre)
