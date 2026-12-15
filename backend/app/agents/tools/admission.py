"""SA-76 — Outils d'accompagnement des démarches (agent Action) : préinscription et rendez-vous.

L'agent **accompagne** sans décider ni agir à la place du candidat ou du personnel :

* ``check_preinscription_eligibility`` : contrôle INDICATIF du profil enregistré face aux conditions publiées
  (même calcul que ``GET /dossiers/me/preinscriptions/eligibilite``) ; dit ce qu'il manque avant de soumettre.
* ``list_appointment_slots`` : créneaux réellement disponibles (même règle que ``GET /dossiers/me/rendez-vous/
  creneaux``), sans donnée personnelle ; la réservation reste faite par le candidat (ou proposée via
  ``prepare_appointment`` avec un ``slot_id``, validée par un responsable).
* ``get_application_status`` : suivi du dossier du candidat connecté (préinscriptions, rendez-vous à venir, étapes
  suivantes). Lecture seule, limitée à ses propres données.

Visiteur non connecté : les outils liés au dossier répondent ``refused`` avec un message invitant à se connecter
(aucune donnée d'un autre compte n'est jamais lue).
"""

from typing import Literal

from sqlalchemy import select

from app.agents.messages import text
from app.agents.state import AgentContext
from app.agents.tools.base import NoArgs, ToolArgs, ToolKind, ToolResult, tool
from app.agents.tools.information import FormationId, InstitutionCode
from app.agents.tools.process import published_program
from app.models import Appointment, Candidate, Dossier, Preinscription
from app.models.applications import APPOINTMENT_ACTIVE_STATUSES, AppointmentPurpose
from app.models.identity import RoleCode
from app.services import appointments as appointment_service
from app.services import preinscriptions as preinscription_service
from app.schemas.preinscriptions import STATUS_LABELS as PRE_LABELS

AGENT = "action"
PURPOSE_LABELS = {"orientation": "rendez-vous d'orientation", "interview": "entretien d'admission"}
MODE_LABELS = {"on_site": "sur place", "online": "en ligne", "phone": "par téléphone"}
CHECK_LABELS = {"ok": "conforme", "warning": "à vérifier par l'établissement", "missing": "information manquante",
                "blocking": "bloquant"}
VERDICT_LABELS = {"eligible": "profil conforme aux conditions publiées",
                  "to_verify": "points à vérifier par l'établissement",
                  "not_eligible": "démarche impossible pour l'instant",
                  "incomplete": "profil à compléter avant de soumettre"}


class EligibilityArgs(ToolArgs):
    formation_id: FormationId


class SlotArgs(ToolArgs):
    institution: InstitutionCode | None = None
    purpose: Literal["orientation", "interview"] | None = None
    formation_id: FormationId | None = None


def _candidate(ctx: AgentContext) -> Candidate | None:
    if ctx.user is None or RoleCode.candidate not in ctx.user.role_codes:
        return None
    return ctx.db.scalars(select(Candidate).where(Candidate.user_id == ctx.user.id)).one_or_none()


def _login_required(ctx: AgentContext) -> ToolResult:
    return ToolResult(status="refused", notices=[text("login_required_status", ctx.extras.get("language"))])


@tool("check_preinscription_eligibility", "Vérifie (à titre indicatif) si le profil enregistré du candidat connecté "
      "remplit les conditions publiées d'une formation et liste ce qu'il manque avant de soumettre une "
      "préinscription. Ne décide jamais de l'admission.", agent=AGENT, title="Éligibilité à une préinscription",
      sources=("catalogue", "profil_enregistre"), args=EligibilityArgs)
def check_preinscription_eligibility(ctx: AgentContext, args: EligibilityArgs) -> ToolResult:
    program = published_program(ctx, args.formation_id)
    candidate = _candidate(ctx)
    if candidate is None:
        return _login_required(ctx)
    elig = preinscription_service.eligibility(ctx.db, candidate, program)
    facts = [f"Contrôle indicatif pour « {program.title} » : {VERDICT_LABELS[elig.verdict]} (la décision "
             "appartient à l'établissement)."]
    facts += [f"- {c.label} : {CHECK_LABELS[c.status]}" + (f" ({c.detail})" if c.detail else "")
              for c in elig.checks]
    if elig.other_steps:
        facts.append("Étapes prévues après la soumission : " + ", ".join(elig.other_steps) + ".")
    return ToolResult(facts=facts, data={"formation_id": program.id, "eligibility": elig.model_dump(mode="json")},
                      missing_fields=elig.missing_profile_fields or None)


