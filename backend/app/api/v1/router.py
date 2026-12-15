"""Regroupement des routes de l'API version 1."""

from fastapi import APIRouter

from app.api.v1.endpoints import (
    agent,
    auth,
    chat,
    documents,
    formations,
    health,
    memory,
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
