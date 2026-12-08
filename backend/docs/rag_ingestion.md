# Documents officiels et base de connaissances RAG (epic SA-39)

Stories **SA-40** (gérer et publier les documents officiels) et **SA-43** (préparer les documents pour la recherche
intelligente) — tâches SA-41, SA-42, SA-44, SA-45, SA-46. La synchronisation automatique (story SA-47) et la
recherche utilisée par l'agent (SA-53 à SA-55) s'appuient sur ce qui est décrit ici.

## 1. Vue d'ensemble

```mermaid
flowchart LR
    R[Responsable / admin] -- "POST /documents (PDF, DOCX)" --> API
    API -- "fichier rangé par SHA-256" --> S[(Stockage fichiers<br/>volume documents_data)]
    API -- "titre, catégorie, formation,<br/>version, statut, lien fichier" --> PG[(PostgreSQL<br/>source_documents)]
    API -- "POST /documents/{id}/indexer" --> X[SA-44 Extraction<br/>titres, sections, tableaux]
    X --> C[SA-45 Découpage<br/>passages + source]
    C --> E[SA-45 Embeddings<br/>bge-m3 via Ollama]
    E --> V[(SA-46 pgvector<br/>document_chunks)]
    V -- "recherche filtrée :<br/>publiés + autorisés" --> A[Agent IA SA-53]
```

| Étape | Code | Tâche |
|---|---|---|
| API de gestion | `app/api/v1/endpoints/documents.py`, `app/services/documents.py` | SA-41 |
| Fichiers + informations en base | `app/core/storage.py`, migration `0004_official_documents` | SA-42 |
| Extraction du texte | `app/rag/extraction.py` | SA-44 |
| Découpage + embeddings | `app/rag/chunking.py`, `app/rag/embeddings.py` | SA-45 |
| Base vectorielle + indexation | `app/rag/vector_store.py`, `app/services/document_indexing.py` | SA-46 |

## 2. Cycle de vie d'un document (SA-41)

```mermaid
stateDiagram-v2
    [*] --> draft : import (POST /documents)
    draft --> active : publier
    active --> superseded : nouvelle version publiée
    draft --> archived : retirer
    active --> archived : retirer
    superseded --> archived : retirer
```

