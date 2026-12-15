# Dossier de demande d'équivalence (SA-70)

Ce document décrit l'API qui permet à un candidat connecté de constituer sa demande d'équivalence. Le parcours est le suivant :

1. créer la demande ;
2. déposer ses relevés de notes, diplômes, descriptifs de matières et programmes d'études ;
3. lancer la lecture automatique des matières ;
4. corriger et compléter les données lues ;
5. les valider.

Les matières validées sont les données d'entrée de la comparaison des matières (**SA-71**). Ce ticket ne compare rien, ne produit aucun rapport et ne prend aucune décision : la décision reste humaine (**SA-72**).

Code concerné :

- l'API : `app/api/v1/endpoints/equivalences.py` ;
- les règles métier : `app/services/equivalences.py` ;
- la lecture des matières : `app/services/equivalence_extraction.py` ;
- les schémas : `app/schemas/equivalences.py`.

## 1. Principes

| Sujet | Règle |
|---|---|
| Accès | Rôle `candidate` (JWT). Un visiteur reçoit **401**. Un autre rôle reçoit **403**. Une demande d'un autre candidat reçoit **404**, pour ne pas révéler qu'elle existe. |
| Rattachement | La demande est créée dans le dossier du candidat connecté, pour la campagne **ouverte** de l'établissement de la formation visée. Ce dossier est créé s'il n'existe pas encore. Un candidat ne peut avoir qu'une seule demande en cours par formation visée. |
| Modification | Possible tant que la demande est `submitted` ou `more_info_requested`. Une fois `under_review`, `accepted` ou `rejected`, toute modification renvoie **409 `request_locked`**. Ce ticket ne change jamais le statut d'une demande. |
| Confidentialité | Les pièces sont rangées dans un stockage **privé** distinct (`EQUIVALENCE_STORAGE_DIR`, volume Docker `equivalence_data`), avec un dossier par demande. Elles ne sont jamais enregistrées comme documents officiels ni indexées dans le RAG. |
| Ne rien inventer | Une information absente du document vaut `null`. Les valeurs proposées par le LLM sont toutes vérifiées dans le texte source. |
| Traçabilité | Les valeurs lues dans le document sont figées en base. Les corrections du candidat sont stockées à part. Une matière écartée est conservée. Chaque action est inscrite dans `audit_log`. |

## 2. Endpoints

Préfixe : `/api/v1/dossiers/me/equivalences`. Tous ces endpoints sont documentés dans Swagger, à `/docs`, sous la rubrique « Demandes d'équivalence (candidat) ».

| Méthode | Route | Rôle |
|---|---|---|
| POST | `` | Créer une demande (201) |
| GET | `` | Lister mes demandes |
| GET | `/{request_id}` | Consulter une demande |
| PATCH | `/{request_id}` | Modifier une demande (partiel) |
| POST | `/{request_id}/documents` | Déposer une ou plusieurs pièces du même type (multipart, 201) |
| GET | `/{request_id}/documents` | Lister les pièces et l'état de leur lecture |
| GET | `/{request_id}/documents/{document_id}` | Consulter une pièce |
| GET | `/{request_id}/documents/{document_id}/fichier` | Télécharger une pièce (SHA-256 recontrôlé) |
| POST | `/{request_id}/extraction` | Lire les matières des pièces en attente ou en échec |
| GET | `/{request_id}/matieres` | Consulter les matières. `?inclure_ecartees=true` ajoute les matières écartées. |
| POST | `/{request_id}/matieres` | Ajouter une matière oubliée (201) |
| PATCH | `/{request_id}/matieres/{subject_id}` | Corriger ou compléter une matière |
| DELETE | `/{request_id}/matieres/{subject_id}` | Écarter une matière extraite par erreur (204, la ligne est conservée) |
| POST | `/{request_id}/matieres/validation` | Valider les matières |

### Créer une demande

```json
POST /api/v1/dossiers/me/equivalences
{
  "target_program_id": 3,
  "origin_diploma": "Licence (L2) Informatique",
  "origin_institution": "Faculté des sciences",
  "origin_country": "TN",
  "origin_level": "bac_plus_2",
  "specialty": "Informatique",
  "requested_entry_level": "1ère année cycle ingénieur"
}
```

La réponse contient notamment :

- `id`, `dossier_id`, `status` et `editable` ;
- `target_program`, avec les champs `id`, `code`, `title` et `institution_code` ;
- les champs saisis ;
- `documents_count` et `subjects_count` ;
- `subjects_validated_at` ;
- `review_comment`.

