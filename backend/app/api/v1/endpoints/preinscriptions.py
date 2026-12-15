"""SA-74 — API de préinscription.

* Espace candidat ``/dossiers/me/preinscriptions`` (JWT, rôle ``candidate``) : vœux, éligibilité indicative,
  soumission, annulation. Un visiteur reçoit 401, un autre rôle 403, la préinscription d'un autre candidat 404.
* Espace responsable ``/preinscriptions`` (responsables IIT / ISB, limité à leur établissement) : liste, détail,
  mise à l'examen et décision motivée. L'agent IA n'a accès à aucune de ces décisions.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.deps import DbSession, require_roles
from app.models import User
from app.models.applications import PreinscriptionStatus
from app.models.identity import RoleCode
from app.schemas.common import ERROR_RESPONSES
from app.schemas.preinscriptions import (
    CancelIn,
    DecisionIn,
    EligibilityOut,
    PreinscriptionCreate,
    PreinscriptionOut,
    PreinscriptionPatch,
    ReviewPreinscriptionOut,
)
from app.services import preinscriptions as service

router = APIRouter()
review_router = APIRouter()

CandidateUser = Annotated[User, Depends(require_roles(RoleCode.candidate))]
Reviewer = Annotated[User, Depends(require_roles(*service.REVIEWER_ROLES, RoleCode.admin))]
PreId = Annotated[int, Path(ge=1, description="Identifiant de la préinscription")]


def _responses(*codes: int) -> dict:
    return {c: ERROR_RESPONSES[c] for c in codes}


# ------------------------------------------------------------------------- candidat
@router.post("", response_model=PreinscriptionOut, status_code=status.HTTP_201_CREATED,
             summary="Créer un vœu de préinscription (brouillon)",
             description="Rattaché au dossier du candidat pour la campagne ouverte de l'établissement (dossier créé "
             "si besoin). Une préinscription par formation ; nombre de vœux en cours limité "
             "(`PREINSCRIPTION_MAX_CHOICES`).",
             responses=_responses(401, 403, 409, 422))
def create_preinscription(db: DbSession, user: CandidateUser, body: PreinscriptionCreate) -> PreinscriptionOut:
    return service.create(db, user, body)


@router.get("", response_model=list[PreinscriptionOut], summary="Lister mes préinscriptions",
            responses=_responses(401, 403))
def list_preinscriptions(db: DbSession, user: CandidateUser) -> list[PreinscriptionOut]:
    return service.list_mine(db, user)


@router.get("/eligibilite", response_model=EligibilityOut,
            summary="Vérifier mon éligibilité à une formation (indicatif)",
            responses=_responses(401, 403, 409, 422))
def check_formation(db: DbSession, user: CandidateUser,
                    formation_id: Annotated[int, Query(ge=1, description="Formation publiée")]) -> EligibilityOut:
    return service.check_program(db, user, formation_id)


@router.get("/{pre_id}", response_model=PreinscriptionOut, summary="Consulter une préinscription",
            responses=_responses(401, 403, 404, 422))
def get_preinscription(db: DbSession, user: CandidateUser, pre_id: PreId) -> PreinscriptionOut:
    return service.get_mine(db, user, pre_id)


@router.patch("/{pre_id}", response_model=PreinscriptionOut, summary="Modifier un brouillon",
              responses=_responses(401, 403, 404, 409, 422))
def update_preinscription(db: DbSession, user: CandidateUser, pre_id: PreId,
                          body: PreinscriptionPatch) -> PreinscriptionOut:
    return service.update(db, user, pre_id, body)


@router.get("/{pre_id}/eligibilite", response_model=EligibilityOut,
            summary="Recalculer l'éligibilité (indicatif)", responses=_responses(401, 403, 404, 422))
def check_preinscription(db: DbSession, user: CandidateUser, pre_id: PreId) -> EligibilityOut:
    return service.check_mine(db, user, pre_id)


@router.post("/{pre_id}/soumission", response_model=PreinscriptionOut, summary="Soumettre la préinscription",
             description="Refusée (422) si le profil académique est incomplet ou la campagne fermée ; les écarts aux "
             "conditions sont seulement signalés au responsable. Le contrôle est figé dans la préinscription.",
             responses=_responses(401, 403, 404, 409, 422))
def submit_preinscription(db: DbSession, user: CandidateUser, pre_id: PreId) -> PreinscriptionOut:
    return service.submit(db, user, pre_id)


@router.post("/{pre_id}/annulation", response_model=PreinscriptionOut, summary="Annuler la préinscription",
             description="Possible en brouillon ou soumise (pas une fois en cours d'examen). Définitif.",
             responses=_responses(401, 403, 404, 409, 422))
def cancel_preinscription(db: DbSession, user: CandidateUser, pre_id: PreId, body: CancelIn) -> PreinscriptionOut:
    return service.cancel(db, user, pre_id, body.reason)


# ------------------------------------------------------------------------- responsable
@review_router.get("", response_model=list[ReviewPreinscriptionOut],
                   summary="Lister les préinscriptions de mon établissement",
                   responses=_responses(401, 403, 422))
def list_for_review(db: DbSession, user: Reviewer,
                    statut: Annotated[PreinscriptionStatus | None, Query(description="Filtre de statut")] = None,
                    formation_id: Annotated[int | None, Query(ge=1)] = None) -> list[ReviewPreinscriptionOut]:
    return service.list_for_review(db, user, statut, formation_id)


@review_router.get("/{pre_id}", response_model=ReviewPreinscriptionOut, summary="Examiner une préinscription",
                   responses=_responses(401, 403, 404, 422))
def get_for_review(db: DbSession, user: Reviewer, pre_id: PreId) -> ReviewPreinscriptionOut:
    return service.get_for_review(db, user, pre_id)


@review_router.post("/{pre_id}/examen", response_model=ReviewPreinscriptionOut,
                    summary="Mettre la préinscription en cours d'examen",
                    responses=_responses(401, 403, 404, 409, 422))
def start_review(db: DbSession, user: Reviewer, pre_id: PreId) -> ReviewPreinscriptionOut:
    return service.start_review(db, user, pre_id)


@review_router.post("/{pre_id}/decision", response_model=ReviewPreinscriptionOut,
                    summary="Valider ou refuser (motif obligatoire pour un refus)",
                    responses=_responses(401, 403, 404, 409, 422))
def decide(db: DbSession, user: Reviewer, pre_id: PreId, body: DecisionIn) -> ReviewPreinscriptionOut:
    return service.decide(db, user, pre_id, body.decision, body.comment)
