"""SA-78 — banque de questions d'entretien et critères d'évaluation.

Règles :

- **Rôles** : lecture pour tout le personnel d'admission (responsables, admin). Écriture : responsable d'entretien et
  admin pour toute la banque ; responsable IIT / ISB pour les compétences et questions de SON établissement
  (formations de l'établissement) — les éléments transverses restent gérés par le responsable d'entretien.
- **Questions** : ouvertes (éléments attendus + critères pondérés ; critères par défaut sinon) ou à choix unique
  (bonne réponse obligatoire). Cycle ``draft`` -> ``active`` -> ``archived`` (réactivable). Une question déjà
  posée dans un entretien n'est plus modifiable (409 ``question_in_use``) : l'archiver et en créer une nouvelle, pour
  que les rapports restent fidèles aux questions réellement posées.
- **Activation** : contrôle de cohérence (compétence active, formation publiée, poids des critères).
- **Traçabilité** : ``audit_log`` + ``status_history`` (trigger) ; aucune suppression physique.
"""

from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from app.models import AuditLog, Institution, InterviewAnswer, InterviewCompetency, InterviewQuestion, Program, User
from app.models.applications import ActorType
from app.models.catalog import ProgramStatus
from app.models.identity import RoleCode
from app.models.interviews import InterviewQuestionStatus, InterviewQuestionType
from app.schemas.interviews import (
    DEFAULT_CRITERIA,
    CompetencyIn,
    CompetencyOut,
    CompetencyPatch,
    QuestionCreate,
    QuestionOut,
    QuestionPatch,
)

STAFF_ROLES = (RoleCode.responsable_entretien, RoleCode.responsable_iit, RoleCode.responsable_isb, RoleCode.admin)
_GLOBAL_EDITORS = {RoleCode.responsable_entretien, RoleCode.admin}
_INSTITUTION_ROLES = (RoleCode.responsable_iit, RoleCode.responsable_isb)


def _value(x: Any) -> Any:
    return getattr(x, "value", x)


def _set_actor(db: Session, user: User) -> None:
    db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(user.id)})


def _audit(db: Session, user: User, action: str, entity: str, entity_id: int, details: dict | None = None) -> None:
    db.add(AuditLog(actor_type=ActorType.user, actor_user_id=user.id, action=action, entity_type=entity,
                    entity_id=entity_id, details=details or {}))


def _commit(db: Session, message: str) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError(message) from None


def _error(field: list[Any], message: str) -> UnprocessableError:
    return UnprocessableError(message, details=[{"loc": ["body", *field], "msg": message, "type": "value_error"}])


# ------------------------------------------------------------------------- droits
def editable_institutions(user: User) -> set[int] | None:
    """None = toute la banque ; sinon établissements dont l'utilisateur gère les éléments (jamais les transverses)."""
    if user.role_codes & _GLOBAL_EDITORS:
        return None
    return {r.institution_id for r in user.roles if r.code in _INSTITUTION_ROLES and r.institution_id}


def _assert_can_edit(user: User, institution_id: int | None) -> None:
    scope = editable_institutions(user)
    if scope is None:
        return
    if institution_id is None or institution_id not in scope:
        raise ForbiddenError("Élément hors de votre périmètre (transverse ou autre établissement).")


def _question_institution(db: Session, q: InterviewQuestion) -> int | None:
    if q.program_id is not None:
        return db.get(Program, q.program_id).institution_id
    return db.get(InterviewCompetency, q.competency_id).institution_id


# ------------------------------------------------------------------------- vues
def competency_view(db: Session, c: InterviewCompetency) -> CompetencyOut:
    active = db.scalar(select(func.count()).select_from(InterviewQuestion).where(
        InterviewQuestion.competency_id == c.id, InterviewQuestion.status == InterviewQuestionStatus.active)) or 0
    return CompetencyOut(id=c.id, code=c.code, name=c.name, description=c.description,
                         institution_code=c.institution.code if c.institution else None, is_active=c.is_active,
                         active_questions=active)


def used_count(db: Session, question_id: int) -> int:
    return db.scalar(select(func.count(func.distinct(InterviewAnswer.session_id)))
                     .where(InterviewAnswer.question_id == question_id)) or 0


def _uses_plan(db: Session, question_id: int) -> bool:
    return bool(db.scalar(text("SELECT EXISTS (SELECT 1 FROM interview_sessions WHERE question_ids @> :q)"),
                          {"q": f"[{int(question_id)}]"}))


