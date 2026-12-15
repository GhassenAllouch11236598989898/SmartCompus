# Correspondance des matières (SA-71)

Compare les matières **validées** d'une demande d'équivalence (SA-70) aux matières du **programme officiel** de la
formation visée. Le résultat est un taux **indicatif** et un détail par matière, expliqués critère par critère.
Ce n'est **jamais une décision** : la décision est humaine (SA-72, [equivalence_reports.md](equivalence_reports.md)).

Code : `app/services/equivalence_matching.py` (moteur pur, sans base) et `app/services/equivalence_analyses.py`
(conditions, persistance, consultation). Version de méthode : `sa71-v1`, enregistrée avec chaque analyse.

## 1. Données

| Table | Contenu |
|---|---|
| `program_courses` | Matières du programme officiel : formation, année universitaire, semestre, code, intitulé, contenu, compétences, crédits, heures, **document source officiel obligatoire** |
| `equivalence_analyses` | Une analyse : taux, bornes, part évaluable, synthèse, avertissements, `inputs` (références et versions des matières et du programme utilisés), `parameters` (pondérations, seuils, modèles) |
| `equivalence_course_matches` | Résultat par matière du programme cible : catégorie, score, couverture des informations, incertitude, détail, justification |

Aucun programme officiel n'est inventé. Le seed ne fournit que 6 matières de **DÉMONSTRATION** (FICTIVES), pour
IIT-ING-GI ; voir [SEED_DATA_NOTES.md](../SEED_DATA_NOTES.md). Une formation sans matières donne `409
official_program_unavailable`. Si les matières proviennent de données de démonstration, l'analyse le signale
(`demo_data=true` et un avertissement).

## 2. Algorithme (hybride, déterministe)

1. **Vecteurs** : un seul appel au service d'embeddings (bge-m3 par défaut). Il porte sur les contenus (« intitulé.
   contenu »), les compétences et des fragments du contenu découpé sur `. ; : ,`.
2. **Appariement** : une matière du candidat est associée à une matière cible dans l'un de ces cas :
   - la similarité calibrée des contenus est ≥ `PAIRING_THRESHOLD` (0,25) ;
   - à défaut de contenu, la similarité lexicale des intitulés est ≥ `TITLE_THRESHOLD` (0,3). Cet appariement par
     l'intitulé n'est jamais concluant seul : la catégorie devient `insufficient`.

   On garde au plus `MAX_GROUP_SIZE` (3) matières par cible, celles associées par le contenu d'abord.

   Un intitulé proche dont le contenu diffère n'est **pas retenu**. Il est listé dans `close_titles_not_retained`.
3. **Regroupement** : si plusieurs matières couvrent une même cible, leurs contenus sont aussi comparés ensemble.
   Le critère « contenu » retient le maximum entre la meilleure matière seule et le groupe.
4. **Pas de double comptage** : si une matière du candidat sert plusieurs cibles, ses crédits et ses heures sont
   **répartis** entre elles au prorata de la similarité. Les parts sont visibles dans `matched_subjects[].share`.
5. **Avis LLM (facultatif, consultatif)** : le LLM peut relire les cas ambigus (partielles, faibles, groupes), au
   plus `LLM_MAX_REVIEWS` par analyse.
   - Il ne reçoit que les textes pédagogiques, encapsulés comme données non fiables.
   - Sa réponse JSON est validée par Pydantic.
   - Il **ne modifie jamais** le score.
   - En cas d'échec, l'avis est noté `{"status": "unavailable"}` avec un avertissement.

### Critères (chacun dans [0, 1], ou indisponible)

| Critère | Poids par défaut | Calcul |
|---|---|---|
| Contenu | 0,40 | `calibré(cos) = clip((cos − 0,62) / (0,85 − 0,62))` sur la similarité des contenus |
| Compétences | 0,30 | Moyenne, sur les compétences de la cible, de la meilleure similarité calibrée (0,55 → 0,75) avec les compétences et les fragments du groupe. Une compétence est couverte si sa similarité ≥ 0,5 |
| Crédits | 0,15 | `min(1, crédits apportés / crédits attendus)`. Comparés seulement si le pays d'origine figure dans `EQUIVALENCE_CREDIT_COUNTRIES` (TN par défaut). Sinon le critère est indisponible, sans conversion inventée |
| Heures | 0,15 | `min(1, heures apportées / heures attendues)` |

Les calibrations ont été mesurées avec bge-m3 :
- contenus liés : 0,78 à 0,80 ;
- contenus sans rapport : 0,45 à 0,63.

