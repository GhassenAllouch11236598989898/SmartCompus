"""SA-63 — Demandes d'action de l'agent : proposition, confirmation, validation humaine, exécution par le backend.

Séparation des responsabilités :

1. **L'agent propose** (``propose``, seul point d'entrée accessible aux outils) : il vérifie les règles métier et crée
   une demande ``proposed``. Rien d'officiel n'est créé.
2. **Le candidat confirme** (``confirm``) : il faut un compte candidat authentifié ET la session de la conversation
   d'origine ; la conversation est alors rattachée à ce candidat (``attached_at``).
3. **Un responsable humain valide ou rejette** (``review``) : responsable de l'établissement concerné (ou responsable
   d'entretien pour un rendez-vous). La base l'impose aussi (trigger ``assert_human_responsable``). SA-76 : un
   rendez-vous proposé sur un créneau (``payload.slot_id``) est validé sans saisir de date : le créneau est réservé
   s'il est encore libre, sinon l'action échoue (``failed``) avec un motif.
4. **Le backend exécute** l'action validée (dossier + préinscription, ou rendez-vous) dans un point de sauvegarde et
   enregistre le résultat confirmé par la base (``executed`` + entité créée) ou l'échec (``failed`` + motif).

Chaque transition est journalisée (``audit_log``) et historisée (``status_history``, via trigger).
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import false, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ConflictError, ForbiddenError, NotFoundError, UnauthorizedError, UnprocessableError
from app.models import (
    AdmissionCampaign,
    AgentActionRequest,
    Appointment,
    AppointmentSlot,
    AuditLog,
    Candidate,
    Conversation,
    Dossier,
    Institution,
    Preinscription,
    Program,
    User,
)
from app.models.agent import OPEN_STATUSES, AgentActionStatus, AgentActionType
from app.models.applications import (
    APPOINTMENT_ACTIVE_STATUSES,
    ActorType,
    AppointmentMode,
    AppointmentPurpose,
    AppointmentSlotStatus,
    AppointmentStatus,
    DossierStatus,
    PreinscriptionStatus,
)
from app.models.catalog import CampaignStatus, ProgramStatus
from app.models.identity import RoleCode

ENTITY = "agent_action_requests"
_INACTIVE_DOSSIERS = (DossierStatus.enrolled, DossierStatus.withdrawn, DossierStatus.closed)
_INSTITUTION_REVIEWERS = (RoleCode.responsable_iit, RoleCode.responsable_isb)


class ExecutionError(Exception):
    """Règle métier non satisfaite au moment de l'exécution (l'action passe en ``failed``)."""


@dataclass(frozen=True)
class AppointmentSchedule:
    scheduled_at: datetime
    mode: AppointmentMode
    duration_minutes: int = 30
    location: str | None = None
    meeting_url: str | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def _audit(db: Session, action: AgentActionRequest, event: str, *, user: User | None,
           details: dict[str, Any] | None = None) -> None:
    db.add(AuditLog(actor_type=ActorType.user if user else ActorType.ai_agent, actor_user_id=user.id if user else None,
                    action=f"agent_action.{event}", entity_type=ENTITY, entity_id=action.id,
                    details={"type": action.action_type.value, "status": action.status.value, **(details or {})}))


def _set_actor(db: Session, user: User | None) -> None:
    # status_history.changed_by (trigger log_status_change) ; NULL = agent / système.
    db.execute(text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(user.id) if user else ""})


def candidate_of(db: Session, user: User | None) -> Candidate | None:
    if user is None or RoleCode.candidate not in user.role_codes:
        return None
    return db.scalars(select(Candidate).where(Candidate.user_id == user.id)).one_or_none()


def open_campaign(db: Session, institution_id: int) -> AdmissionCampaign | None:
    now = _now()
    return db.scalars(select(AdmissionCampaign).where(
        AdmissionCampaign.institution_id == institution_id, AdmissionCampaign.status == CampaignStatus.open,
        AdmissionCampaign.opens_at <= now, AdmissionCampaign.closes_at >= now,
    ).order_by(AdmissionCampaign.closes_at)).first()


def _expire_if_needed(action: AgentActionRequest) -> bool:
    if action.status == AgentActionStatus.proposed and action.expires_at <= _now():
        action.status = AgentActionStatus.expired
        return True
    return False


# ------------------------------------------------------------------ 1. proposition (agent)
def propose(db: Session, *, conversation: Conversation, user: User | None, action_type: AgentActionType,
            institution: Institution, program: Program | None, payload: dict[str, Any]) -> AgentActionRequest:
    """Crée (ou retrouve) la demande ouverte ; appelée uniquement par les outils de l'agent."""
    stmt = select(AgentActionRequest).where(
        AgentActionRequest.conversation_id == conversation.id, AgentActionRequest.action_type == action_type,
        AgentActionRequest.institution_id == institution.id, AgentActionRequest.status.in_(OPEN_STATUSES),
        AgentActionRequest.program_id.is_(None) if program is None else AgentActionRequest.program_id == program.id)
    existing = db.scalars(stmt).first()
    if existing is not None:
        _set_actor(db, None)
        if not _expire_if_needed(existing):
            return existing  # pas de doublon : la même demande reste en attente
        db.flush()
    candidate = candidate_of(db, user)
    action = AgentActionRequest(
        conversation_id=conversation.id, candidate_id=candidate.id if candidate else None, action_type=action_type,
        status=AgentActionStatus.proposed, institution_id=institution.id,
        program_id=program.id if program else None, payload=payload,
        expires_at=_now() + timedelta(hours=get_settings().agent_action_ttl_hours),
    )
    _set_actor(db, None)
    db.add(action)
    db.flush()
    _audit(db, action, "propose", user=None, details={"institution_id": institution.id,
                                                      "program_id": action.program_id})
    return action


