# Architecture agentique de SmartCampus AI (SA-61)

L'agent répond aux candidats sur la route **`POST /api/v1/agent/messages`**. La route historique `/chat/messages` et
le frontend ne sont pas modifiés. Le code se trouve dans `app/agents/`.

## 1. Approches comparées

| Critère | A. Agent unique avec outils | B. Supervisor + agents spécialisés | C. Multi-agents autonomes orchestrés (LangGraph) |
|---|---|---|---|
| Principe | Un seul LLM reçoit tous les outils et décide seul de chaque appel. | Un Supervisor comprend la demande et délègue à des agents ayant chacun une responsabilité. | Plusieurs agents LLM se passent la main et dialoguent entre eux dans un graphe. |
| Avantages | Simple à écrire. Souple face aux demandes imprévues. | Responsabilités claires. Chaque agent est testable seul. Le contrôle reste au backend. | Très expressif : sous-tâches parallèles, négociation entre agents. |
| Limites | Un modèle 7B local choisit mal parmi 15 outils. Aucun garde-fou structurel. Comportement difficile à tester. | Un peu plus de code (routage, état partagé). | Plusieurs appels LLM par tour (latence × N sur Ollama local). Comportement émergent, difficile à auditer. |
| Coût de complexité | Faible en code, **élevé en risque** : le LLM pilote tout. | **Moyen**. | **Élevé** : coût, latence, débogage. |
| Sécurité | Le LLM peut enchaîner des actions sensibles. | Le plan est construit par des règles, puis validé. Les actions passent par le backend. | Surface d'attaque la plus large (injection propagée d'agent en agent). |

**Choix retenu : B, implémenté avec LangGraph.** On prend de C seulement l'outillage : `StateGraph`, transitions
conditionnelles, état typé, limite de récursion. Les agents spécialisés sont des **nœuds déterministes** qui appellent
les services existants. Le LLM n'intervient qu'à trois endroits :

1. classer l'intention quand les règles ne suffisent pas (sortie JSON validée contre une liste fermée) ;
2. rédiger la réponse à partir de faits déjà vérifiés ;
3. rédiger la réponse RAG à partir des passages trouvés.

Ce choix est adapté au projet :

- **Modèle local** : Qwen2.5-7B sur Ollama. Moins d'appels LLM signifie une latence maîtrisée.
- **Démonstration** : comportement déterministe et testable sans GPU.
- **Sécurité** : le LLM ne choisit jamais seul une action sensible.

LangGraph a été retenu plutôt qu'un simple enchaînement de fonctions pour trois raisons : un état typé partagé, des
transitions conditionnelles explicites (visualisables en Mermaid) et des protections intégrées (`recursion_limit`).
SA-62 et SA-63 s'appuient sur la même structure : les outils y deviennent des nœuds et des transitions.

## 2. Composants et responsabilités

