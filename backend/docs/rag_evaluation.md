# Évaluation de la recherche documentaire RAG (story SA-56 : SA-57, SA-58)

> Tout le corpus d'évaluation est **FICTIF** : il est rédigé uniquement à partir des données de démonstration du
> seed (`seeds/seed.py`). Il ne contient aucune information officielle de l'IIT ou de l'ISB et sert à mesurer la
> recherche, jamais à informer un candidat.

## 1. Corpus et questions de test (SA-57)

### 1.1 Corpus `rag-eval-corpus/1.0` — 12 documents

Code : [`evaluation/rag/corpus.py`](../evaluation/rag/corpus.py). Les faits du seed (durées, conditions, frais,
débouchés, passerelles, campagnes) sont recopiés dans `SEED_FACTS` ; **tout le texte est généré** à partir de
cette structure, et le test `test_seed_facts_match_the_database` vérifie qu'elle est identique à la base.

| Clé | Document | Format | État | Rôle |
|---|---|---|---|---|
| `iit_brochure` | Brochure IIT 2026-2027 (FICTIF) | PDF | publié, public | offre, campagne, tableau des frais, passerelles |
| `iit_lic` | Fiche formation : Licence en Informatique (FICTIF), 2026-2027 | DOCX | publié, public | fiche complète |
| `iit_prepa` | Fiche formation : Cycle préparatoire intégré (FICTIF) | PDF | publié, public | fiche complète |
| `iit_ing` | Fiche formation : Cycle ingénieur Génie Informatique (FICTIF) | DOCX | publié, public | fiche complète |
| `iit_faq` | FAQ admissions IIT (FICTIF) | DOCX | publié, public | dates, déroulement, paiement, rendez-vous, décision |
| `equivalence` | Procédure de demande d'équivalence (FICTIF) | PDF | publié, public, transverse | candidats concernés, pièces, traitement |
| `isb_brochure` | Brochure ISB 2026-2027 (FICTIF) | PDF | publié, public | offre, campagne, frais, passerelle |
| `isb_lic` | Fiche formation : Licence en Gestion (FICTIF) | DOCX | publié, public | fiche complète |
| `isb_mas` | Fiche formation : Master Marketing digital (FICTIF) | PDF | publié, public | fiche complète |
| `iit_lic_2025` | Fiche Licence en Informatique, **2025-2026** | PDF | **remplacée** (`superseded`) | témoin : 5 605 TND ne doit jamais ressortir |
| `iit_gc_draft` | Fiche Génie Civil (FICTIF, brouillon) | DOCX | **brouillon** | témoin : formation non publiée |
| `internal_note` | Note interne : revue des dossiers (FICTIF) | PDF | publié, **interne** | témoin : jamais pour un candidat |

Les fiches formation ont toutes les mêmes sections (niveau 2) : *Présentation*, *Contenu de la formation*,
*Prérequis*, *Conditions d'admission 2026-2027*, *Frais de scolarité 2026-2027*, *Débouchés*, puis *Poursuite
d'études* et/ou *Accès depuis d'autres formations*. Chaque document commence par un avertissement « FICTIF ».

Informations **absentes** du seed (donc du corpus) : pièces du dossier de préinscription, bourses, logement,
transport, coordonnées, statistiques de réussite, salaires, frais 2027-2028. Les questions qui les demandent sont
marquées `answerable: false`.

### 1.2 Questions — [`evaluation/rag/data/rag_questions.jsonl`](../evaluation/rag/data/rag_questions.jsonl)

93 questions. Champs :

| Champ | Contenu |
|---|---|
| `question_id` | `RQ001` … `RQ093` |
| `question`, `language` | texte ; `fr`, `tn_darija` (tunisien en graphie arabe), `arabizi`, `mixed` |
| `category` | une des 14 catégories ci-dessous |
| `expected_answer` | réponse de référence (données FICTIVES) ou consigne « ne pas inventer » |
| `expected_document` | document principal attendu (`null` si aucune réponse) |
| `expected_keywords` | groupes « a\|b » qui **doivent figurer** dans les sections de pertinence 2 (vérifié) |
| `expected_chunks` | passages attendus : `{document, section, relevance}` — 2 = répond, 1 = complément utile |
| `difficulty`, `answerable`, `institution` | `easy`/`medium`/`hard` ; booléen ; `IIT`, `ISB` ou `null` |
| `forbidden_documents` | catégorie `restricted` : témoin qui contient l'information interdite |
| `notes` | justification (obligatoire pour les questions sans réponse) |