# ------------------------------------------------------------------ lecture
def get_action(db: Session, action_id: int) -> AgentActionRequest:
    action = db.get(AgentActionRequest, action_id)
    if action is None:
        raise NotFoundError("Demande introuvable.")
    return action


def reviewable_scope(user: User) -> tuple[set[int], bool]:
    """(établissements dont l'utilisateur relit les demandes, relit les rendez-vous de tous les établissements)."""
    institutions = {r.institution_id for r in user.roles if r.code in _INSTITUTION_REVIEWERS and r.institution_id}
    return institutions, RoleCode.responsable_entretien in user.role_codes


def can_review(user: User, action: AgentActionRequest) -> bool:
    institutions, interviews = reviewable_scope(user)
    return action.institution_id in institutions or (interviews and action.action_type == AgentActionType.appointment)


def is_owner(db: Session, action: AgentActionRequest, *, conversation: Conversation | None,
             user: User | None) -> bool:
    if conversation is not None and action.conversation_id == conversation.id:
        return True
    candidate = candidate_of(db, user)
    return candidate is not None and action.candidate_id == candidate.id


def list_actions(db: Session, *, user: User | None, conversation: Conversation | None,
                 status: AgentActionStatus | None = None) -> list[AgentActionRequest]:
    """Personnel : demandes de son périmètre. Candidat : les siennes. Visiteur : celles de sa session."""
    stmt = select(AgentActionRequest)
    institutions, interviews = reviewable_scope(user) if user else (set(), False)
    if institutions or interviews:
        stmt = stmt.where(or_(AgentActionRequest.institution_id.in_(institutions),
                              AgentActionRequest.action_type == AgentActionType.appointment if interviews else false()))
    else:
        candidate = candidate_of(db, user)
        owned = []
        if candidate is not None:
            owned.append(AgentActionRequest.candidate_id == candidate.id)
        if conversation is not None:
            owned.append(AgentActionRequest.conversation_id == conversation.id)
        if not owned:
            raise (ForbiddenError("Aucune demande consultable avec ce compte.") if user
                   else UnauthorizedError("Session visiteur ou authentification requise."))
        stmt = stmt.where(or_(*owned))
    if status is not None:
        stmt = stmt.where(AgentActionRequest.status == status)
    actions = list(db.scalars(stmt.order_by(AgentActionRequest.id.desc()).limit(200)))
    if any(_expire_if_needed(a) for a in actions):
        _set_actor(db, None)
        db.commit()
    return actions


