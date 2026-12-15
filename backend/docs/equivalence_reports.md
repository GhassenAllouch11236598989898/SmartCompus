# Rapport d'équivalence et décision humaine (SA-72)

Ce document décrit la fin du parcours :

1. **SA-70** : le candidat dépose ses pièces, puis ses matières sont extraites et validées.
2. **SA-71** : ses matières sont comparées au programme officiel.
3. **SA-72** : un rapport est généré et soumis au **responsable pédagogique**, qui valide ou refuse en motivant sa
   décision.

Code :
- `app/services/equivalence_reports.py` ;
- `app/api/v1/endpoints/equivalence_reviews.py` (côté responsable) et `app/api/v1/endpoints/equivalences.py` (côté
  candidat) ;
- migration `0010_equivalence_reports`.

## 1. Principe

- Le **rapport** est un instantané FIGÉ de la dernière analyse SA-71 et des données du dossier. Les scores sont
  repris tels quels depuis `equivalence_course_matches`, **sans aucun recalcul**. Rien n'y est ajouté qui ne figure
  pas dans les données sources.
- Les réponses séparent toujours le **résultat indicatif** (`content`, `coverage_rate`, rappel `nature`) de la
  **décision humaine** (`decision`, `kind = "human_decision"`).
- États du rapport (`equivalence_report_status`) :

  | État | Libellé |
  |---|---|
  | `pending_review` | À examiner (état initial) |
  | `validated` | Validé |
  | `rejected` | Refusé |

- La décision est reportée sur les **statuts existants** de la demande, sans créer de nouveau statut :
  - `validated` donne `accepted` ;
  - `rejected` donne `rejected`.

  Les champs `reviewed_by`, `reviewed_at` et `review_comment` (la justification) sont renseignés. La demande n'est
  ensuite plus modifiable.

## 2. Contenu du rapport (`content`, format `sa72-v1`)

| Clé | Contenu |
|---|---|
| `dossier` | Demande, dossier, identifiant du candidat, date de dépôt. Le nom n'est **pas** figé dans le rapport |
| `candidate_academic` | Profil scolaire (niveau, bac, parcours) et matières validées (notes, crédits, heures, compétences, corrections, pièce source) |
| `origin` / `target` | Diplôme, spécialité, établissement, pays et niveau d'origine ; formation visée, niveau d'intégration souhaité, année du programme |
| `documents` | Pièces justificatives (métadonnées, empreinte SHA-256, `used_for_subjects`), sans chemin de stockage |
| `analysis` | Identifiant, date, version de méthode, paramètres, références des données utilisées, données de démo |
| `global` | Taux indicatif, bornes, part évaluable, pondération, catégories, avertissement |
| `courses` | Correspondances détaillées par matière cible, identiques à `GET /correspondances` |
| `competencies` | Compétences couvertes et manquantes |
| `gaps` | Écarts de crédits et d'heures |
| `complement_courses`, `missing_courses`, `unused_subjects` | Compléments de formation, matières absentes, matières non utilisées |
| `uncertainties` | Avertissements, matières non évaluables ou très incertaines, informations indisponibles |
| `justifications` | Justification de chaque résultat |

## 3. Versions et obsolescence

Chaque génération crée une version `n+1`, liée à son analyse : il y a au plus un rapport par analyse. Les versions
précédentes sont conservées et consultables.

Un rapport à examiner est **obsolète**, et ne peut plus être décidé (`409 report_obsolete`, motifs dans `details`),
dans l'un de ces cas :
- une version plus récente existe ;
- une analyse plus récente existe ;
- les matières du candidat ont changé depuis l'analyse ;
- le programme officiel a changé, c'est-à-dire que le `updated_at` d'une matière diffère des `inputs` de l'analyse.

Pour générer un rapport à jour, le candidat corrige ses matières, les valide, relance l'analyse, puis génère une
nouvelle version.

## 4. API

### Candidat : `/api/v1/dossiers/me/equivalences/{request_id}`

