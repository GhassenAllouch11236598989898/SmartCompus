# SmartCampus AI — Backend (epic SA-10 : données, base PostgreSQL et API catalogue)

FastAPI + PostgreSQL 17/pgvector (`pgvector/pgvector:pg17`, configurable via `POSTGRES_IMAGE_TAG`). Ce dépôt couvre le **modèle de données complet** (catalogue, candidatures, documents RAG), la **base PostgreSQL** (rôles à moindre privilège, migrations, données de démo) et l'**API catalogue** (formations, tarifs, conditions d'admission, comparaison).

> Epic **SA-30** (sélection et intégration du LLM) : chatbot multi-tours `/chat/*` et banc d'évaluation des LLM, voir [section 6](#6-chatbot-llm-epic-sa-30).
>
> Epic **SA-39** (documents officiels et RAG) : [section 9](#9-documents-officiels-et-base-de-connaissances-epic-sa-39) ; évaluation de la recherche (SA-57, SA-58) : [section 10](#10-évaluation-de-la-recherche-rag-sa-57-sa-58) ; **agent SmartCampus** LangGraph (SA-61 à SA-63) : [section 11](#11-agent-smartcampus-sa-61-à-sa-63).
>
> Hors périmètre : `/auth/*`, `/me`, `/equivalences`, `/preinscriptions`, `/qcm/*`, `/rendez-vous`, `/dossiers/me`, `/responsable/*`, STT/TTS, emails. Les tables correspondantes existent déjà (préinscriptions et rendez-vous sont créés uniquement par l'exécution d'une action de l'agent validée par un responsable, section 11).

## 1. Démarrage (une commande)

Prérequis : Docker Desktop (avec quelques Go libres sur le disque qui héberge Docker).

```powershell
cd backend
copy .env.example .env        # puis changer les mots de passe et JWT_SECRET_KEY
docker compose up -d --build
```

Au démarrage, le conteneur `api` exécute `alembic upgrade head` puis le seed DEMO (idempotent), et lance uvicorn.

| URL | |
|---|---|
| http://localhost:8000/docs | Swagger (OpenAPI) |
| http://localhost:8000/api/v1/health/ready | API + base |
| `localhost:5434` | PostgreSQL (port hôte configurable : `POSTGRES_HOST_PORT`) |

Obtenir un JWT de développement (l'émission réelle viendra de l'epic Auth) :

```powershell
docker compose exec api python -m scripts.issue_token admin@demo.smartcampus.invalid
```

Les comptes de démo sont listés dans [SEED_DATA_NOTES.md](SEED_DATA_NOTES.md) (mot de passe `Demo2026!`). La collection de requêtes est dans [requests/catalogue.http](requests/catalogue.http).

## 2. Variables d'environnement

Toutes sont décrites dans [.env.example](.env.example). Les principales :

| Variable | Rôle |
|---|---|
| `POSTGRES_SUPERUSER`, `POSTGRES_SUPERUSER_PASSWORD` | superuser, utilisé **uniquement** par le script d'initialisation |
| `SMARTCAMPUS_OWNER_PASSWORD` | rôle `smartcampus_owner` : migrations et seed |
| `SMARTCAMPUS_APP_PASSWORD` | rôle `smartcampus_app` : API (SELECT, INSERT, UPDATE, **sans DELETE ni DDL**) |
| `AI_READONLY_PASSWORD` | rôle `ai_readonly` : outil SQL de l'agent IA (vues `ai_views` seulement) |
| `JWT_SECRET_KEY` | secret HS256 (≥ 32 caractères aléatoires) |
| `CORS_ORIGINS` | origines du frontend Next.js |
| `RUN_MIGRATIONS`, `RUN_SEED` | migrations et seed au démarrage du conteneur |
| `DATABASE_URL`, `MIGRATION_DATABASE_URL`, `AI_READONLY_DATABASE_URL`, `TEST_*` | URLs pour exécuter hors Docker (depuis l'hôte) |

> Le script `docker/postgres/init/01-roles-and-databases.sh` ne s'exécute que sur un **volume vide**. Après un changement de mot de passe : `docker compose down -v` (⚠️ efface les données locales).

## 3. Commandes utiles

```powershell
# Migrations (dans le conteneur ou depuis l'hôte avec le venv)
docker compose exec api alembic upgrade head
docker compose exec api alembic downgrade base
docker compose exec api alembic upgrade head --sql      # SQL généré, sans base

# Seed DEMO (relançable sans doublons)
docker compose exec api python -m seeds.seed

# Régénérer l'ERD et le dictionnaire de données depuis les modèles
docker compose exec api python -m scripts.gen_docs
```

## 4. Tests

Les tests utilisent une **vraie base** `smartcampus_test`, créée par le script d'init. Le `conftest` y joue downgrade → upgrade → downgrade → upgrade, puis lance le seed deux fois pour vérifier l'idempotence. Chaque test tourne dans une transaction annulée, avec le rôle applicatif.

```powershell
# Dans le conteneur
docker compose exec api pytest --cov=app --cov-report=term-missing

# Ou depuis l'hôte (Postgres du compose démarré)
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest --cov=app --cov-report=term-missing
```

La couverture minimale est fixée à 80 % dans `.coveragerc`.

## 5. API catalogue (préfixe `/api/v1`)

| Méthode | Route | Accès |
|---|---|---|
| GET | `/formations` | public (publiées). Filtres : `etablissement`, `type_parcours`, `duree_min`, `duree_max`, `statut`*, `q`, `tri`, `page`, `taille` |
| GET | `/formations/{id}` | public (publiées) ; brouillons visibles dans le périmètre |
| GET | `/formations/{id}/tarifs?annee_academique=2026-2027` | public |
| GET | `/formations/{id}/conditions-admission?annee_academique=…` | public |
| GET | `/formations/comparer?ids=1,2,3` | public (2 à 3 formations) |
| POST | `/formations` | admin, responsable de l'établissement |
| PUT / PATCH | `/formations/{id}` | admin, responsable de l'établissement |
| POST | `/formations/{id}/archiver` | admin, responsable de l'établissement |

\* `statut` ≠ `published` est réservé aux rôles de gestion.

Conventions :
- routes et paramètres de requête en français, champs JSON en anglais `snake_case` ;
- montants en chaîne décimale (`"7500.000"`) ;
- **chaque information renvoie `source` (document, type, version, date) et `updated_at`** ;
- pas de DELETE : une formation s'archive (405 sur DELETE) ;
- erreurs au format `{"error": {"code", "message", "details"}}` ;
- en-tête `X-Response-Time-ms` sur chaque réponse.

## 6. Chatbot LLM (epic SA-30)

Le backend parle à un **LLM open-source** servi par un serveur OpenAI-compatible (Ollama, vLLM, TGI...).
Modèle retenu et justification : [docs/llm_selection.md](docs/llm_selection.md) ; banc de comparaison :
[evaluation/README.md](evaluation/README.md).

```powershell
ollama pull qwen2.5:7b-instruct      # une fois (≈ 4,7 Go)
ollama serve                         # http://localhost:11434/v1
docker compose up -d --build         # l'API joint Ollama via host.docker.internal
docker compose exec api python -m scripts.chat_demo --url http://localhost:8000 --scenario orientation --memoire
```

| Méthode | Route | Rôle |
|---|---|---|
| POST | `/sessions` | (SA-25) ouvre une session visiteur et renvoie `session_token`, à envoyer dans `X-Session-Token` |
| POST | `/chat/messages` | en-tête `X-Session-Token`, corps `{"content": "..."}` : réponse du LLM, langue détectée, mémoire |
| GET | `/chat/messages` | historique de la conversation |
| GET | `/chat/memoire` | profil mémorisé (niveau, section, moyenne, intérêts, préférences, contraintes, projet, formations évoquées) |

À chaque message (SA-36 / SA-37) :

1. détection de la langue : français, tunisien en graphie arabe, Arabizi, mélange (`app/llm/language.py`) ;
2. mise à jour de la **mémoire longue** du candidat (`conversations.memory`, migration 0003) ;
3. prompt = règles (pas d'invention, répondre dans la langue du candidat) + **catalogue publié lu en base**
   (frais, conditions, débouchés, passerelles, sources) + mémoire + **fenêtre des derniers messages** ;
4. appel au LLM. S'il est indisponible : `503 service_unavailable` et rien n'est enregistré ;
5. enregistrement du message, de la réponse (avec leur langue) et de la mémoire.

Les routes `/chat` réutilisent la session visiteur SA-25 (`GuestSession` : 401 si absente, fermée ou expirée ;
chaque message prolonge la session). Le RAG (autre epic) remplacera le contexte catalogue (`app/services/chat_context.py`).

Variables : `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_TIMEOUT_S`, `LLM_TEMPERATURE`, `LLM_MAX_TOKENS`,
`LLM_MEMORY_MAX_MESSAGES`, `LLM_MEMORY_MAX_CHARS`, `LLM_MEMORY_EXTRACTION` (`regles` ou `llm`), `LLM_PROVIDER=fake`
(LLM factice, sans serveur). Requêtes d'exemple : [requests/chat.http](requests/chat.http).

Tests du dialogue (SA-38) : `tests/test_chat_api.py`, `tests/test_dialogue_multitours.py` (LLM factice) ;
avec un vrai LLM : `LLM_LIVE_TESTS=1 pytest -m llm_live -s`.

## 7. Structure

```text
backend/
├── app/
│   ├── llm/             client LLM OpenAI-compatible, détection de langue, prompts, mémoire (SA-30)
│   ├── rag/             extraction PDF/DOCX, découpage, embeddings, base vectorielle pgvector (SA-39)
│   ├── agents/          agent LangGraph : supervisor, outils en liste blanche, garde-fous (SA-61 à SA-63)
│   ├── core/            config, database (engines), security (bcrypt/JWT), errors, ai_sql (garde-fou SQL IA)
│   ├── models/          SQLAlchemy : catalog (SA-12), identity + applications (SA-13), documents (SA-14)
│   ├── schemas/         Pydantic v2 (pagination, sources, formations/tarifs/conditions)
│   ├── repositories/    requêtes SQL (programs, dossier_scope = périmètre des responsables)
│   ├── services/        règles métier (visibilité, RBAC par établissement, archivage, audit)
│   └── api/             deps (JWT/RBAC) + v1/endpoints (health, formations, chat)
├── alembic/versions/    0001 schéma + triggers, 0002 vues ai_views + privilèges, 0003 mémoire des conversations,
│                        … 0006 demandes d'action de l'agent (SA-63)
├── evaluation/          SA-31 : comparaison des LLM ; rag/ : corpus FICTIF et banc d'évaluation RAG (SA-57, SA-58)
├── seeds/seed.py        données DEMO idempotentes
├── docker/              init Postgres (rôles, bases, pgvector) + entrypoint API
├── docs/                erd.md, data_dictionary.md, normalisation.md, security.md, backlog_suggestions.md
├── requests/            collection .http
├── scripts/             gen_docs, issue_token, print_ddl, index_documents + rag_demo (SA-46), sample_documents,
│                        load_rag_corpus (SA-57), agent_demo (SA-61 à SA-63)
├── tests/               pytest (migrations, seed, règles DB, ai_readonly, périmètre, API, plateforme)
├── docker-compose.yml, Dockerfile, .env.example, SEED_DATA_NOTES.md
```

## 8. Documentation

- [docs/erd.md](docs/erd.md) : diagrammes Mermaid (générés)
- [docs/data_dictionary.md](docs/data_dictionary.md) : dictionnaire de données (généré)
- [docs/normalisation.md](docs/normalisation.md) : normalisation et règles en base
- [docs/llm_selection.md](docs/llm_selection.md) : sélection du LLM (SA-31)
- [docs/rag_ingestion.md](docs/rag_ingestion.md) : documents officiels et base de connaissances RAG (SA-39)
- [docs/security.md](docs/security.md) : rôles PostgreSQL, outil SQL de l'IA, données personnelles
- [docs/rag_evaluation.md](docs/rag_evaluation.md) : corpus FICTIF, questions et évaluation de la recherche RAG (SA-57, SA-58)
- [docs/agentic_architecture.md](docs/agentic_architecture.md) : architecture de l'agent LangGraph (SA-61)
- [docs/tool_calling.md](docs/tool_calling.md) : outils de l'agent et appels dynamiques (SA-62)
- [docs/agent_security.md](docs/agent_security.md) : validation humaine des actions, injections, journalisation (SA-63)
- [docs/equivalence_requests.md](docs/equivalence_requests.md) : dossier de demande d'équivalence, pièces et matières (SA-70)
- [docs/equivalence_matching.md](docs/equivalence_matching.md) : correspondance des matières et taux indicatif (SA-71)
- [docs/equivalence_reports.md](docs/equivalence_reports.md) : rapport d'équivalence et décision humaine (SA-72)
- [docs/preinscriptions_rendez_vous.md](docs/preinscriptions_rendez_vous.md) : préinscription, rendez-vous et accompagnement par l'agent (SA-73 à SA-76)
- [docs/entretien_intelligent.md](docs/entretien_intelligent.md) : banque de questions, entretien interactif et rapport de compétences (SA-77 à SA-80)
- [SEED_DATA_NOTES.md](SEED_DATA_NOTES.md) : **données fictives à remplacer**
- [docs/backlog_suggestions.md](docs/backlog_suggestions.md) : idées hors sprint

## 9. Documents officiels et base de connaissances (epic SA-39)

Le responsable importe les documents officiels (PDF / DOCX), les publie et gère leurs versions ; chaque document
est ensuite **indexé** : texte extrait avec ses titres et sections, découpé en passages, vectorisé (bge-m3) et
enregistré dans pgvector. La recherche ne renvoie **que** les passages de documents publiés et autorisés.
Détails, choix et justifications : [docs/rag_ingestion.md](docs/rag_ingestion.md).

| Méthode | Route | Rôle |
|---|---|---|
| POST | `/documents` | importer un PDF/DOCX (brouillon ou publié) — admin, responsable IIT/ISB |
| GET | `/documents`, `/documents/{id}` | lister / consulter (direction : lecture seule) |
| GET | `/documents/{id}/fichier`, `/documents/{id}/versions` | fichier d'origine, historique des versions |
| PATCH | `/documents/{id}` | modifier les informations |
| POST | `/documents/{id}/publier`, `/documents/{id}/versions`, `/documents/{id}/retirer` | publier, nouvelle version, retirer |
| POST | `/documents/{id}/indexer` | extraire, découper, vectoriser, enregistrer (ré-exécutable) |
| GET | `/documents/{id}/passages` | contrôler les passages indexés |

```bash
ollama pull bge-m3                                          # modèle d'embeddings (1024 dimensions)
docker compose exec api python -m scripts.rag_demo          # documents de test + vérification de la recherche
docker compose exec api python -m scripts.index_documents --all      # (ré)indexer tous les documents
docker compose exec api python -m scripts.index_documents --reembed  # revectoriser les passages DEMO du seed
```

## 10. Évaluation de la recherche RAG (SA-57, SA-58)

Corpus **FICTIF** de 12 documents généré à partir du seed : 9 publiés et 3 témoins (version remplacée, brouillon,
note interne). Il est accompagné de 93 questions en français, Arabizi, tunisien et mélange, dont des questions sans
réponse. Métriques : P@K, R@K, Hit@K, MRR, NDCG, abstention et **fuites**.
Détails et résultats : [docs/rag_evaluation.md](docs/rag_evaluation.md).

```bash
docker compose exec api python -m scripts.load_rag_corpus --export /tmp/corpus             # fichiers du corpus, base intacte
docker compose exec api python -m evaluation.rag.run_rag_eval --embeddings fake --quick --limit 20  # essai rapide
docker compose exec api python -m evaluation.rag.run_rag_eval --embeddings configured      # avec bge-m3 (Ollama)
```

Les mesures publiées utilisent des embeddings **factices** (lexicaux), car Ollama est absent du poste de développement.
Elles valident le banc et les règles d'accès : **0 fuite**. En revanche, elles ne mesurent pas la qualité de bge-m3 ;
le seuil de 0,45 reste à recalibrer avec le vrai modèle.

## 11. Agent SmartCampus (SA-61 à SA-63)

Agent **LangGraph** : un Supervisor (intention par règles, repli LLM validé) répartit le travail entre des agents
spécialisés.

- **Information** : catalogue officiel et documents RAG publics.
- **Profil** : mémoire du candidat.
- **Orientation** : recommandations expliquées et enregistrées pour relecture.
- **Action** : propositions de démarches.

Les agents n'appellent que des **outils en liste blanche** (15), avec des arguments validés. Le LLM ne fait que
rédiger la réponse à partir de **faits vérifiés** ; il n'exécute ni SQL, ni Python, ni commande système.

La route `/chat/messages` et le frontend ne sont pas modifiés.

| Méthode | Route | Rôle |
|---|---|---|
| POST | `/agent/messages` | `X-Session-Token` (+ JWT candidat facultatif). Renvoie la réponse, la langue, l'intention, les outils appelés et leur statut, les sources, les recommandations, les actions proposées, la trace du graphe. |
| GET | `/agent/outils` | Description des outils (nom, agent, lecture/écriture, schéma des arguments). |
| GET | `/agent/actions?statut=` | Demandes d'action : celles du périmètre d'un responsable, d'un candidat ou de la session. |
| POST | `/agent/actions/{id}/confirmer` | Confirmation par le **candidat authentifié** depuis la session d'origine. |
| POST | `/agent/actions/{id}/annuler` | Annulation par le propriétaire. |
| POST | `/agent/actions/{id}/valider` | **Responsable humain** de l'établissement (ou responsable d'entretien pour un rendez-vous) : le backend exécute alors l'action. |
| POST | `/agent/actions/{id}/rejeter` | Rejet avec motif obligatoire. |

**Sécurité (SA-63).** Une préinscription ou un rendez-vous passe par les étapes suivantes :
**proposé** par l'agent → **confirmé** par le candidat → **validé** par un responsable → **exécuté** par le backend
(ou `failed` avec motif).

- Un visiteur ne peut rien confirmer.
- Un compte du personnel ne peut pas préparer de démarche via l'agent.
- La base impose un relecteur humain (trigger) et interdit les suppressions.
- Chaque appel d'outil est journalisé dans `audit_log`, sans les valeurs des arguments.
- Les injections, directes ou cachées dans un document, sont signalées et neutralisées.
- Délais par outil et par tour.

```bash
docker compose exec api python -m scripts.agent_demo --fake   # 7 scénarios FR / tunisien / Arabizi, transaction annulée
docker compose exec api python -m scripts.agent_demo          # avec le LLM et les embeddings configurés (Ollama)
docker compose exec api python -m pytest tests/test_agent_graph.py tests/test_agent_tools.py tests/test_agent_api.py \
    tests/test_agent_actions.py tests/test_agent_security.py -q --no-cov
```

Variables : `AGENT_MAX_STEPS`, `AGENT_INTENT_LLM_FALLBACK`, `AGENT_MAX_TOOL_CALLS`, `AGENT_LLM_TOOL_SELECTION`,
`AGENT_TOOL_TIMEOUT_S`, `AGENT_TURN_TIMEOUT_S`, `AGENT_ACTION_TTL_HOURS`. Documentation :
[architecture](docs/agentic_architecture.md), [outils](docs/tool_calling.md), [sécurité](docs/agent_security.md).