# ------------------------------------------------------------------ 2. confirmation / annulation (candidat)
def confirm(db: Session, action_id: int, *, conversation: Conversation, user: User | None) -> AgentActionRequest:
    action = get_action(db, action_id)
    if action.conversation_id != conversation.id:
        raise NotFoundError("Demande introuvable.")  # ne pas révéler les demandes d'une autre session
    candidate = candidate_of(db, user)
    if candidate is None:
        raise ForbiddenError("Connectez-vous avec votre compte candidat pour confirmer cette demande.")
    if (conversation.candidate_id not in (None, candidate.id)) or (action.candidate_id not in (None, candidate.id)):
        raise ForbiddenError("Cette demande appartient à un autre candidat.")
    _set_actor(db, user)
    if _expire_if_needed(action):
        db.commit()
        raise ConflictError("Cette demande a expiré : demandez à l'assistant de la préparer à nouveau.")
    if action.status != AgentActionStatus.proposed:
        raise ConflictError(f"Demande déjà traitée (statut : {action.status.value}).")
    now = _now()
    action.candidate_id, action.confirmed_at, action.status = candidate.id, now, AgentActionStatus.confirmed
    if conversation.candidate_id is None:  # rattachement de la session visiteur au compte candidat
        conversation.candidate_id, conversation.attached_at = candidate.id, now
    _audit(db, action, "confirm", user=user)
    db.commit()
    return action


def cancel(db: Session, action_id: int, *, conversation: Conversation | None, user: User | None) -> AgentActionRequest:
    action = get_action(db, action_id)
    if not is_owner(db, action, conversation=conversation, user=user):
        raise NotFoundError("Demande introuvable.")
    if action.status not in (AgentActionStatus.proposed, AgentActionStatus.confirmed):
        raise ConflictError(f"Demande déjà traitée (statut : {action.status.value}).")
    _set_actor(db, user)
    action.status = AgentActionStatus.cancelled
    _audit(db, action, "cancel", user=user)
    db.commit()
    return action


# ------------------------------------------------------------------ 3-4. validation humaine puis exécution (backend)
def review(db: Session, action_id: int, *, reviewer: User, approve: bool, comment: str | None = None,
           schedule: AppointmentSchedule | None = None) -> AgentActionRequest:
    action = get_action(db, action_id)
    if not can_review(reviewer, action):
        raise ForbiddenError("Cette demande est hors de votre périmètre.")
    _set_actor(db, reviewer)
    if _expire_if_needed(action):
        db.commit()
        raise ConflictError("Cette demande a expiré.")
    if action.status != AgentActionStatus.confirmed:
        raise ConflictError("Seule une demande confirmée par le candidat peut être validée ou rejetée "
                            f"(statut : {action.status.value}).")
    if not approve and not (comment or "").strip():
        raise UnprocessableError("Un motif est obligatoire pour rejeter une demande.")
    if approve and action.action_type == AgentActionType.appointment and schedule is None \
            and not (action.payload or {}).get("slot_id"):
        raise UnprocessableError("Date, durée et mode du rendez-vous sont obligatoires pour le valider.")
    if schedule is not None and schedule.scheduled_at <= _now():
        raise UnprocessableError("Le rendez-vous doit être fixé dans le futur.")
    action.reviewed_by, action.reviewed_at, action.review_comment = reviewer.id, _now(), comment
    action.status = AgentActionStatus.approved if approve else AgentActionStatus.rejected
    db.flush()
    _audit(db, action, "approve" if approve else "reject", user=reviewer)
    if approve:
        _execute(db, action, reviewer, schedule)
    db.commit()
    return action


def _execute(db: Session, action: AgentActionRequest, reviewer: User, schedule: AppointmentSchedule | None) -> None:
    try:
        with db.begin_nested():
            if action.action_type == AgentActionType.preinscription:
                entity, entity_id = "preinscriptions", _execute_preinscription(db, action)
            else:
                entity, entity_id = "appointments", _execute_appointment(db, action, reviewer, schedule)
    except (ExecutionError, IntegrityError) as exc:
        reason = str(exc) if isinstance(exc, ExecutionError) else "Contrainte de données non respectée."
        action.status, action.failure_reason = AgentActionStatus.failed, reason[:255]
        _audit(db, action, "fail", user=reviewer, details={"reason": action.failure_reason})
        return
    action.status, action.executed_at = AgentActionStatus.executed, _now()
    action.result_entity_type, action.result_entity_id = entity, entity_id
    _audit(db, action, "execute", user=reviewer, details={"result": entity, "result_id": entity_id})