| Méthode | Route | Rôle |
|---|---|---|
| POST | `/rapports` | Générer le rapport (201). Codes 409 : `no_analysis`, `analysis_stale`, `report_already_generated`, `request_already_decided` |
| GET | `/rapports` | Dernière version (404 `no_report` s'il n'y en a pas) |
| GET | `/rapports/historique` | Versions, avec leur état et leur obsolescence |
| GET | `/rapports/{report_id}` | Une version précise |
| GET | `/decision` | Décision finale et justification. L'identité du responsable n'est pas communiquée au candidat |

Le candidat ne voit pas les observations internes. Il n'existe aucune route pour modifier un rapport, un score ou une
décision.

### Responsable : `/api/v1/equivalences/rapports`

Accès réservé à `responsable_iit` et `responsable_isb`, sur le périmètre de leur établissement.

| Méthode | Route | Rôle |
|---|---|---|
| GET | `` (`?statut=pending_review` par défaut, `?tous=true`) | Rapports à examiner |
| GET | `/{report_id}` | Détail : rapport, nom du candidat, pièces, observations, versions, décision |
| GET | `/{report_id}/documents/{document_id}/fichier` | Pièce justificative. SHA-256 recontrôlé, consultation journalisée |
| POST | `/{report_id}/observations` | Observation interne (201) |
| POST | `/{report_id}/validation` | Valider, avec `{"justification": "…"}` (au moins 10 caractères) |
| POST | `/{report_id}/refus` | Refuser, avec `{"justification": "…"}` |
| GET | `/{report_id}/decision` | Décision finale, avec le responsable |

Erreurs :
- un visiteur reçoit 401 ;
- un candidat, un administrateur, la direction ou le responsable des entretiens reçoit 403 ;
- un rapport hors du périmètre de l'établissement renvoie 404 ;
- une décision impossible renvoie 409 : `report_already_decided`, `request_already_decided` ou `report_obsolete`.

## 5. Sécurité et traçabilité

| Risque | Protection |
|---|---|
| Décision par l'IA | Aucun outil ni type d'action de l'agent ne vise les rapports. Le service refuse les comptes de service. Le trigger `assert_human_responsable` (0001) sur `decided_by` et sur l'auteur des observations exige un responsable **humain actif** |
| Décisions concurrentes ou contradictoires | Verrous `FOR UPDATE` (demande, puis rapport). Contrôle de l'état. Index unique partiel `uq_equivalence_reports_one_decision` : une seule décision par demande |
| Transitions interdites | Trigger `guard_equivalence_report` : contenu, analyse, version et auteur immuables ; seule transition `pending_review` → `validated` ou `rejected` ; décision non modifiable. Contrainte `decision_complete` |
| Suppression | Pas de `DELETE` pour le rôle applicatif, plus le trigger `prevent_delete`. Les observations sont en ajout seul |
| Historique | `status_history` (trigger `log_status_change`) pour le rapport et la demande, avec `changed_by` |
| Audit | `equivalence.report_generate`, `equivalence.report_observation`, `equivalence.report_validate` ou `equivalence.report_reject`, `equivalence.document_view` |
| Confidentialité | Pièces servies uniquement au candidat et aux responsables de l'établissement visé, jamais au RAG ni au LLM. Le nom du candidat n'est pas figé dans le rapport |

## 6. Tests

| Fichier | Contenu |
|---|---|
| `tests/test_equivalence_reports.py` | Génération, absence d'analyse, analyse obsolète ou déjà rapportée, conformité des scores avec SA-71, consultation, état initial, liste des rapports à examiner et périmètre, pièces, observations, validation, refus motivé, candidat qui tente de décider, agent IA (outils, service, trigger), autre candidat, nouvelle version après correction, rapport obsolète (matières ou programme), garde-fous en base, Swagger, parcours complet SA-70 → SA-71 → SA-72 |

Ces tests utilisent des embeddings et un LLM **simulés** pour l'analyse SA-71. Le rapport lui-même n'appelle aucun
modèle.

## 7. Limites

- Le Dashboard responsable n'est pas développé. Les réponses JSON sont prêtes à être consommées.
- La demande reste modifiable par le candidat tant qu'aucune décision n'est prise. Toute modification rend le
  rapport en attente obsolète, sans le verrouiller. Il n'existe pas de statut « complément demandé » piloté par le
  responsable.
- La décision n'est pas notifiée par e-mail : la table `notifications` existe, mais l'envoi est hors périmètre.