Le corps refuse les champs inconnus (422). La formation visée doit être publiée. Si l'établissement n'a aucune campagne ouverte, la réponse est 409 `no_open_campaign`.

### Déposer des pièces

Le dépôt se fait en `multipart/form-data` :

- `files` : un ou plusieurs fichiers ;
- `document_type` : `transcript` (relevé de notes), `diploma`, `syllabus` (descriptif de matières), `curriculum` (programme d'études) ou `other`.

Le type `identity` est refusé, par minimisation des données : il n'est pas utile à l'équivalence.

Tous les fichiers sont vérifiés **avant** tout enregistrement : si un seul est refusé, aucun n'est enregistré.

| Cas | Réponse |
|---|---|
| Fichier vide | 422 |
| Fichier trop volumineux (`EQUIVALENCE_MAX_UPLOAD_MB`, 10 Mo par défaut) | 422 |
| Type réel autre que PDF ou DOCX (signature du fichier, l'extension est ignorée) | 422 `unsupported_format` |
| PDF corrompu ou sans page | 422 `corrupted_file` |
| PDF protégé par mot de passe | 422 `protected_file` |
| Même fichier déjà déposé pour cette demande, ou deux fois dans le même envoi | 409 `duplicate_document` |
| Plus de `EQUIVALENCE_MAX_DOCUMENTS` pièces (20 par défaut) | 409 `too_many_documents` |
| PDF scanné, sans texte | **accepté**, mais marqué `unreadable` avec le code `ocr_indisponible` (voir section 3) |

Un même fichier déposé par deux candidats est stocké en deux copies distinctes, chacune dans le dossier de sa demande.

État de lecture d'une pièce (`extraction_status`) :

| Valeur | Signification |
|---|---|
| `pending` | Déposée, pas encore lue |
| `succeeded` | Lue (avec ou sans matière trouvée) |
| `failed` | Échec réessayable, par exemple LLM indisponible ou fichier altéré dans le stockage |
| `unreadable` | Aucun texte exploitable |
| `not_applicable` | Pièce sans matières à lire (diplôme, autre justificatif) |

Le rapport `extraction` d'une pièce contient `method`, `subjects_found`, `message`, `pages` et `issues` (code, message, page). Il ne contient aucun texte du document.

### Lancer l'extraction

`POST /{request_id}/extraction` lit les pièces `pending` et `failed`. Les pièces déjà lues ne sont **jamais relues**, pour préserver les corrections du candidat. La réponse contient :

- `documents` : l'état de chaque pièce traitée ;
- `subjects_added` et `subjects_total` ;
- `message` : un message à afficher au candidat.

### Matières

Exemple de matière renvoyée par `GET /matieres` :

```json
{
  "id": 12, "origin": "extracted", "position": 1,
  "name": "Algorithmique et programmation", "code": "INF101", "semester": "S1", "academic_year": "2023-2024",
  "grade": "15.00", "grade_scale": "20.00", "coefficient": "3.00", "credits": "6.00", "hours": "63.00",
  "description": null, "competencies": [],
  "source": {"document_id": 4, "file_name": "releve.pdf", "page": 1,
             "excerpt": "INF101 ; Algorithmique et programmation ; 3 ; 6 ; 63 h ; 14,50"},
  "extracted": {"name": "Algorithmique et programmation", "grade": "14.50", "...": "..."},
  "corrected_fields": ["grade"],
  "missing_fields": ["description", "competencies"],
  "removed": false
}
```

- Les nombres sont renvoyés en chaînes décimales.
- `extracted` contient les valeurs d'origine lues dans le document. Ce champ vaut `null` pour une matière ajoutée à la main (`origin: "manual"`).
- `missing_fields` liste les champs utiles à SA-71 qui sont encore vides.

**Corriger.** `PATCH` ne modifie que les champs envoyés. Envoyer `null` efface une valeur, sauf l'intitulé, qui est obligatoire. La note ne peut pas dépasser le barème, et un champ inconnu est refusé (422).

**Valider.** `POST /matieres/validation` demande au moins une matière retenue (sinon 409 `no_subjects`) et qu'aucune pièce ne soit encore `pending` (sinon 409 `extraction_pending`). La réponse donne `subjects_validated_at`, `subjects_count` et `incomplete`, la liste des matières dont des champs sont encore vides. Toute modification ultérieure (correction, ajout, retrait, nouvelle pièce à lire, extraction) **annule** la validation.

## 3. Lecture des matières (`app/services/equivalence_extraction.py`)

La lecture enchaîne trois étapes.

1. **Texte.** On réutilise l'extraction PDF/DOCX des documents officiels (`app/rag/extraction.py`, SA-44). Les tableaux gardent désormais leurs cellules (`TextBlock.rows`), sans changement pour le RAG.
   - Un PDF **scanné** n'a pas de texte. Aucun OCR n'est installé sur le serveur (pas de Tesseract), donc la pièce est marquée `unreadable` avec ce message : « Document scanné : aucun texte lisible et aucun OCR n'est disponible sur le serveur. Déposez une version numérique (PDF texte ou DOCX) ou ajoutez les matières manuellement. »
   - Une page scannée au milieu d'un PDF texte est signalée par une alerte `ocr_indisponible` portant sur cette page.
2. **Règles**, sans LLM :
   - **Tableaux** dont les en-têtes sont reconnus (Matière/Module/UE/Intitulé, Code, Semestre, Année, Note, Barème, Coefficient, Crédits/ECTS, Volume horaire, Contenu, Compétences/Objectifs) : chaque ligne donne une matière.
     - Le barème est lu dans la cellule (« 14,50/20 ») ou dans l'en-tête (« Note /20 »).
     - Les intertitres « Semestre 1 » et « Année universitaire 2023-2024 » fournissent le contexte.
     - Les lignes de synthèse (Total, Moyenne, Résultat…) sont ignorées.
   - **Rubriques d'un descriptif** : un titre de matière (« INF201 — Programmation orientée objet ») suivi de lignes « Libellé : valeur ». Ces lignes peuvent être des paragraphes, des listes ou un tableau à deux colonnes. Les rubriques sans intérêt pour l'équivalence (évaluation, bibliographie, enseignant…) sont ignorées.
3. **LLM configuré, en repli**, seulement si les règles ne trouvent rien (texte rédigé) :
   - Le texte envoyé est **expurgé** de ce qui n'est pas utile à la lecture des matières :
     - les nom et prénom du candidat ;
     - les lignes d'identité (Nom, Né(e) le, CIN, Passeport, Matricule, Adresse, Téléphone, « Étudiant : … ») ;
     - les courriels ;
     - les numéros longs.
   - Le texte est encadré comme une **donnée** (`as_data`, SA-63), et la température vaut 0.
   - La réponse JSON est validée par Pydantic (`SubjectValues`). Ensuite, chaque valeur est **vérifiée dans le texte source** :
     - une matière dont l'intitulé est introuvable est écartée ;
     - un code, un nombre, une année ou un semestre absents du document reviennent à `null` ;
     - un contenu ou une compétence dont moins de 70 % des mots figurent dans le document est retiré.
   - Si le LLM est indisponible, la pièce passe en `failed`, avec un message et la possibilité de relancer. Une réponse illisible donne aussi `failed`.
   - Le repli se désactive avec `EQUIVALENCE_LLM_EXTRACTION=false`.

Les nombres ne sont jamais arrondis : une valeur à plus de deux décimales n'est pas retenue. Le semestre est normalisé au format `S<n>` et l'année universitaire au format `AAAA-AAAA`. Chaque matière garde sa **page** (PDF, ou DOCX quand les sauts de page sont connus) et un **passage source** de 300 caractères au plus.

## 4. Base de données (migration `0008_equivalence_subjects`)

Les tables `equivalence_requests` et `equivalence_documents` sont réutilisées. La migration ajoute :

- `equivalence_document_type` : la valeur `curriculum`. PostgreSQL ne sait pas retirer une valeur d'énumération, donc elle reste après un retour arrière ; la migration l'ajoute avec `IF NOT EXISTS` pour rester rejouable.
- `equivalence_documents` : les colonnes `extraction_status` (type `equivalence_extraction_status`, défaut `pending`), `extraction_report` (JSONB, sans contenu du document) et `extracted_at`.
- `equivalence_requests` : la colonne `subjects_validated_at`.
- La table **`equivalence_subjects`** :
  - les colonnes `equivalence_request_id`, `document_id` (`NULL` pour une matière saisie), `origin` (`extracted` ou `manual`) et `position` ;
  - les valeurs **courantes** de la matière : `name`, `code`, `semester`, `academic_year`, `grade`, `grade_scale`, `coefficient`, `credits`, `hours`, `description` et `competencies` (TEXT[]) ;
  - la source : `source_page` et `source_excerpt` ;
  - les valeurs **d'origine** lues dans le document : `extracted_data` (JSONB) ;
  - `corrected_fields` et `removed_at`.

Contraintes de `equivalence_subjects` :

- intitulé non vide ;
- note, barème, coefficient, crédits et heures positifs ;
- note inférieure ou égale au barème ;
- cohérence entre l'origine et les données : `extracted` ⇔ `extracted_data` et `document_id` renseignés.

Triggers :

- `set_updated_at` et `prevent_delete` (réutilisés) ;
- **`freeze_extracted_data`** : `extracted_data`, `origin` et `document_id` ne peuvent plus être modifiés.

Droits : `smartcampus_app` a SELECT, INSERT et UPDATE (pas de DELETE) ; `ai_readonly` n'a aucun accès.

Pour SA-71 : la migration suivante sera **0009**. Les données à comparer sont les lignes de `equivalence_subjects` où `removed_at IS NULL`, pour une demande dont `subjects_validated_at` est renseigné.

## 5. Audit

Les actions suivantes sont inscrites dans `audit_log`, avec `actor_type = 'user'` et `entity_type = 'equivalence_requests'` :

- `equivalence.create`, avec le dossier et la formation ;
- `equivalence.update`, avec les champs modifiés ;
- `equivalence.document_upload`, avec la pièce, son type, sa taille et son format ;
- `equivalence.extraction`, avec l'état de chaque pièce et le nombre de matières ;
- `equivalence.subject_add`, `equivalence.subject_update` (champs modifiés), `equivalence.subject_remove` et `equivalence.subjects_validate`.

Le journal ne contient ni le contenu des documents, ni les notes, ni les intitulés.

## 6. Configuration

| Variable | Défaut | Rôle |
|---|---|---|
| `EQUIVALENCE_STORAGE_DIR` | `storage/equivalences` (Docker : `/app/storage/equivalences`, volume `equivalence_data`) | Stockage privé des pièces |
| `EQUIVALENCE_MAX_UPLOAD_MB` | 10 | Taille maximale d'un fichier |
| `EQUIVALENCE_MAX_DOCUMENTS` | 20 | Nombre maximal de pièces par demande |
| `EQUIVALENCE_LLM_EXTRACTION` | true | Repli LLM quand les règles ne reconnaissent rien |
| `EQUIVALENCE_LLM_MAX_TOKENS` | 3072 | Longueur maximale de la réponse du LLM pour une partie du document |
| `EQUIVALENCE_LLM_MAX_WINDOWS` | 6 | Nombre maximal de parties d'environ 5 000 caractères envoyées au LLM pour une pièce. Au-delà, l'alerte `document_tronque` est levée. |

## 7. Tests

| Fichier | LLM | Contenu |
|---|---|---|
| `tests/test_equivalence_extraction.py` | **simulé** (`FakeLLMClient`) | Règles (relevé PDF tabulaire, descriptif DOCX, tableau à deux colonnes), valeurs manquantes à `null`, normalisations, PDF scanné et PDF protégé, repli LLM avec valeurs inventées écartées, texte expurgé, échec et réponse invalide du LLM |
| `tests/test_equivalence_api.py` | **simulé** | Création, refus des visiteurs et des autres rôles, accès aux demandes d'autres candidats, demande verrouillée, dépôt PDF et DOCX, fichiers invalides, corrompus, trop gros ou en double, confidentialité (hors RAG), extraction structurée, informations manquantes, échec puis relance, scan, fichier altéré, correction, ajout, retrait et validation, données d'origine figées, droits SQL, persistance après redémarrage, Swagger |
| `tests/test_equivalence_api.py::test_real_llm_extracts_prose_curriculum_without_inventing` | **réel**, lancé seulement avec `LLM_LIVE_TESTS=1` | Programme d'études rédigé, lu par le modèle configuré (qwen2.5:7b-instruct via Ollama) : aucune note ni aucun barème inventés |

## 8. Limites

- **Pas d'OCR** : les scans sont signalés, pas lus. Pour ajouter un OCR, il faudrait installer Tesseract dans l'image ; pymupdf sait alors produire une couche texte.
- La lecture est **synchrone**, dans la requête. Avec le repli LLM, une longue pièce peut prendre plusieurs dizaines de secondes, environ 100 s pour le test réel avec qwen2.5:7b sur CPU. Une file de traitement serait à prévoir si les volumes augmentent.
- Les règles couvrent les présentations courantes : tableaux avec en-têtes, et rubriques « Libellé : valeur ». Une mise en page très libre passe par le LLM, ou par une saisie manuelle.
- Suite du parcours : comparaison au programme officiel ([equivalence_matching.md](equivalence_matching.md), SA-71), puis rapport et décision humaine, avec consultation des pièces par le responsable ([equivalence_reports.md](equivalence_reports.md), SA-72).