def _active_dossier(db: Session, candidate_id: int, campaign: AdmissionCampaign) -> Dossier:
    dossier = db.scalars(select(Dossier).where(
        Dossier.candidate_id == candidate_id, Dossier.campaign_id == campaign.id,
        Dossier.status.not_in(_INACTIVE_DOSSIERS))).first()
    if dossier is None:
        dossier = Dossier(candidate_id=candidate_id, campaign_id=campaign.id, status=DossierStatus.open)
        db.add(dossier)
        db.flush()
    return dossier


def _campaign(db: Session, action: AgentActionRequest) -> AdmissionCampaign:
    campaign = open_campaign(db, action.institution_id)
    if campaign is None:
        raise ExecutionError("Aucune campagne d'admission ouverte pour cet établissement.")
    return campaign


def _execute_preinscription(db: Session, action: AgentActionRequest) -> int:
    program = db.get(Program, action.program_id)
    if program is None or program.status != ProgramStatus.published:
        raise ExecutionError("La formation n'est plus ouverte aux candidatures.")
    dossier = _active_dossier(db, action.candidate_id, _campaign(db, action))
    exists = db.scalar(select(Preinscription.id).where(Preinscription.dossier_id == dossier.id,
                                                       Preinscription.program_id == program.id))
    if exists:
        raise ExecutionError("Une préinscription à cette formation existe déjà dans le dossier du candidat.")
    rank = (db.scalar(select(func.count()).select_from(Preinscription)
                      .where(Preinscription.dossier_id == dossier.id)) or 0) + 1
    pre = Preinscription(dossier_id=dossier.id, program_id=program.id, status=PreinscriptionStatus.submitted,
                         choice_rank=rank, submitted_at=_now())
    db.add(pre)
    db.flush()
    return pre.id


def _execute_slot_appointment(db: Session, action: AgentActionRequest, dossier: Dossier) -> int:
    """SA-76 : réservation du créneau choisi avec l'agent, s'il est toujours libre (index unique en base)."""
    slot = db.scalars(select(AppointmentSlot).where(AppointmentSlot.id == action.payload["slot_id"])
                      .with_for_update()).first()
    if slot is None or slot.status != AppointmentSlotStatus.open or slot.starts_at <= _now() \
            or slot.institution_id != action.institution_id:
        raise ExecutionError("Le créneau choisi n'est plus disponible : fixez une autre date.")
    if db.scalar(select(Appointment.id).where(Appointment.slot_id == slot.id,
                                              Appointment.status.in_(APPOINTMENT_ACTIVE_STATUSES))):
        raise ExecutionError("Le créneau choisi a déjà été réservé : fixez une autre date.")
    appointment = Appointment(dossier_id=dossier.id, organizer_id=slot.organizer_id, scheduled_at=slot.starts_at,
                              duration_minutes=slot.duration_minutes, mode=slot.mode, location=slot.location,
                              meeting_url=slot.meeting_url, status=AppointmentStatus.scheduled, slot_id=slot.id,
                              purpose=slot.purpose, program_id=action.program_id or slot.program_id)
    db.add(appointment)
    db.flush()
    return appointment.id


def _execute_appointment(db: Session, action: AgentActionRequest, reviewer: User,
                         schedule: AppointmentSchedule | None) -> int:
    dossier = _active_dossier(db, action.candidate_id, _campaign(db, action))
    if schedule is None:  # vérifié par review() : la demande porte sur un créneau
        return _execute_slot_appointment(db, action, dossier)
    if schedule.mode == AppointmentMode.online and not schedule.meeting_url:
        raise ExecutionError("Un lien de visioconférence est requis pour un rendez-vous en ligne.")
    appointment = Appointment(dossier_id=dossier.id, organizer_id=reviewer.id, scheduled_at=schedule.scheduled_at,
                              duration_minutes=schedule.duration_minutes, mode=schedule.mode,
                              location=schedule.location, meeting_url=schedule.meeting_url,
                              status=AppointmentStatus.scheduled, program_id=action.program_id,
                              purpose=AppointmentPurpose.interview if action.program_id else
                              AppointmentPurpose.orientation)
    db.add(appointment)
    db.flush()
    return appointment.id
