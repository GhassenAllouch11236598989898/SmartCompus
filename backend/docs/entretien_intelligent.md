# Entretien intelligent (SA-77 : SA-78, SA-79, SA-80)

Migrations `0013_interview_question_bank`, `0014_interview_sessions`, `0015_competency_reports`.
Services `app/services/interview_bank.py`, `interviews.py`, `interview_evaluation.py`.

## SA-78 — Banque de questions et critères d'évaluation

Route `/api/v1/entretiens/banque` (personnel d'admission). Écriture : responsable d'entretien et admin pour toute la
banque ; responsables IIT / ISB pour les compétences et questions de leur établissement.

- **Compétences** (`interview_competencies`) : code stable, transverses (établissement NULL) ou propres à un
  établissement. Seed DEMO : motivation, communication (transverses), raisonnement, informatique (IIT), gestion (ISB).
- **Questions** (`interview_questions`) : ouvertes (éléments attendus obligatoires, mots-clés, critères pondérés) ou
  à choix unique (correction automatique). Cohérence garantie en base (`ck_interview_questions_mcq_consistency`,
  `ck_interview_questions_open_has_rubric`).
- **Grille commune** (`GET /grille`) : chaque critère est noté de 0 à 4 ; critères par défaut pertinence (0,4),
  justesse (0,35), clarté (0,25) ; poids normalisés ; niveaux excellent (≥ 80), satisfaisant (≥ 60), à consolider
  (≥ 40), insuffisant.
- Cycle `draft` → `active` → `archived` (historisé). Une question déjà posée n'est plus modifiable
  (409 `question_in_use`) : on l'archive et on en crée une nouvelle, pour que les rapports restent fidèles.

## SA-79 — Entretien interactif

Route `/api/v1/dossiers/me/entretiens` (candidat).

- Accès : préinscription soumise, en examen ou validée pour la formation ; `INTERVIEW_MAX_ATTEMPTS` entretiens
  terminés par formation ; un seul entretien en cours (repris : 200 au lieu de 201).
- Plan figé au démarrage : `INTERVIEW_QUESTIONS_PER_SESSION` questions actives de la formation puis transverses,
  réparties entre compétences, difficulté croissante, tirage reproductible. Moins de 3 questions :
  409 `question_bank_insufficient`.
- Une question à la fois (`POST /{id}/reponses`) ; réponse contrôlée (type, longueur) et non modifiable en base.
- **Relance** (au plus `INTERVIEW_MAX_FOLLOWUPS`) après une réponse ouverte brève ou partielle : formulée par le LLM
  sans révéler les attendus (contrôlé), sinon relance type.
- Durée limitée (`INTERVIEW_DURATION_MINUTES`) : au-delà, `expired` ; abandon possible.
- L'agent (`generate_candidate_quiz`) oriente le candidat connecté vers l'entretien ouvert pour ses formations.

## SA-80 — Évaluation et rapport de compétences

- QCM : 100 ou 0. Question ouverte (réponse et relance évaluées ensemble) : le LLM note chaque critère selon la
  grille, la réponse étant transmise comme donnée délimitée (`as_data`) ; sortie JSON validée (critères connus, notes
  entières 0-4). Repli reproductible par règles (`INTERVIEW_LLM_EVALUATION=false` ou LLM indisponible) : couverture
  des éléments attendus et mots-clés, développement et structure.
- Score question = Σ(poids × note / 4) × 100 ; compétence = moyenne ; note globale INDICATIVE /20.
- Rapport (`competency_reports`) : instantané figé et versionné (points forts, axes de progrès, synthèse, détail par
  question et méthode). Le candidat voit la synthèse (`GET /{id}/rapport`), le personnel le détail
  (`/api/v1/entretiens/rapports`).
- Revue humaine définitive (avis favorable / réservé / défavorable + commentaire, réviseur humain vérifié en base) ;
  réévaluation = nouvelle version tant que le rapport n'est pas revu. Le rapport ne remplace ni l'entretien avec un
  responsable ni la décision d'admission.
