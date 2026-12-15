"""Regroupement des routes de l'API version 1."""

from fastapi import APIRouter

from app.api.v1.endpoints import (
    agent,
    appointments,
    auth,
    chat,
    documents,
    equivalence_reviews,
    equivalences,
    formations,
    health,
    interviews,
    memory,
    preinscriptions,
    rag,
    sessions,
    synchronisation,
)

router = APIRouter()
router.include_router(health.router, prefix="/health", tags=["Health"])
router.include_router(formations.router, prefix="/formations", tags=["Formations"])
router.include_router(sessions.router, prefix="/sessions", tags=["Sessions visiteurs"])
router.include_router(memory.router, prefix="/sessions/me/messages", tags=["Mémoire des conversations"])
router.include_router(auth.router, prefix="/auth", tags=["Authentification et rôles"])
router.include_router(chat.router, prefix="/chat", tags=["Chatbot"])
router.include_router(documents.router, prefix="/documents", tags=["Documents officiels"])
router.include_router(synchronisation.router, prefix="/synchronisation", tags=["Synchronisation documents / base vectorielle"])
router.include_router(rag.router, prefix="/rag", tags=["Recherche documentaire (RAG)"])
router.include_router(agent.router, prefix="/agent", tags=["Agent SmartCampus"])
router.include_router(equivalences.router, prefix="/dossiers/me/equivalences",
                      tags=["Demandes d'équivalence (candidat)"])
router.include_router(equivalence_reviews.router, prefix="/equivalences/rapports",
                      tags=["Rapports d'équivalence (responsable)"])
router.include_router(preinscriptions.router, prefix="/dossiers/me/preinscriptions",
                      tags=["Préinscriptions (candidat)"])
router.include_router(preinscriptions.review_router, prefix="/preinscriptions",
                      tags=["Préinscriptions (responsable)"])
router.include_router(appointments.router, prefix="/dossiers/me/rendez-vous", tags=["Rendez-vous (candidat)"])
router.include_router(appointments.staff_router, prefix="/rendez-vous", tags=["Rendez-vous (personnel)"])
router.include_router(interviews.bank_router, prefix="/entretiens/banque", tags=["Entretien : banque de questions"])
router.include_router(interviews.router, prefix="/dossiers/me/entretiens", tags=["Entretien intelligent (candidat)"])
router.include_router(interviews.reports_router, prefix="/entretiens/rapports",
                      tags=["Entretien : rapports de compétences"])
