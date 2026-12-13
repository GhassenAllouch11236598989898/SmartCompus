# SA-58 — Évaluation de la recherche RAG (fake-embeddings-v1)

> ⚠ **TEST FONCTIONNEL LEXICAL — embeddings factices (hachage des mots, sans serveur). Ces chiffres valident le banc et comparent les stratégies sur le vocabulaire commun ; ils ne mesurent PAS la qualité sémantique de bge-m3.**

- Date : 2026-12-13 19:02 — corpus `rag-eval-corpus/1.0` (FICTIF) — 93 questions
- Seuil de similarité actuel (`RAG_MIN_SCORE`) : 0.45
- Métriques sur les questions avec réponse ; abstention correcte et fuites sur toutes les questions.

## Comparaison des configurations

| Configuration | K | P@K % | R@K % | Hit@K % | MRR | NDCG@K | Abst. à tort % | Abst. correcte % | Fuites | Lat. moy. ms | Lat. p95 ms |
|---|---|---|---|---|---|---|---|---|---|---|---|
| passages 1200/150 (actuel) · actuel : vecteurs, K=5, seuil actuel (70 passages) | 5 | 4.2 | 11.7 | 16.1 | 0.158 | 0.117 | 75.3 | 91.7 | 0 | 3.8 | 5.5 |
| passages 1200/150 (actuel) · vecteurs, K=1 (70 passages) | 1 | 13.6 | 7.8 | 12.3 | 0.136 | 0.128 | 75.3 | 91.7 | 0 | 2.9 | 4.5 |
| passages 1200/150 (actuel) · vecteurs, K=3 (70 passages) | 3 | 7.0 | 11.7 | 16.1 | 0.158 | 0.117 | 75.3 | 91.7 | 0 | 3.1 | 4.6 |
| passages 1200/150 (actuel) · vecteurs, K=10 (70 passages) | 10 | 2.1 | 11.7 | 16.1 | 0.158 | 0.117 | 75.3 | 91.7 | 0 | 3.7 | 5.2 |
| passages 1200/150 (actuel) · vecteurs, K=5, sans seuil (70 passages) | 5 | 16.8 | 41.4 | 51.8 | 0.435 | 0.357 | 0.0 | 0.0 | 0 | 3.5 | 5.0 |
| passages 1200/150 (actuel) · hybride, K=5 (70 passages) | 5 | 4.2 | 11.1 | 16.1 | 0.165 | 0.119 | 75.3 | 91.7 | 0 | 8.6 | 12.2 |
| passages 1200/150 (actuel) · vecteurs + enrichissement dialecte, K=5 (70 passages) | 5 | 5.7 | 16.7 | 22.2 | 0.220 | 0.170 | 69.1 | 91.7 | 0 | 3.8 | 5.4 |
| passages 1200/150 (actuel) · hybride + enrichissement dialecte, K=5 (70 passages) | 5 | 5.7 | 16.1 | 22.2 | 0.226 | 0.171 | 69.1 | 91.7 | 0 | 9.2 | 11.4 |
| passages 1200/150 (actuel) · hybride + enrichissement dialecte, K=5, sans seuil (70 passages) | 5 | 22.0 | 57.0 | 65.4 | 0.480 | 0.441 | 0.0 | 0.0 | 0 | 9.9 | 11.5 |
| passages 300/60 (fin) · actuel : vecteurs, K=5, seuil actuel (73 passages) | 5 | 4.0 | 11.1 | 16.1 | 0.158 | 0.113 | 75.3 | 91.7 | 0 | 3.4 | 5.3 |
| passages 300/60 (fin) · hybride + enrichissement dialecte, K=5 (73 passages) | 5 | 5.4 | 15.4 | 22.2 | 0.226 | 0.166 | 69.1 | 91.7 | 0 | 9.3 | 11.4 |
| passages 2000/200 · actuel : vecteurs, K=5, seuil actuel (70 passages) | 5 | 4.2 | 11.7 | 16.1 | 0.158 | 0.117 | 75.3 | 91.7 | 0 | 3.4 | 5.2 |
| passages 2000/200 · hybride + enrichissement dialecte, K=5 (70 passages) | 5 | 5.7 | 16.1 | 22.2 | 0.226 | 0.171 | 69.1 | 91.7 | 0 | 9.3 | 11.7 |