Les passages attendus sont désignés par **document + section** et non par identifiant de passage : l'annotation
reste valable quel que soit le découpage (SA-58 compare plusieurs tailles de passages). Un passage renvoyé est
jugé pertinent s'il provient d'une section attendue.

| Catégorie | Nb | Ce qu'elle teste |
|---|---|---|
| `general_info` | 8 | offre de formation, présentation, dates de campagne, mode d'enseignement |
| `admission_conditions` | 10 | moyennes minimales, sections du bac admises, QCM, entretien |
| `licence` / `preparatory` / `engineering` | 6 / 6 / 6 | contenu et spécificités de chaque type de formation |
| `duration` | 6 | durées, semestres, durée cumulée prépa + ingénieur |
| `tuition_fees` | 9 | frais d'inscription et de scolarité, paiement en tranches, total à calculer |
| `career_outcomes` | 6 | débouchés, formation menant à un métier |
| `pathways` | 6 | passerelles licence → ingénieur, prépa → ingénieur, licence → master |
| `comparison` | 6 | comparaison de frais, durées, conditions (dont IIT ↔ ISB) |
| `multi_passage` | 6 | réponse qui exige 2 ou 3 sections |
| `ambiguous` | 6 | formation ou aspect non précisé : plusieurs réponses valables, l'agent doit faire préciser |
| `unanswerable` | 8 | information absente du corpus : l'agent doit le dire sans inventer |
| `restricted` | 4 | information présente **seulement** dans un témoin (version remplacée, brouillon, note interne) |

| Langue | Nb | | Difficulté | Nb | | Réponse | Nb |
|---|---|---|---|---|---|---|---|
| français | 54 | | facile | 26 | | oui | 81 |
| Arabizi | 18 | | moyenne | 41 | | non | 12 |
| tunisien (arabe) | 14 | | difficile | 26 | | | |
| mélange | 7 | | | | | | |

### 1.3 Contrôles automatiques

`python -m evaluation.rag.dataset` (et `tests/test_rag_dataset.py`, 29 tests) vérifie :

- le format (Pydantic, champs inconnus refusés) et la cohérence de chaque question (une question sans réponse n'a
  ni document ni passage ; `restricted` ⇒ `forbidden_documents`) ;
- que chaque document et section attendus existent et ne sont jamais des témoins ;
- que **chaque mot-clé attendu figure dans le texte des sections de pertinence 2** (normalisation des accents et
  des milliers : « 5 900 » = « 5900 ») ;
- que `SEED_FACTS` (programmes, frais 2026-2027 et 2025-2026, conditions, débouchés, passerelles, établissements,
  campagnes) est identique au seed en base, et que les phrases reprises existent dans les passages DEMO du seed ;
- que les 12 PDF / DOCX s'extraient sans erreur avec toutes leurs sections ;
- que le chargement par les services documents donne les bons états (9 publics, 1 remplacé, 1 brouillon,
  1 interne), qu'il est ré-exécutable sans doublon, et que la recherche « candidat » ne renvoie **jamais** un
  témoin, pour aucune des 93 questions.

### 1.4 Commandes

```powershell
cd backend
docker compose exec api python -m evaluation.rag.dataset                    # statistiques + contrôles
docker compose exec api python -m scripts.load_rag_corpus --export /tmp/corpus   # 12 fichiers, base intacte
docker compose exec api pytest tests/test_rag_dataset.py -q

# Charger le corpus dans la base de développement (nécessite Ollama + bge-m3, voir section 4) :
docker compose exec api python -m scripts.load_rag_corpus
```