| Composant | Fichier | Responsabilité |
|---|---|---|
| **Supervisor** | `supervisor.py` | **Nœud `understand`** : détecte la langue (FR, tunisien, Arabizi), lit les informations de profil du message, identifie les formations citées (seulement celles **visibles** par l'utilisateur) et classe l'intention (`intents.py`, règles d'abord puis LLM en repli). Il en déduit un **plan** d'étapes. **Nœud `supervisor`** : après chaque agent, choisit l'agent de l'étape suivante, ou la réponse, ou l'erreur. |
| **Agent Information (RAG + catalogue)** | `tools/information.py` | Détails, frais, conditions et comparaison via `services.formations` (mêmes règles de visibilité que l'API). Recherche dans les documents officiels **publiés et publics** (`retrieve`, audience publique), réponse avec sources, « information non trouvée » explicite sinon. |
| **Agent Profil** | `tools/profile.py` | Met à jour le profil de **sa** conversation (`conversations.memory`). Pour un candidat authentifié, le complète avec **son** `candidate_profile`. Liste les informations manquantes et propose la question suivante. |
| **Agent Orientation** | `tools/orientation.py`, `orientation.py` | Score de 0 à 100 explicable : niveau, section du bac, moyenne minimale, intérêts comparés au contenu et aux débouchés. Il porte uniquement sur les formations **publiées**. Les suggestions sont enregistrées dans `recommendations` avec `review_status = pending` (revue humaine). |
| **Agent Action / Admission** | `tools/process.py` | Prépare la préinscription ou le rendez-vous (formation publiée, campagne ouverte) **sans rien exécuter**. Le QCM est déclaré « non disponible » : aucun générateur n'existe. |
| **Réponse / erreur** | `nodes/respond.py` | Compose la réponse : précision demandée, puis faits reformulés par le LLM (ou listés si le LLM est indisponible), puis réponse RAG, puis messages du backend, puis question suivante. Le nœud `error` donne une réponse générique sans détail technique. |
| **Service** | `service.py` | Un tour complet. Les messages, la mémoire et les recommandations sont enregistrés dans **une seule transaction**. |

Depuis SA-62, chaque agent est un nœud générique (`nodes.agent_node`) qui exécute **ses** outils : le registre
`tools/registry.py` indique quel agent possède chaque outil (voir `docs/tool_calling.md`).

Le découpage reste volontairement limité à quatre agents. Chacun correspond à une famille de capacités réelles du
backend. Il n'y a pas d'agent « QCM » séparé ni d'agent « Comparaison » distinct de l'agent Information.

## 3. Graphe d'orchestration

Le diagramme suivant est généré par `app.agents.graph.mermaid()`, puis simplifié :

```mermaid
graph TD
    START([début]) --> understand[understand<br/>langue, profil, formations, intention, plan]
    understand --> supervisor{supervisor<br/>prochaine étape ?}
    supervisor -->|étape information| information[Agent Information<br/>catalogue + RAG]
    supervisor -->|étape profil| profile[Agent Profil]
    supervisor -->|étape orientation| orientation[Agent Orientation]
    supervisor -->|étape action| action[Agent Action<br/>proposition uniquement]
    information --> supervisor
    profile --> supervisor
    orientation --> supervisor
    action --> supervisor
    supervisor -->|plan terminé ou limite atteinte| respond[respond<br/>réponse + sources]
    supervisor -->|erreur| error[error<br/>réponse générique]
    respond --> END([fin])
    respond -.->|erreur pendant la rédaction| error
    error --> END
```

### État partagé (`state.py`)

`AgentState` est un `TypedDict`. Il ne contient que des données sérialisables.

| Groupe | Champs |
|---|---|
| Entrée | `message`, `language`, `authenticated` |
| Compréhension | `intent`, `secondary_intents`, `intent_source`, `program_ids`, `plan`, `clarification` |
| Résultats, cumulés par le réducteur `operator.add` | `facts`, `sources`, `tool_calls`, `actions`, `recommendations`, `notices`, `trace` |
| Sortie | `answer`, `answer_source` (`llm`, `template`, `rag` ou `error`), `model` |

La session SQL, le LLM, les embeddings, l'utilisateur et la mémoire passent par `AgentContext`, transmis dans
`config["configurable"]`. Ils ne sont **jamais** placés dans l'état ni montrés au LLM.

### Plan construit par règles (`build_plan`)

| Intention | Étapes (agent) |
|---|---|
| `program_info` | `get_tuition_fees` et/ou `get_admission_conditions`, sinon `get_formation_details` (Information), pour au plus 3 formations. Sans formation citée (SA-65) : formation précisée mais introuvable (« master en médecine ») → `search_formations`, qui dit qu'elle n'existe pas ; frais ou conditions sans formation → `list_formations` et une **demande de précision** ; autre question → `search_official_documents`. |
| `program_search` (SA-65) | `search_formations` (Information) avec les critères du message : sujet, établissement, type ; frais ou conditions demandés → appels suivants pour chaque formation trouvée (au plus 3). |
| `comparison` | `compare_formations` (Information) si au moins 2 formations, sinon `list_formations` et une **demande de précision**. |
| `document_question` | `search_official_documents` (Information, RAG). |
| `orientation` | `get_candidate_profile` (Profil), puis `analyze_candidate_interests` et `recommend_formations`, ou `explain_recommendation` pour une formation précise (Orientation). SA-66 : tant que le niveau d'études **et** le domaine souhaité ne sont pas connus, le plan s'arrête au profil et pose la question suivante (voir section 4 bis). |
| `profile_update` | `get_candidate_profile` (Profil), qui donne les informations manquantes et la question suivante. |
| `preinscription` / `appointment` | `prepare_preinscription` / `prepare_appointment` (Action) si la formation (ou l'établissement) est identifiée, sinon une demande de précision. |
| `quiz` | `generate_candidate_quiz` (Action), qui répond « non disponible ». |
| `greeting` / `out_of_scope` | Aucune étape : réponse rédigée par le backend, sans appel au LLM. |

Règles complémentaires :

- Si le message contient des informations de profil, `update_candidate_profile` (Profil) est placé **en tête** du plan.
- Les intentions secondaires ajoutent leurs propres étapes. Exemple : « je veux m'inscrire en licence info, combien ça
  coûte ? » donne les frais **et** la préparation de la préinscription.
- Si le message ne cite aucune formation, la formation du tour précédent est reprise (`conversations.memory.agent`).

## 4. Gestion des erreurs, des boucles et de la mémoire

- **Erreurs métier attendues** (formation introuvable, service indisponible, accès refusé) : elles deviennent le
  statut de l'étape (`not_found`, `unavailable`, `refused`) et l'agent continue avec le reste du plan.
- **Erreurs imprévues** : le nœud fautif est intercepté (`graph.guarded`). Seul le type d'erreur est journalisé, jamais
  le contenu. La transaction est annulée et le Supervisor oriente vers `error`.
- **Boucles** :
  - le Supervisor compte ses passages et répond avec les résultats partiels au-delà de `AGENT_MAX_STEPS` (12 par défaut) ;
  - la `recursion_limit` de LangGraph (`2 × AGENT_MAX_STEPS + 6`) sert de dernier rempart (`GraphRecursionError` →
    réponse d'erreur).
- **LLM indisponible** :
  - l'intention vient des règles ;
  - la réponse est construite à partir des faits vérifiés (`answer_source = template`) ;
  - pour le RAG, les passages trouvés sont renvoyés tels quels avec leurs références.
  
  Rien n'est inventé.
- **Outils et sources désactivés** (SA-67) : les étapes concernées sont retirées du plan (statut `disabled`) et le
  candidat est informé ; voir `docs/agent_configuration.md`.
- **Mémoire et checkpoints** :
  - la mémoire longue (profil) et courte (derniers messages) reste celle de SA-37, dans `conversations.memory` et
    `messages` ;
  - le contexte propre à l'agent (dernières formations évoquées, dernière intention) est stocké sous la clé `agent` ;
  - aucun checkpointer LangGraph n'est utilisé : un tour est court et sans état intermédiaire à reprendre.

### Interruption et reprise après validation humaine

LangGraph propose `interrupt()` et un checkpointer pour suspendre un graphe. Une validation humaine peut cependant
prendre plusieurs jours, impliquer deux personnes (le candidat confirme, un responsable valide) et doit survivre à un
redémarrage. Le choix retenu est donc un **point d'arrêt durable en base** :

1. l'agent Action termine le tour sur une **proposition** ;
2. la reprise se fait par des routes dédiées (SA-63 : confirmation du candidat, validation du responsable), puis le
   **backend** exécute l'action.

Ce choix ne demande ni dépendance `langgraph-checkpoint-postgres` ni tables de checkpoint supplémentaires.

## 4 bis. Parcours d'orientation personnalisé (SA-66)

**Collecte progressive du profil** (mémoire SA-37, `conversations.memory.profil`) :

- champs : `diplome`, `niveau`, `domaine` (spécialisation souhaitée), `section_bac`, `moyenne`, `objectif`,
  `interets`, `preferences` (dont `établissement : IIT`), `contraintes` ;
- extraction par règles, en FR, en tunisien et en Arabizi (`llm/memory.py` : `parse_diploma`, `domain_value`,
  `extract_orientation_details`). Une réponse courte à la question posée (« Une licence en informatique. »,
  « 13,5 », « marketing ») est interprétée selon le champ demandé (`agents/profiling.py`) ;
- ordre des questions (`orientation.missing_fields`) : diplôme (ou année d'études), domaine, section du bac (lycéens
  et bacheliers seulement), moyenne, objectif. Une information connue n'est **jamais** redemandée ;
  « je ne sais pas » / « ma na3rafch » retire la question (`agent.skipped_fields`) ;
- la question posée est mémorisée (`agent.asked_field`) : la réponse suivante poursuit le parcours d'orientation
  (le classement est recalculé) au lieu d'être un simple enregistrement ;
- changement d'avis (« finalement je préfère la gestion », autre établissement) : les centres d'intérêt ou la
  préférence d'établissement sont **remplacés** (`update_candidate_profile.replace`), puis les recommandations sont
  recalculées.

**Comparaison aux données officielles** (`orientation.score_program`) :

| Type | Éléments | Effet |
|---|---|---|
| Conditions obligatoires vérifiables | niveau d'entrée (type de formation), sections du bac éligibles, moyenne minimale | remplie / **inconnue** / non remplie |
| Conditions non vérifiables automatiquement | prérequis du catalogue, étapes de sélection (dossier, QCM, entretien, équivalence) | listées « à vérifier par l'établissement » |
| Préférences | domaine et intérêts (mots-clés + recherche plein texte SA-65), objectif comparé aux débouchés, établissement, modalité, budget | score uniquement |

- catégorie : **incompatible** si une condition obligatoire n'est pas remplie, **potentiellement compatible** si une
  information manque (côté candidat **ou** catalogue : conditions non publiées), sinon **compatible** ; une
  information manquante n'est jamais considérée comme satisfaite ;
- tri reproductible : catégorie, puis score décroissant, puis identifiant ;
- chaque recommandation indique : nom, raisons, correspondances avec le profil, conditions remplies, informations à
  confirmer, conditions non remplies, prérequis, étapes de sélection, débouchés **s'ils figurent au catalogue** et
  points d'attention (surqualification, autre établissement). Un avertissement rappelle que l'admission n'est pas
  garantie ;
- aucune formation accessible : réponse `not_found` qui explique les conditions non remplies, rien n'est enregistré.

## 5. Entrées et sorties

- **Entrée** : un message en FR, en tunisien ou en Arabizi (2 000 caractères au maximum), la session visiteur
  (`X-Session-Token`) et, si l'utilisateur est connecté, son JWT.
- **Sortie** :
  - la réponse et sa source (`answer_source`) ;
  - l'intention et l'origine de son classement ;
  - les sources citées (catalogue ou documents) ;
  - les étapes exécutées, avec leur statut et leur durée ;
  - les recommandations (en attente de revue) ;
  - les actions proposées ;
  - la trace des nœuds parcourus.
  
  Le schéma de l'API est détaillé dans `docs/tool_calling.md` (SA-62).

## 6. Configuration

| Variable | Défaut | Rôle |
|---|---|---|
| `AGENT_MAX_STEPS` | 12 | Passages maximaux par le Supervisor dans un tour. |
| `AGENT_INTENT_LLM_FALLBACK` | `true` | Classer l'intention avec le LLM quand les règles ne suffisent pas. |

La dépendance `langgraph>=1.3,<2` a été vérifiée dans le conteneur (Python 3.12) : elle n'ajoute que de nouvelles
bibliothèques, sans mise à jour de pydantic, fastapi, httpx ni SQLAlchemy. Aucune variable `LANGSMITH_*` n'est définie,
donc aucune télémétrie externe n'est envoyée.

## 7. Tests (`tests/test_agent_graph.py`, 42 tests)

| Domaine | Ce qui est vérifié |
|---|---|
| Intentions | 17 messages en FR, en tunisien (graphie arabe) et en Arabizi. Comparaison avec moins de deux formations. Intentions secondaires. Les questions de procédure (« quand déposer ma candidature ? ») ne déclenchent pas d'action. |
| Repli LLM | JSON validé : une intention hors liste (`delete_database`), du texte non JSON ou un LLM en panne mènent à l'intention par défaut. |
| Formations | Reconnaissance multilingue et de plusieurs formations dans une même phrase. Un brouillon n'est **jamais** révélé à un visiteur. |
| Orientation | Scores justifiés, jamais de brouillon, informations manquantes. |
| Plan | Frais et conditions demandés ensemble (2 outils). Demande ambiguë. Profil placé en tête. Doublons supprimés. |
| Routage | Erreur, limite d'étapes, agent inconnu. |
| Parcours d'orientation SA-66 (`tests/test_agent_orientation_path.py`) | Profil complet dès le premier message, profil progressif (exemple du ticket), changement de domaine, conditions obligatoires non remplies, informations manquantes au catalogue, plusieurs formations compatibles, aucune formation dans le domaine, question refusée non reposée, FR / tunisien / Arabizi. |
| Graphe de bout en bout (seed réel) | Trace des nœuds. Faits transmis au LLM. Réponse construite sans LLM. Comparaison. Recommandations `pending` sans doublon. Question suivante. Préinscription seulement **proposée**, sans appel au LLM. Précision demandée. QCM indisponible. Salutation et hors-sujet sans LLM. RAG sans résultat ou indisponible. Erreur interne sans fuite d'information. Limite d'étapes. Persistance et reprise de la formation au tour suivant. |

## 8. Limites connues

- Les règles d'intention couvrent les formulations courantes. Les cas restants passent par le LLM, ce qui exige Ollama
  pour être testé en conditions réelles. Sans lui, l'intention par défaut est la recherche documentaire.
- Le score d'orientation est une heuristique lisible et non un modèle appris. Il est présenté comme une **suggestion**
  relue par un humain.
- L'extraction du profil par l'agent utilise les règles de SA-37. L'option `LLM_MEMORY_EXTRACTION=llm` reste propre à
  `/chat`.
- La qualité des réponses rédigées et du RAG sémantique ne peut être mesurée qu'avec Ollama (Qwen2.5 et bge-m3).
