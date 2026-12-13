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

# Charger le corpus dans la base de développement (nécessite Ollama + bge-m3, voir section 4.2) :
docker compose exec api python -m scripts.load_rag_corpus
```

## 2. Protocole d'évaluation (SA-58)

### 2.1 Banc — [`evaluation/rag/run_rag_eval.py`](../evaluation/rag/run_rag_eval.py)

Pour chaque découpage testé, le banc :

1. ouvre une transaction sur la base **de test** (`TEST_DATABASE_URL`, migrée + seed), importe et indexe les
   12 documents du corpus avec `scripts/load_rag_corpus.load_corpus(..., chunking=...)` : mêmes services que
   l'application (`create_document`, `index_document`, `publish_document`) ;
2. pose les 93 questions à `app.rag.retrieval.retrieve` : la **fonction utilisée par `/rag/recherche` et
   `/rag/repondre`**, donc avec les mêmes règles d'accès (documents publiés, publics, programme publié) ;
3. associe chaque passage renvoyé à `(document du corpus, dernière section du titre)` et le compare aux
   `expected_chunks` annotés ;
4. **annule la transaction** : aucune donnée n'est conservée, aucun document existant n'est touché.

### 2.2 Métriques — [`evaluation/rag/metrics.py`](../evaluation/rag/metrics.py)

| Métrique | Définition (K = passages demandés) | Questions |
|---|---|---|
| Precision@K | passages pertinents (pertinence ≥ 1) parmi les K premiers / K | avec réponse (81) |
| Recall@K | sections essentielles (pertinence 2) retrouvées / sections essentielles | avec réponse |
| Hit@K | au moins une section essentielle dans les K premiers | avec réponse |
| MRR | 1 / rang du premier passage pertinent | avec réponse |
| NDCG@K | gain `2^pertinence − 1`, chaque section comptée une fois, idéal = annotations | avec réponse |
| Abstention à tort | aucun passage alors qu'une réponse existe | avec réponse |
| Abstention correcte | aucun passage (→ « information non trouvée ») | sans réponse (12) |
| Fuites | passages issus d'un document témoin (remplacé, brouillon, interne) | toutes — **doit valoir 0** |
| Latence | temps de `retrieve` (embedding de la question + SQL), moyenne et p95 | toutes |

Résultats ventilés par langue et par catégorie.

### 2.3 Configurations comparées

| Axe | Valeurs |
|---|---|
| Découpage | 1200/150 (actuel), 300/60 (fin), 2000/200 (large) |
| K | 1, 3, **5 (actuel)**, 10 |
| Seuil | `RAG_MIN_SCORE` = 0,45 (actuel) ou 0 (« sans seuil », pour comparer le **classement** seul) |
| Recherche | `vector` (actuel) ou `hybrid` : vecteurs + plein texte PostgreSQL (`to_tsvector('french')`), fusion RRF |
| Questions | telles quelles (actuel) ou **enrichies** : mots-clés français ajoutés aux mots dialectaux reconnus |

Améliorations ajoutées (désactivées par défaut ; aucun changement de comportement sans configuration) :

- **`RAG_SEARCH_MODE=hybrid`** (`vector_store.search_chunks_lexical` + `retrieval.fuse_rrf`). La recherche plein texte
  passe par **les mêmes filtres d'accès** que la recherche vectorielle (`_filtered_select`). Ses passages ne sont
  retenus que si leur similarité vectorielle dépasse le seuil : la fusion change l'ordre, jamais l'abstention. Les
  mots de la question sont réduits à `\w+` avant `to_tsquery` (pas d'injection de syntaxe tsquery).
- **`RAG_QUERY_EXPANSION=true`** (`app/rag/query_rewrite.py`). Lexique fermé et relu : « 9adech » → combien, « flous »
  → frais prix, « nod5ol » → admission conditions, « بريبا » → cycle préparatoire, etc. La question d'origine est
  conservée ; pas de LLM, donc pas de latence ajoutée et un résultat déterministe.
- `RAG_HYBRID_RRF_K` (60) : constante de la fusion RRF.

## 3. Résultats

### 3.1 Embeddings factices — **TEST FONCTIONNEL LEXICAL, pas une évaluation sémantique**

> ⚠ Ollama n'est pas installé sur le poste de développement : ces mesures utilisent `FakeEmbeddings`, qui hache les
> mots. Deux textes ne sont « proches » que s'ils partagent des mots **à l'identique**. Ces chiffres valident le
> banc, les règles d'accès et l'effet **lexical** des stratégies. Ils ne disent **rien** de la qualité de bge-m3, et
> le seuil de 0,45 (calibré pour bge-m3) n'a pas de sens pour ces vecteurs.

Rapport complet : [`evaluation/rag/results/20261213-190244_fake-embeddings-v1/rapport.md`](../evaluation/rag/results/20261213-190244_fake-embeddings-v1/rapport.md)
(+ `summary.json`, scores par question).

| Configuration (découpage 1200/150) | K | P@K % | R@K % | Hit@K % | MRR | NDCG@K | Abst. à tort % | Abst. correcte % | Fuites |
|---|---|---|---|---|---|---|---|---|---|
| **Actuelle** : vecteurs, seuil 0,45 | 5 | 4,2 | 11,7 | 16,1 | 0,158 | 0,117 | 75,3 | 91,7 | 0 |
| vecteurs, K=1 | 1 | 13,6 | 7,8 | 12,3 | 0,136 | 0,128 | 75,3 | 91,7 | 0 |
| vecteurs, K=10 | 10 | 2,1 | 11,7 | 16,1 | 0,158 | 0,117 | 75,3 | 91,7 | 0 |
| hybride | 5 | 4,2 | 11,1 | 16,1 | 0,165 | 0,119 | 75,3 | 91,7 | 0 |
| vecteurs + enrichissement | 5 | 5,7 | 16,7 | 22,2 | 0,220 | 0,170 | 69,1 | 91,7 | 0 |
| **hybride + enrichissement** | 5 | 5,7 | 16,1 | 22,2 | 0,226 | 0,171 | 69,1 | 91,7 | 0 |
| vecteurs, sans seuil | 5 | 16,8 | 41,4 | 51,8 | 0,435 | 0,357 | 0,0 | 0,0 | 0 |
| hybride + enrichissement, sans seuil | 5 | 22,0 | 57,0 | 65,4 | 0,480 | 0,441 | 0,0 | 0,0 | 0 |

Classement seul (sans seuil), par langue — vecteurs → hybride + enrichissement :

| Langue | Questions | Hit@5 % | NDCG@5 |
|---|---|---|---|
| fr | 54 | 58,7 → 60,9 | 0,429 → 0,403 |
| arabizi | 18 | 46,7 → 66,7 | 0,344 → 0,493 |
| tn_darija | 14 | 23,1 → 69,2 | 0,073 → 0,394 |
| mixed | 7 | 71,4 → 85,7 | 0,435 → 0,662 |

Latence moyenne de `retrieve` (corpus de 70 passages) : ~3,5 ms en vecteurs, ~9 ms en hybride (plein texte calculé à
la volée, sans index GIN).

### 3.2 Analyse

- **Règles d'accès** : 0 fuite dans les 13 configurations, y compris en hybride et sans seuil. Les 3 documents
  témoins (version remplacée, brouillon, note interne) ne sont jamais renvoyés.
- **Seuil** : avec ces vecteurs factices, 0,45 rejette la plupart des passages (75 % d'abstentions à tort). Ce
  n'est **pas** transposable à bge-m3, dont les similarités sont plus élevées. Sans seuil, il n'y a plus
  d'abstention correcte (0 %) : le seuil reste indispensable et doit être recalibré **avec bge-m3**, en regardant
  ensemble l'abstention à tort et l'abstention correcte.
- **Enrichissement des questions en dialecte** : c'est le gain le plus net. En classement seul, le tunisien en
  graphie arabe passe de 23 % à 69 % de Hit@5, et l'Arabizi de 47 % à 67 %. Le français est quasi stable (léger
  recul du NDCG, car « prépa » et « info » ajoutent des termes). Avec des embeddings lexicaux, c'est attendu :
  une question en dialecte ne partage aucun mot avec des documents en français. **Avec bge-m3 (multilingue),
  le gain sera plus faible : à mesurer.**
- **Hybride** : petit gain de MRR et de NDCG, pour une latence ×2,5 qui reste de l'ordre de 10 ms. Avec des vecteurs
  factices déjà lexicaux, la recherche plein texte apporte peu d'information nouvelle. Son intérêt réel
  (montants, codes, sigles que bge-m3 rapproche mal) reste à mesurer.
- **K** : K=1 maximise la précision, mais perd la moitié des sections essentielles des questions multi-passages.
  Au-delà de 5, rien ne change ici, car le seuil limite déjà le nombre de passages. **K=5 est conservé.**
- **Découpage** : toutes les sections du corpus font moins de 350 caractères. 1200 et 2000 donnent donc exactement
  les mêmes passages (70), et 300 n'en découpe que 3 de plus, pour un léger recul. **1200/150 est conservé.**
  Pour comparer réellement les tailles, il faudrait des documents réels plus longs.

### 3.3 Décision

Les valeurs par défaut restent **inchangées** (`vector`, sans enrichissement, K=5, seuil 0,45, 1200/150). Le
comportement de `/rag/*` est donc strictement identique. La recommandation à confirmer avec bge-m3 :
`RAG_QUERY_EXPANSION=true` (sans risque : la question d'origine est conservée) puis `RAG_SEARCH_MODE=hybrid` si
le gain mesuré justifie la latence. Recalibrer `RAG_MIN_SCORE` sur la même mesure.

### 3.4 Embeddings bge-m3 réels — **en attente**

À compléter après l'installation d'Ollama et de bge-m3 (section 4), avec le même tableau « avant / après ».

## 4. Lancer l'évaluation

### 4.1 Avec embeddings factices (aucun serveur)

```powershell
cd backend
docker compose exec api python -m evaluation.rag.run_rag_eval --embeddings fake --output /tmp/rag_results
docker compose cp api:/tmp/rag_results ./evaluation/rag/results/      # récupérer rapport.md + summary.json
docker compose exec api python -m evaluation.rag.run_rag_eval --embeddings fake --quick --limit 20  # essai rapide
docker compose exec api pytest tests/test_rag_metrics.py tests/test_rag_evaluation.py -q
```

### 4.2 Avec bge-m3 (évaluation sémantique réelle)

Installation (~1,2 Go de modèle, **à faire uniquement si vous le décidez**). Choisir **une** des deux options :

```powershell
# Option A — Ollama sous Windows (écoute sur localhost:11434, joignable depuis Docker via host.docker.internal)
winget install Ollama.Ollama          # ou l'installateur de https://ollama.com/download
ollama pull bge-m3
ollama list                           # vérifier : bge-m3:latest
curl.exe http://localhost:11434/v1/embeddings -H "Content-Type: application/json" -d '{\"model\":\"bge-m3\",\"input\":\"test\"}'

# Option B — Ollama dans Docker (volume nommé : le modèle survit aux redémarrages)
docker run -d -p 11434:11434 -v ollama:/root/.ollama --name ollama ollama/ollama
docker exec ollama ollama pull bge-m3
```

Puis lancer le banc avec le serveur configuré (`EMBEDDING_BASE_URL` du conteneur
= `http://host.docker.internal:11434/v1`, modèle `bge-m3`) :

```powershell
docker compose exec api python -m evaluation.rag.run_rag_eval --embeddings configured --output /tmp/rag_results
docker compose cp api:/tmp/rag_results ./evaluation/rag/results/
```

Le banc travaille sur la base de test, dans une transaction annulée : il ne modifie pas la base de développement.
Il faut compter environ 3 × 12 documents à indexer, plus 13 × 93 questions à vectoriser (quelques minutes sur CPU).
Reporter ensuite le tableau du rapport dans la section 3.4, et choisir `RAG_SEARCH_MODE`, `RAG_QUERY_EXPANSION` et
`RAG_MIN_SCORE` d'après ces mesures.
