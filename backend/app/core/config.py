"""Configuration centralisée (lue depuis les variables d'environnement / .env)."""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "SmartCampus AI API"
    environment: str = "development"

    # Connexion de l'API (rôle applicatif à droits limités : pas de DDL, pas de DELETE).
    database_url: str = "postgresql+psycopg://smartcampus_app:change_me_app@localhost:5434/smartcampus"
    # Connexion propriétaire du schéma : migrations Alembic et seed uniquement.
    migration_database_url: str = "postgresql+psycopg://smartcampus_owner:change_me_owner@localhost:5434/smartcampus"
    # Connexion de l'outil SQL de l'agent IA (schéma ai_views en lecture seule).
    ai_readonly_database_url: str = "postgresql+psycopg://ai_readonly:change_me_ai@localhost:5434/smartcampus"
    ai_sql_max_rows: int = Field(default=100, ge=1, le=1000)
    ai_sql_statement_timeout_ms: int = Field(default=3000, ge=100, le=30000)

    # JWT minimal (émission hors périmètre SA-10 : voir scripts/issue_token.py).
    jwt_secret_key: str = "dev-only-change-me-please-32-chars-min"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60

    cors_origins: str = "http://localhost:3000"
    
    # SA-25 : durée de vie d'une session visiteur, comptée depuis la dernière activité.
    guest_session_ttl_hours: int = Field(default=24, ge=1, le=720)
    # SA-26 : nombre de messages récents renvoyés au LLM comme mémoire de la conversation.
    conversation_memory_max_messages: int = Field(default=20, ge=1, le=200)
    # Dimension des embeddings pgvector (doit correspondre au modèle choisi par l'équipe RAG).
    embedding_dim: int = 1024

    # --- Documents officiels (epic SA-39) : fichiers importés (SA-42), stockés hors base, par SHA-256.
    documents_storage_dir: str = "storage/documents"
    documents_max_upload_mb: int = Field(default=20, ge=1, le=200)

    # --- Embeddings (SA-45) : serveur OpenAI-compatible (Ollama par défaut). Modèle multilingue adapté au
    # français, de dimension embedding_dim (bge-m3 : 1024). Choix justifié dans docs/rag_ingestion.md.
    embedding_provider: Literal["openai_compatible", "fake"] = "openai_compatible"
    embedding_base_url: str = "http://localhost:11434/v1"
    embedding_model: str = "bge-m3"
    embedding_api_key: str | None = None
    embedding_timeout_s: float = Field(default=120.0, gt=0, le=600)
    embedding_batch_size: int = Field(default=16, ge=1, le=256)
    embedding_document_prefix: str = ""  # ex. "passage: " pour les modèles e5 (bge-m3 : aucun préfixe)
    embedding_query_prefix: str = ""     # ex. "query: " pour les modèles e5
    # Découpage des documents en passages (SA-45), en caractères (~4 caractères par token en français).
    rag_chunk_max_chars: int = Field(default=1200, ge=300, le=8000)
    rag_chunk_overlap_chars: int = Field(default=150, ge=0, le=1000)
    rag_chunk_min_chars: int = Field(default=200, ge=0, le=2000)
    # Synchronisation automatique documents -> base vectorielle (SA-49) : worker en arrière-plan.
    sync_worker_interval_s: int = Field(default=30, ge=5, le=3600)
    sync_worker_batch_size: int = Field(default=20, ge=1, le=500)
    # Recherche RAG (SA-53) : nombre de passages retenus, score minimal de similarité (0 à 1), diversité.
    rag_top_k: int = Field(default=5, ge=1, le=20)
    rag_min_score: float = Field(default=0.45, ge=0.0, le=1.0)
    rag_max_passages_per_document: int = Field(default=3, ge=1, le=20)
    # SA-58 : mode de recherche (vector = pgvector seul ; hybrid = pgvector + plein texte fusionnés par RRF) et
    # enrichissement des questions en dialecte. Valeurs par défaut inchangées tant que les mesures bge-m3 réelles
    # n'ont pas montré de gain (docs/rag_evaluation.md).
    rag_search_mode: Literal["vector", "hybrid"] = "vector"
    rag_query_expansion: bool = False
    rag_hybrid_rrf_k: int = Field(default=60, ge=1, le=1000)
    # --- LLM (epic SA-30) : serveur OpenAI-compatible (Ollama, vLLM, TGI...). Choix du modèle : docs/llm_selection.md
    llm_provider: Literal["openai_compatible", "fake"] = "openai_compatible"
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "qwen2.5:7b-instruct"
    llm_api_key: str | None = None
    llm_timeout_s: float = Field(default=60.0, gt=0, le=600)
    llm_temperature: float = Field(default=0.3, ge=0, le=2)
    llm_max_tokens: int = Field(default=512, ge=16, le=8192)
    # Mémoire conversationnelle (SA-37) : fenêtre d'historique envoyée au LLM + profil candidat mémorisé.
    llm_memory_max_messages: int = Field(default=12, ge=2, le=100)
    llm_memory_max_chars: int = Field(default=6000, ge=500, le=100_000)
    llm_memory_extraction: Literal["regles", "llm"] = "regles"
    chat_message_max_chars: int = Field(default=2000, ge=50, le=10_000)
    # --- Agent (SA-61) : orchestration LangGraph de POST /agent/messages (docs/agentic_architecture.md).
    # Nombre maximal d'étapes du graphe (protection contre les boucles) ; repli LLM pour classer l'intention
    # quand les règles ne suffisent pas.
    agent_max_steps: int = Field(default=12, ge=4, le=50)
    agent_intent_llm_fallback: bool = True
    # --- Appel d'outils (SA-62, docs/tool_calling.md) : nombre maximal d'appels d'outils par tour ; sélection des
    # outils par le LLM (JSON validé) quand l'intention n'a pas été reconnue par les règles.
    agent_max_tool_calls: int = Field(default=8, ge=1, le=20)
    agent_llm_tool_selection: bool = True
    # --- Sécurité des actions (SA-63, docs/agent_security.md) : durée maximale d'un outil et d'un tour (au-delà :
    # résultat écarté / étapes restantes abandonnées) ; validité d'une demande d'action non validée.
    agent_tool_timeout_s: float = Field(default=30.0, gt=0, le=300)
    agent_turn_timeout_s: float = Field(default=120.0, gt=0, le=600)
    agent_action_ttl_hours: int = Field(default=72, ge=1, le=720)
    # --- Demandes d'équivalence (SA-70, docs/equivalence_requests.md) : pièces PRIVÉES des candidats, rangées hors du
    # stockage des documents officiels (jamais indexées dans le RAG) ; taille et nombre de pièces par demande ; repli
    # LLM pour structurer les matières quand les règles (tableaux, rubriques) ne reconnaissent rien.
    equivalence_storage_dir: str = "storage/equivalences"
    equivalence_max_upload_mb: int = Field(default=10, ge=1, le=100)
    equivalence_max_documents: int = Field(default=20, ge=1, le=100)
    equivalence_llm_extraction: bool = True
    equivalence_llm_max_tokens: int = Field(default=3072, ge=256, le=16384)
    equivalence_llm_max_windows: int = Field(default=6, ge=1, le=50)
    # --- Correspondance des matières (SA-71, docs/equivalence_matching.md) : pondérations des critères (normalisées
    # sur les critères disponibles), calibration des similarités cosinus (mesurée sur bge-m3 : matières sans rapport
    # 0,45-0,63, matières proches 0,78-0,80 ; compétences : preuves pertinentes 0,69-0,85, sans rapport 0,47-0,51),
    # seuils des catégories, système de crédits comparable.
    equivalence_weight_content: float = Field(default=0.40, ge=0, le=1)
    equivalence_weight_competencies: float = Field(default=0.30, ge=0, le=1)
    equivalence_weight_credits: float = Field(default=0.15, ge=0, le=1)
    equivalence_weight_hours: float = Field(default=0.15, ge=0, le=1)
    equivalence_similarity_floor: float = Field(default=0.62, ge=0, lt=1)
    equivalence_similarity_ceiling: float = Field(default=0.85, gt=0, le=1)
    equivalence_pairing_threshold: float = Field(default=0.25, ge=0, le=1)
    equivalence_competency_floor: float = Field(default=0.55, ge=0, lt=1)
    equivalence_competency_ceiling: float = Field(default=0.75, gt=0, le=1)
    equivalence_title_threshold: float = Field(default=0.3, ge=0, le=1)
    equivalence_competency_threshold: float = Field(default=0.5, ge=0, le=1)
    equivalence_strong_threshold: float = Field(default=0.75, ge=0, le=1)
    equivalence_partial_threshold: float = Field(default=0.5, ge=0, le=1)
    equivalence_min_information: float = Field(default=0.45, ge=0, le=1)
    equivalence_max_group_size: int = Field(default=3, ge=1, le=10)
    # Pays dont les crédits sont dans le même système que les programmes officiels (LMD tunisien) ; ailleurs, les
    # crédits ne sont pas comparés faute de règle de conversion validée (codes ISO séparés par des virgules).
    equivalence_credit_countries: str = "TN"
    equivalence_llm_review: bool = True
    equivalence_llm_max_reviews: int = Field(default=5, ge=0, le=50)

    # --- Préinscription (SA-74, docs/preinscriptions_rendez_vous.md) : nombre maximal de vœux en cours par dossier.
    preinscription_max_choices: int = Field(default=3, ge=1, le=10)
    # --- Rendez-vous (SA-75) : délai minimal avant un créneau pour réserver / reporter / annuler (heures) ; rappel
    # in-app programmé avant le rendez-vous (heures) ; nombre maximal de reports par rendez-vous.
    appointment_min_lead_hours: int = Field(default=24, ge=0, le=720)
    appointment_reminder_hours: int = Field(default=24, ge=1, le=720)
    appointment_max_reschedules: int = Field(default=2, ge=0, le=10)
    # SA-79 / SA-80 — entretien intelligent
    interview_questions_per_session: int = Field(default=6, ge=3, le=20)
    interview_duration_minutes: int = Field(default=45, ge=10, le=240)
    interview_max_followups: int = Field(default=2, ge=0, le=10)
    interview_max_attempts: int = Field(default=2, ge=1, le=10)
    interview_llm_evaluation: bool = True  # False = évaluation par règles uniquement (reproductible, hors ligne)

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