def question_view(db: Session, q: InterviewQuestion) -> QuestionOut:
    return QuestionOut(
        id=q.id, competency=competency_view(db, q.competency), formation_id=q.program_id,
        formation=q.program.title if q.program else None, question_type=q.question_type, prompt=q.prompt,
        choices=q.choices, correct_choice_index=q.correct_choice_index, difficulty=q.difficulty,
        expected_points=q.expected_points, keywords=q.keywords, criteria=effective_criteria(q),
        max_answer_chars=q.max_answer_chars, status=q.status, used_in_sessions=used_count(db, q.id),
        created_at=q.created_at, updated_at=q.updated_at)


def effective_criteria(q: InterviewQuestion) -> list[dict]:
    """Critères pondérés de la question (poids normalisés) ; critères par défaut si aucun n'est défini."""
    if _value(q.question_type) == "mcq":
        return []
    criteria = q.criteria or DEFAULT_CRITERIA
    total = sum(float(c["weight"]) for c in criteria) or 1.0
    return [{**c, "weight": round(float(c["weight"]) / total, 4)} for c in criteria]


# ------------------------------------------------------------------------- compétences
def list_competencies(db: Session, include_inactive: bool = False) -> list[CompetencyOut]:
    stmt = select(InterviewCompetency)
    if not include_inactive:
        stmt = stmt.where(InterviewCompetency.is_active.is_(True))
    return [competency_view(db, c) for c in db.scalars(stmt.order_by(InterviewCompetency.code))]


def _institution_id(db: Session, code: str | None) -> int | None:
    if code is None:
        return None
    inst = db.scalars(select(Institution).where(Institution.code == code.upper())).first()
    if inst is None:
        raise _error(["institution"], "établissement inconnu")
    return inst.id


def create_competency(db: Session, user: User, body: CompetencyIn) -> CompetencyOut:
    institution_id = _institution_id(db, body.institution)
    _assert_can_edit(user, institution_id)
    if db.scalar(select(InterviewCompetency.id).where(InterviewCompetency.code == body.code)):
        raise ConflictError("Code de compétence déjà utilisé.", code="competency_exists")
    c = InterviewCompetency(code=body.code, name=body.name, description=body.description,
                            institution_id=institution_id)
    db.add(c)
    db.flush()
    _audit(db, user, "interview_competency.create", "interview_competencies", c.id)
    _commit(db, "Code de compétence déjà utilisé.")
    db.refresh(c)
    return competency_view(db, c)


def update_competency(db: Session, user: User, competency_id: int, body: CompetencyPatch) -> CompetencyOut:
    c = db.get(InterviewCompetency, competency_id)
    if c is None:
        raise NotFoundError(f"Compétence {competency_id} introuvable.")
    _assert_can_edit(user, c.institution_id)
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise UnprocessableError("Aucune modification fournie.")
    for key, value in changes.items():
        if value is None and key in ("name", "is_active"):
            raise _error([key], "valeur obligatoire")
        setattr(c, key, value)
    _audit(db, user, "interview_competency.update", "interview_competencies", c.id, {"fields": sorted(changes)})
    _commit(db, "Modification refusée.")
    db.refresh(c)
    return competency_view(db, c)


# ------------------------------------------------------------------------- questions
def _get_question(db: Session, question_id: int, *, lock: bool = False) -> InterviewQuestion:
    stmt = select(InterviewQuestion).where(InterviewQuestion.id == question_id)
    if lock:
        stmt = stmt.with_for_update()
    q = db.scalars(stmt).first()
    if q is None:
        raise NotFoundError(f"Question {question_id} introuvable.")
    return q


def _check_links(db: Session, competency_id: int, program_id: int | None) -> tuple[InterviewCompetency, Program | None]:
    competency = db.get(InterviewCompetency, competency_id)
    if competency is None:
        raise _error(["competency_id"], "compétence inconnue")
    program = None
    if program_id is not None:
        program = db.get(Program, program_id)
        if program is None or program.status == ProgramStatus.archived:
            raise _error(["formation_id"], "formation inconnue ou archivée")
        if competency.institution_id is not None and competency.institution_id != program.institution_id:
            raise _error(["formation_id"], "la formation et la compétence relèvent d'établissements différents")
    return competency, program


def list_questions(db: Session, *, competency_id: int | None, program_id: int | None,
                   status: InterviewQuestionStatus | None, question_type: InterviewQuestionType | None
                   ) -> list[QuestionOut]:
    stmt = select(InterviewQuestion)
    if competency_id is not None:
        stmt = stmt.where(InterviewQuestion.competency_id == competency_id)
    if program_id is not None:
        stmt = stmt.where(InterviewQuestion.program_id == program_id)
    if status is not None:
        stmt = stmt.where(InterviewQuestion.status == status)
    if question_type is not None:
        stmt = stmt.where(InterviewQuestion.question_type == question_type)
    return [question_view(db, q) for q in db.scalars(stmt.order_by(InterviewQuestion.id).limit(1000))]