**Configuration actuelle** : passages 1200/150 (actuel) · actuel : vecteurs, K=5, seuil actuel
**Meilleure (K=5, NDCG)** : passages 1200/150 (actuel) · hybride + enrichissement dialecte, K=5

## Par langue — actuelle → meilleure

| Groupe | Questions | Hit@5 % actuel | Hit@5 % meilleur | NDCG actuel | NDCG meilleur |
|---|---|---|---|---|---|
| arabizi | 18 | 0.0 | 6.7 | 0.000 | 0.031 |
| fr | 54 | 28.3 | 28.3 | 0.207 | 0.209 |
| mixed | 7 | 0.0 | 0.0 | 0.000 | 0.000 |
| tn_darija | 14 | 0.0 | 30.8 | 0.000 | 0.290 |

## Par catégorie — actuelle → meilleure

| Groupe | Questions | Hit@5 % actuel | Hit@5 % meilleur | NDCG actuel | NDCG meilleur |
|---|---|---|---|---|---|
| admission_conditions | 10 | 10.0 | 0.0 | 0.080 | 0.028 |
| ambiguous | 6 | 0.0 | 0.0 | 0.000 | 0.000 |
| career_outcomes | 6 | 16.7 | 33.3 | 0.167 | 0.333 |
| comparison | 6 | 0.0 | 0.0 | 0.025 | 0.025 |
| duration | 6 | 50.0 | 50.0 | 0.307 | 0.307 |
| engineering | 6 | 0.0 | 16.7 | 0.000 | 0.167 |
| general_info | 8 | 12.5 | 12.5 | 0.125 | 0.125 |
| licence | 6 | 16.7 | 33.3 | 0.102 | 0.269 |
| multi_passage | 6 | 16.7 | 16.7 | 0.093 | 0.093 |
| pathways | 6 | 33.3 | 83.3 | 0.177 | 0.485 |
| preparatory | 6 | 33.3 | 33.3 | 0.250 | 0.250 |
| restricted | 4 | abst. 75.0 | abst. 75.0 | — | — |
| tuition_fees | 9 | 11.1 | 11.1 | 0.111 | 0.111 |
| unanswerable | 8 | abst. 100.0 | abst. 100.0 | — | — |

## Classement seul (sans seuil) par langue — vecteurs, K=5, sans seuil → hybride + enrichissement dialecte, K=5, sans seuil

| Langue | Hit@5 % | Hit@5 % | MRR | MRR | NDCG | NDCG |
|---|---|---|---|---|---|---|
| arabizi | 46.7 | 66.7 | 0.361 | 0.506 | 0.344 | 0.493 |
| fr | 58.7 | 60.9 | 0.554 | 0.477 | 0.429 | 0.403 |
| mixed | 71.4 | 85.7 | 0.433 | 0.691 | 0.435 | 0.662 |
| tn_darija | 23.1 | 69.2 | 0.103 | 0.349 | 0.073 | 0.394 |

## Questions sans section essentielle trouvée (meilleure configuration)

RQ001, RQ002, RQ004, RQ005, RQ006, RQ007, RQ008, RQ009, RQ010, RQ011, RQ012, RQ013, RQ014, RQ015, RQ016, RQ017, RQ018, RQ019, RQ020, RQ021, RQ022, RQ026, RQ028, RQ029, RQ030, RQ031, RQ032, RQ033, RQ034, RQ036, RQ039, RQ040, RQ042, RQ043, RQ045, RQ046, RQ047, RQ048, RQ049, RQ050, RQ051, RQ052, RQ054, RQ056, RQ057, RQ062, RQ064, RQ065, RQ066, RQ067, RQ068, RQ069, RQ070, RQ071, RQ073, RQ074, RQ075, RQ076, RQ077, RQ078, RQ079, RQ080, RQ081