- **Aucune suppression physique** (`DELETE` répond 405) : un document se *retire* et reste consultable.
- Chaque changement de statut est historisé (`status_history`, trigger `log_status_change`, avec l'auteur) et chaque
  action est tracée dans `audit_log` (`document.create`, `document.update`, `document.publish`,
  `document.new_version`, `document.withdraw`, `document.index`).
- **Versions** : `POST /documents/{id}/versions` crée une nouvelle version liée à la précédente
  (`previous_version_id`, lignée linéaire garantie par une contrainte `UNIQUE`). Quand elle est publiée, l'ancienne
  version passe automatiquement en `superseded`. On ne peut créer une version qu'à partir de la plus récente.
- Les informations d'une version remplacée ou retirée sont figées ; la version d'un document publié ne change pas
  (il faut publier une nouvelle version).

### Comptes autorisés

| Rôle | Lecture | Écriture |
|---|---|---|
| admin | tous les documents | tous, y compris les documents transverses (sans établissement) |
| responsable IIT / ISB | son établissement + documents transverses | documents de son établissement |
| direction | tous les documents | — (lecture seule) |
| candidat, visiteur, responsable entretien | — | — |

Un document hors du périmètre de lecture répond **404** (son existence n'est pas révélée).

### Routes (`/api/v1/documents`)

| Méthode | Route | Rôle |
|---|---|---|
| POST | `/documents` | Importer un PDF/DOCX (multipart) : brouillon, ou publié avec `publish=true` |
| GET | `/documents` | Lister (filtres `etablissement`, `formation`, `categorie`, `statut`, `visibilite`, `q`, pagination) |
| GET | `/documents/{id}` | Informations, fichier, versions, extraction, nombre de passages, dernière indexation |
| GET | `/documents/{id}/fichier` | Télécharger le fichier d'origine (SHA-256 revérifié) |
| GET | `/documents/{id}/versions` | Historique des versions de la lignée |
| PATCH | `/documents/{id}` | Modifier titre, catégorie, établissement, formation, langue, date, visibilité |
| POST | `/documents/{id}/publier` | Publier |
| POST | `/documents/{id}/versions` | Importer une nouvelle version |
| POST | `/documents/{id}/retirer` | Retirer |
| POST | `/documents/{id}/indexer` | Extraire, découper, vectoriser et enregistrer dans pgvector |
| GET | `/documents/{id}/passages` | Contrôler les passages indexés |

Exemples prêts à l'emploi : [requests/documents.http](../requests/documents.http).

## 3. Fichiers et informations (SA-42)

- Le **type réel** est détecté par la signature du fichier (`%PDF-`, archive DOCX contenant `word/document.xml`),
  jamais par l'extension : un fichier texte renommé en `.pdf` est refusé (422). Taille maximale :
  `DOCUMENTS_MAX_UPLOAD_MB` (20 Mo par défaut).
- Le fichier est rangé hors base sous son empreinte : `storage/documents/ab/<sha256>.pdf` (volume Docker
  `documents_data`). Le nom donné par l'utilisateur n'entre jamais dans le chemin ; l'écriture est atomique.
- PostgreSQL (`source_documents`) conserve : titre, catégorie (`doc_type`), établissement, **formation associée**
  (`program_id`), version, **statut de publication** et dates (`published_at`, `archived_at`), visibilité, nom
  d'origine, type MIME, taille, auteur de l'import, et le **lien** vers le fichier : `uri = storage://<clé>` +
  `content_hash` (SHA-256, unique : un même fichier ne peut pas être importé deux fois).
- À chaque lecture (téléchargement, indexation), le SHA-256 est recalculé : un fichier modifié sur le disque est
  détecté (`500 file_integrity_error`).

## 4. Extraction du texte (SA-44)

Le texte est restitué en blocs ordonnés (titre + niveau, paragraphe, élément de liste, tableau) avec leur page.

| | DOCX | PDF |
|---|---|---|
| Titres | styles Word « Titre 1..9 » / « Heading 1..9 » (et styles dérivés), niveau hiérarchique, paragraphe court en gras | police ≥ 115 % du corps du texte, ou courte ligne en gras (documents Word exportés) |
| Listes | styles de liste, numérotation Word | puces et numéros en début de ligne |
| Tableaux | lignes « En-tête : valeur ; … » | idem, cellules découpées refusionnées, tableaux sur plusieurs pages recollés avec leurs en-têtes |
| Nettoyage | sommaire ignoré | en-têtes / pieds de page répétés et numéros de page retirés, césures et ligatures réparées |

**Documents signalés** (`extraction_status` + `extraction_report` + `sync_logs`) :

| Statut | Cas | Conséquence |
|---|---|---|
| `ok` | tout le texte a été lu | indexé |
| `partial` | page scannée sans texte, texte illisible (police sans table Unicode), zone de texte Word non lue | indexé, avertissements visibles (code + page) |
| `unreadable` | scan sans OCR, PDF protégé par mot de passe, fichier corrompu, aucun texte exploitable | **rien n'est indexé**, traitement `failed` avec la raison |

L'OCR des documents scannés n'est pas fait : ils sont signalés pour être remplacés par une version texte.

## 5. Découpage en passages (SA-45)

Stratégie **« par sections, puis par taille »** :

1. les titres forment le chemin de section (`Admission > Pièces à fournir`) ; **un passage ne mélange jamais deux
   sections**, ce qui rend la citation de la source précise ;
2. dans une section, les blocs sont regroupés jusqu'à **1 200 caractères** (~300 tokens) : assez pour répondre à
   une question, assez court pour rester ciblé et lisible quand il est cité ;
3. un paragraphe trop long est coupé en fin de phrase, un tableau entre deux lignes (jamais au milieu d'un mot ou
   d'une ligne) ;
4. **recouvrement de 150 caractères** (phrases entières, ou la dernière ligne de tableau) entre deux passages
   consécutifs d'une même section, pour ne pas perdre une information à cheval ;
5. un reste de moins de 200 caractères est rattaché au passage précédent.

Chaque passage garde ses **informations de source** (`document_chunks.metadata`) : document, version, catégorie,
établissement, formation, chemin de section, pages, paramètres du découpage. Le texte envoyé au modèle
d'embeddings commence par un court en-tête de contexte (document, établissement, formation, section) : un passage
isolé reste compréhensible. Paramètres : `RAG_CHUNK_MAX_CHARS`, `RAG_CHUNK_OVERLAP_CHARS`, `RAG_CHUNK_MIN_CHARS`.

Sur la description du projet (PDF Word de 4 pages) : 16 passages de 230 à 1 300 caractères, 10 titres repérés,
5 tableaux reconstruits (`python -m scripts.index_documents --file description.pdf` pour le vérifier).

## 6. Modèle d'embeddings (SA-45)

**Retenu : BAAI `bge-m3`**, servi en local par Ollama (`ollama pull bge-m3`, 1,2 Go).

| Critère | bge-m3 | Pourquoi c'est important ici |
|---|---|---|
| Langues | multilingue (100+ langues), bon en français, gère l'arabe | documents en français, questions parfois en arabe / dialecte |
| Dimension | 1024 | identique à la colonne `vector(1024)` créée en SA-14 : aucune migration |
| Contexte | 8 192 tokens | les passages (~300 tokens) et leur en-tête ne sont jamais tronqués |
| Préfixe de requête | aucun | pas de règle « query: / passage: » à respecter (contrairement aux modèles e5) |
| Licence / hébergement | MIT, local (Ollama, comme le LLM) | aucune donnée envoyée à un service externe |

Alternatives écartées : `multilingual-e5-large` (1024 dim. mais 512 tokens de contexte et préfixes obligatoires),
modèles uniquement français (pas d'arabe), `nomic-embed-text` (768 dim. : nouvelle migration nécessaire),
API payantes (documents envoyés hors de l'établissement). Le client est compatible OpenAI : changer de serveur ou
de modèle = `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` (+ `EMBEDDING_QUERY_PREFIX` pour un modèle e5), à condition
de garder la dimension `EMBEDDING_DIM`. Un modèle de dimension différente est refusé avec un message explicite.

Les vecteurs sont normalisés (norme 1) et le nom du modèle est enregistré sur chaque passage.

## 7. Base de données vectorielle (SA-46)

- `document_chunks.embedding vector(1024)` + index **HNSW cosinus** (`m = 16`, `ef_construction = 64`) ; à la
  recherche, `hnsw.ef_search = 100` et, avec pgvector ≥ 0.8, `hnsw.iterative_scan` pour que les filtres SQL ne
  fassent jamais perdre de résultats. Score = 1 − distance cosinus.
- **Indexation ré-exécutable** : ré-indexer un document remplace ses passages (aucun doublon). Chaque exécution est
  tracée dans `sync_jobs` (ingest / reindex, statut, durée, nombre de passages, erreur) et `sync_logs`.
- Un **brouillon peut être indexé à l'avance** : ses passages ne sortent qu'une fois le document publié.

### Règle vérifiée : seuls les documents publiés et autorisés sont renvoyés

`search_chunks()` (base de SA-53) ne renvoie un passage que si :

1. son document est **publié** (`status = 'active'`) — jamais un brouillon, une version remplacée ou un document retiré ;
2. il est **autorisé** pour le public visé — pour l'agent face aux candidats (`audience = public`) : document de
   visibilité `public` et formation rattachée publiée ; les équipes (`audience = staff`) voient aussi les documents
   `internal` ;
3. il a été vectorisé avec le **modèle courant** (des vecteurs de modèles différents ne sont pas comparables).

Preuves :

- `tests/test_rag_indexing_search.py` : un document dans chaque état (publié IIT / ISB / transverse, interne,
  brouillon, retiré, ancienne version, formation non publiée) est indexé puis recherché ; seuls les documents
  autorisés ressortent (vérifié à la main : si l'on retire l'un des filtres, ces tests échouent) ;
- `python -m scripts.rag_demo` : importe un corpus de test **fictif (DEMO)** dans tous ces états, l'indexe, pose des
  questions de candidats et échoue si un passage non autorisé ressort. Exemple : à la question sur les frais de la
  licence, seule la brochure publiée (5 900 TND) répond — jamais l'ancienne version (5 500 TND) ni le projet de
  tarifs en brouillon (6 500 TND).

## 8. Commandes

```bash
# Ollama sur la machine (comme pour le LLM) :
ollama pull bge-m3

# Tests (aucun serveur d'embeddings nécessaire : vecteurs factices déterministes)
docker compose exec api pytest tests/test_documents_api.py tests/test_document_storage.py \
    tests/test_rag_extraction.py tests/test_rag_chunking.py tests/test_rag_embeddings.py \
    tests/test_rag_indexing_search.py

# Documents de test + vérification de la recherche (ajouter --fake-embeddings sans Ollama)
docker compose exec api python -m scripts.rag_demo

# (Ré)indexer un document, tous les documents, ou revectoriser les passages DEMO du seed
docker compose exec api python -m scripts.index_documents --document-id 6
docker compose exec api python -m scripts.index_documents --all
docker compose exec api python -m scripts.index_documents --reembed

# Aperçu d'un fichier local (extraction + découpage, rien n'est écrit)
python -m scripts.index_documents --file chemin/vers/brochure.pdf
```

## 9. Suite : ce qui revient aux autres tâches

| Tâche | À faire | Point d'appui |
|---|---|---|
| SA-48 | table des changements de documents (ajout, modification, retrait) | `status_history`, `audit_log` déjà alimentés |
| SA-49 | traitement automatique en arrière-plan + suivi (en attente / en cours / terminé / échoué) | appeler `index_document(db, document, ..., job=job)` avec le `SyncJob` du worker |
| SA-50 | mise à jour à la modification, suppression des passages d'un document retiré, relance sans doublon | `replace_document_chunks` est déjà idempotent ; les passages retirés sont déjà exclus de la recherche |
| SA-53 | recherche pour l'agent (seuil, nombre de passages) | `search_chunks(..., audience=Audience.public)` |
| SA-55 | réponse avec sources | `ChunkHit` : titre, version, section, page du passage |
| SA-92 | écran de gestion des documents et suivi de l'indexation | routes ci-dessus, `last_indexing`, `extraction_status` |