### Score, catégorie, incertitude

- `score = Σ wᵢ·sᵢ / Σ wᵢ`, sur les seuls critères **disponibles**. Un critère absent ne vaut ni 0 ni 1.
- `couverture des informations = Σ wᵢ disponibles / Σ wᵢ`.
- Catégories :

  | Catégorie | Condition |
  |---|---|
  | `missing` | Aucune matière associée (score 0) |
  | `insufficient` | Aucun critère pédagogique, ou couverture < 0,45. Score `null`, matière non comptée |
  | `strong` | Score ≥ 0,75 |
  | `partial` | Score ≥ 0,5 |
  | `weak` | Score < 0,5 |

- Incertitude :

  | Incertitude | Couverture des informations |
  |---|---|
  | `low` | ≥ 0,85 |
  | `medium` | ≥ 0,55 |
  | `high` | < 0,55 |

- Un **complément** est signalé dans ces cas : la matière est `missing`, `weak` ou `partial` ; une compétence
  manque ; ou le ratio de crédits ou d'heures est < 0,75.

### Taux global (couverture du programme cible)

- Pondération : par les crédits si toutes les matières cibles en ont, sinon par les heures, sinon uniforme.
- `taux = Σ w·score / Σ w`, sur les matières évaluables. Les matières `missing` comptent pour 0.
- `borne basse = Σ w·score / Σ w total`. Les matières non évaluables comptent pour 0.
- `borne haute = (Σ w·score + Σ w non évaluables) / Σ w total`. Les matières non évaluables comptent pour 100 %.
- `part évaluable = Σ w évaluables / Σ w total`.

Tous les paramètres sont configurables par variables d'environnement `EQUIVALENCE_WEIGHT_*`,
`EQUIVALENCE_*_THRESHOLD`, `EQUIVALENCE_SIMILARITY_FLOOR/CEILING`, `EQUIVALENCE_COMPETENCY_FLOOR/CEILING`,
`EQUIVALENCE_MIN_INFORMATION`, `EQUIVALENCE_MAX_GROUP_SIZE`, `EQUIVALENCE_CREDIT_COUNTRIES`,
`EQUIVALENCE_LLM_REVIEW` et `EQUIVALENCE_LLM_MAX_REVIEWS`. Ils sont copiés dans `parameters`.

## 3. API (candidat, `/api/v1/dossiers/me/equivalences/{request_id}`)

| Méthode | Route | Rôle |
|---|---|---|
| POST | `/correspondances` | Lancer ou relancer l'analyse (201). Chaque appel crée une nouvelle analyse |
| GET | `/correspondances` | Dernière analyse complète |
| GET | `/correspondances/historique` | Analyses précédentes (`stale` si les matières ont changé depuis) |
| GET | `/correspondances/matieres?categorie=` | Détail par matière cible |
| GET | `/correspondances/taux` | Taux, bornes, part évaluable, catégories |
| GET | `/correspondances/manquantes` | Matières absentes, compléments, compétences manquantes, matières non utilisées |
| GET | `/correspondances/{analysis_id}` | Une analyse précise |

Erreurs :

| Statut | Code | Cas |
|---|---|---|
| 404 | | Demande d'un autre candidat |
| 409 | `subjects_not_validated` | Matières non validées |
| 409 | `source_disabled` | Catalogue désactivé (SA-67) |
| 409 | `official_program_unavailable` | Programme officiel indisponible |
| 503 | `embeddings_unavailable` | Service d'embeddings indisponible |

## 4. Sécurité

- Seules les matières **validées** du candidat sont utilisées.
- Les documents privés ne sont ni relus ni indexés dans le RAG.
- Le LLM ne reçoit ni identité, ni code, ni note, ni crédit : seulement les intitulés, contenus et compétences.

## 5. Tests

| Fichier | Modèles |
|---|---|
| `tests/test_equivalence_matching.py` | Embeddings et LLM **simulés** |
| `tests/test_equivalence_analysis_api.py` | **Simulés** |
| `tests/test_equivalence_analysis_api.py::test_real_embeddings_and_llm_review` | **Réels** (bge-m3 et qwen2.5:7b-instruct), avec `LLM_LIVE_TESTS=1` |

## 6. Limites

- La qualité dépend de la richesse des contenus saisis. Une matière sans contenu reste `insufficient`.
- Les seuils sont calibrés pour bge-m3. Avec un autre modèle d'embeddings, il faut les réajuster.
- La conversion de crédits entre systèmes n'est pas implémentée. Ces crédits sont signalés comme non comparés.