def get_question(db: Session, question_id: int) -> QuestionOut:
    return question_view(db, _get_question(db, question_id))


def create_question(db: Session, user: User, body: QuestionCreate) -> QuestionOut:
    competency, program = _check_links(db, body.competency_id, body.formation_id)
    _assert_can_edit(user, program.institution_id if program else competency.institution_id)
    _set_actor(db, user)
    q = InterviewQuestion(
        competency_id=competency.id, program_id=program.id if program else None, question_type=body.question_type,
        prompt=body.prompt, choices=body.choices, correct_choice_index=body.correct_choice_index,
        difficulty=body.difficulty, expected_points=body.expected_points or [], keywords=body.keywords or [],
        criteria=[c.model_dump(exclude_none=True) for c in body.criteria or []]
        if body.question_type == InterviewQuestionType.open else [],
        max_answer_chars=body.max_answer_chars or 1500, status=InterviewQuestionStatus.draft,
        created_by=user.id, updated_by=user.id)
    if q.question_type == InterviewQuestionType.open and not q.criteria:
        q.criteria = [dict(c) for c in DEFAULT_CRITERIA]
    db.add(q)
    db.flush()
    _audit(db, user, "interview_question.create", "interview_questions", q.id)
    _commit(db, "Question incohérente.")
    db.refresh(q)
    return question_view(db, q)


def update_question(db: Session, user: User, question_id: int, body: QuestionPatch) -> QuestionOut:
    q = _get_question(db, question_id, lock=True)
    _assert_can_edit(user, _question_institution(db, q))
    if used_count(db, q.id) or _uses_plan(db, q.id):
        raise ConflictError("Question déjà posée en entretien : archivez-la et créez-en une nouvelle version.",
                            code="question_in_use")
    if _value(q.status) == "archived":
        raise ConflictError("Question archivée : réactivez-la ou créez-en une nouvelle.", code="question_archived")
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise UnprocessableError("Aucune modification fournie.")
    if "competency_id" in changes:
        competency, _ = _check_links(db, changes["competency_id"], q.program_id)
        _assert_can_edit(user, db.get(Program, q.program_id).institution_id if q.program_id
                         else competency.institution_id)
    for key, value in changes.items():
        if key == "criteria":
            value = [c.model_dump(exclude_none=True) for c in body.criteria or []] or [dict(c) for c in DEFAULT_CRITERIA]
        if value is None and key in ("prompt", "difficulty", "competency_id", "max_answer_chars",
                                     "expected_points", "keywords"):
            raise _error([key], "valeur obligatoire")
        setattr(q, key, value)
    if _value(q.question_type) == "mcq":
        if not q.choices or q.correct_choice_index is None or q.correct_choice_index >= len(q.choices):
            raise _error(["correct_choice_index"], "bonne réponse hors de la liste des choix")
        if changes.get("criteria"):
            raise _error(["criteria"], "une question à choix n'a pas de critères")
    elif "choices" in changes or "correct_choice_index" in changes:
        raise _error(["choices"], "une question ouverte n'a pas de choix")
    elif not q.expected_points:
        raise _error(["expected_points"], "au moins un élément attendu")
    q.updated_by = user.id
    _set_actor(db, user)
    _audit(db, user, "interview_question.update", "interview_questions", q.id, {"fields": sorted(changes)})
    _commit(db, "Question incohérente.")
    db.refresh(q)
    return question_view(db, q)


def set_status(db: Session, user: User, question_id: int, status: InterviewQuestionStatus) -> QuestionOut:
    q = _get_question(db, question_id, lock=True)
    _assert_can_edit(user, _question_institution(db, q))
    if q.status == status:
        raise ConflictError(f"Question déjà dans l'état {status.value}.", code="invalid_status")
    if status == InterviewQuestionStatus.active:
        if not q.competency.is_active:
            raise ConflictError("Compétence désactivée : réactivez-la d'abord.", code="competency_inactive")
        if q.program is not None and q.program.status != ProgramStatus.published:
            raise ConflictError("La formation de la question n'est pas publiée.", code="program_unavailable")
    elif status == InterviewQuestionStatus.draft:
        raise ConflictError("Retour au brouillon impossible.", code="invalid_status")
    _set_actor(db, user)
    q.status, q.updated_by = status, user.id
    _audit(db, user, f"interview_question.{status.value}", "interview_questions", q.id)
    _commit(db, "Modification refusée.")
    db.refresh(q)
    return question_view(db, q)