@tool("list_appointment_slots", "Liste les créneaux de rendez-vous réellement disponibles (orientation ou entretien) "
      "d'un établissement, éventuellement pour une formation. Ne réserve rien.", agent=AGENT,
      title="Créneaux de rendez-vous disponibles", sources=("catalogue",), args=SlotArgs)
def list_appointment_slots(ctx: AgentContext, args: SlotArgs) -> ToolResult:
    institution = args.institution
    if args.formation_id is not None:
        program = published_program(ctx, args.formation_id)
        institution = institution or program.institution.code
    slots = appointment_service.available_slots(
        ctx.db, institution=institution, purpose=AppointmentPurpose(args.purpose) if args.purpose else None,
        program_id=args.formation_id, limit=5)
    language = ctx.extras.get("language")
    if not slots:
        return ToolResult(status="not_found", notices=[text("no_slots", language)], data={"slots": []})
    facts = ["Créneaux disponibles (réservation depuis l'espace candidat, rubrique Rendez-vous) :"]
    data = []
    for s in slots:
        facts.append(f"- n° {s.id} : {PURPOSE_LABELS[s.purpose.value]} {s.institution.code}, "
                     f"{s.starts_at:%d/%m/%Y à %H:%M} UTC, {s.duration_minutes} min, {MODE_LABELS[s.mode.value]}"
                     + (f" — réservé à {s.program.title}" if s.program else ""))
        data.append({"slot_id": s.id, "institution": s.institution.code, "purpose": s.purpose.value,
                     "starts_at": s.starts_at.isoformat(), "mode": s.mode.value, "formation_id": s.program_id})
    return ToolResult(facts=facts, data={"slots": data})


@tool("get_application_status", "Suivi du dossier du candidat connecté : préinscriptions et leur statut, rendez-vous "
      "à venir, prochaines étapes. Lecture seule de ses propres données.", agent=AGENT,
      title="Suivi de mes démarches", sources=(), kind=ToolKind.read, args=NoArgs)
def get_application_status(ctx: AgentContext, args: NoArgs) -> ToolResult:
    del args
    candidate = _candidate(ctx)
    if candidate is None:
        return _login_required(ctx)
    db = ctx.db
    pres = list(db.scalars(select(Preinscription).join(Dossier, Dossier.id == Preinscription.dossier_id)
                           .where(Dossier.candidate_id == candidate.id)
                           .order_by(Preinscription.choice_rank, Preinscription.id)))
    upcoming = list(db.scalars(select(Appointment).join(Dossier, Dossier.id == Appointment.dossier_id)
                               .where(Dossier.candidate_id == candidate.id,
                                      Appointment.status.in_(APPOINTMENT_ACTIVE_STATUSES))
                               .order_by(Appointment.scheduled_at)))
    facts: list[str] = []
    data: dict = {"preinscriptions": [], "appointments": []}
    if not pres:
        facts.append("Aucune préinscription enregistrée pour le moment.")
    for p in pres:
        status = p.status.value
        line = f"Préinscription « {p.program.title} » : {PRE_LABELS[status].lower()}"
        if status == "rejected" and p.review_comment:
            line += f" (motif : {p.review_comment})"
        facts.append(line + ".")
        steps = preinscription_service.next_steps(p, None)
        if steps:
            facts.append("  Étape suivante : " + steps[0] + ".")
        data["preinscriptions"].append({"id": p.id, "formation_id": p.program_id, "status": status})
    for a in upcoming:
        facts.append(f"Rendez-vous ({PURPOSE_LABELS[a.purpose.value]}) le {a.scheduled_at:%d/%m/%Y à %H:%M} UTC, "
                     f"{MODE_LABELS[a.mode.value]} — {'confirmé' if a.status.value == 'confirmed' else 'à confirmer'}.")
        data["appointments"].append({"id": a.id, "status": a.status.value,
                                     "scheduled_at": a.scheduled_at.isoformat()})
    if not upcoming:
        facts.append("Aucun rendez-vous à venir.")
    return ToolResult(facts=facts, data=data)


TOOLS = [check_preinscription_eligibility, list_appointment_slots, get_application_status]
