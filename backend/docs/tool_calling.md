# Sélection et appel des outils de l'agent (SA-62)

Le Supervisor (SA-61) sélectionne des **outils**, et les agents spécialisés les exécutent. Un outil est une capacité
réelle du backend : services du catalogue, recherche RAG, mémoire de la conversation, table `recommendations`. Il est
décrit, typé et validé.

Le code se trouve dans `app/agents/tools/` et `app/agents/tool_calling.py`. La route est `app/api/v1/endpoints/agent.py`.

## 1. Interface commune (`tools/base.py`)

| Élément | Rôle |
|---|---|
| `AgentTool` | `name`, `description`, `agent` (Information, Profil, Orientation ou Action), `kind` (`read` ou `write`), `args_model`, `handler(ctx, args)` |
| `ToolArgs` | Base Pydantic des arguments, avec `extra="forbid"` (tout champ inconnu est refusé) et `frozen`. |
| `ToolResult` | Résultat structuré : `status`, `facts` (transmis au LLM), `sources`, `data`, `notices` (messages du backend), `recommendations`, `actions`, `follow_up` (appels suivants), `rag_answer`, `missing_fields`, `next_question`. |
| `@tool(...)` | Décorateur qui déclare un outil à partir d'une fonction. |

Le `status` est fixé **par le backend** : `ok`, `not_found`, `unavailable`, `needs_confirmation`, `refused`,
`invalid_arguments`, `unknown_tool`, `limit_reached`, `timeout` (SA-63) ou `error`. Le LLM ne décide jamais qu'une opération a réussi.

## 2. Registre (`tools/registry.py`) : liste blanche de 16 outils

| Outil | Agent | Type | Arguments validés | Service appelé |
|---|---|---|---|---|
| `search_official_documents` | Information | lecture | `question` (3 à 2000 caractères), `formation_id?` | `rag.retrieval.retrieve` (audience publique) puis `rag.answering` |
| `list_formations` | Information | lecture | `institution?` (IIT ou ISB) | formations visibles par l'utilisateur (noms seuls, pour une demande de précision) |
| `search_formations` (SA-65) | Information | lecture | `query?` (2 à 100 caractères, ignorée sans mot significatif), `institution?`, `program_type?` (LICENCE, PREPA, INGENIERIE, MASTER), `max_duration_semesters?` (1 à 12), `include?` (`details`, `admission_conditions`, `tuition_fees`) | `services.formations.list_formations` (le service de `GET /formations` : publiées uniquement, recherche plein texte), puis appels suivants pour au plus 3 formations trouvées |
| `get_formation_details` | Information | lecture | `formation_id` (entier ≥ 1) | `services.formations.formation_detail` |
| `get_admission_conditions` | Information | lecture | `formation_id` | `formation_admission_conditions` |
| `get_tuition_fees` | Information | lecture | `formation_id` | `formation_fees` (année la plus récente) |
| `compare_formations` | Information | lecture | `formation_ids` (2 à 4) | `compare_formations` |
| `extract_candidate_profile` | Profil | lecture | `message` | règles SA-37 (`extract_profile`) |
| `update_candidate_profile` | Profil | écriture | `updates` : uniquement les champs du profil, bornés (moyenne de la forme `15` ou `14,5`), dont `diplome` et `domaine` (SA-66) ; `replace` : listes à remplacer au lieu de compléter (`interets`, `preferences`, `contraintes`) | mémoire de **la conversation courante** |
| `get_candidate_profile` | Profil | lecture | aucun | mémoire, plus le `candidate_profile` **du candidat connecté** |
| `analyze_candidate_interests` | Orientation | lecture | aucun | intérêts du candidat comparés aux formations publiées |
| `recommend_formations` | Orientation | écriture | `limit` (1 à 3), `include_fees` | catégorie (compatible / potentiel), score explicable, conditions remplies / à confirmer / non remplies, débouchés du catalogue ; `recommendations` en attente de revue ; `not_found` expliqué si aucune formation n'est accessible (SA-66) |
| `explain_recommendation` | Orientation | lecture | `formation_id` | score d'une formation publiée |
| `prepare_preinscription` | Action | écriture | `formation_id` | règles métier (formation publiée, campagne ouverte), puis **proposition** |
| `prepare_appointment` | Action | écriture | `formation_id?` ou `institution?` (au moins l'un des deux), `preferred_mode?` | idem |
| `generate_candidate_quiz` | Action | lecture | `formation_id?` | réponse **« non disponible »** (aucun générateur de QCM dans le backend) |

Le registre ne contient **aucun** outil SQL, Python, système ou de décision. Les noms proposés dans le cahier des charges
ont été adaptés aux services existants : `get_tuition_fees` et `list_formations` ont été ajoutés,
`generate_candidate_quiz` déclare honnêtement son indisponibilité.

`GET /api/v1/agent/outils` publie cette liste : nom, description, agent, type et paramètres JSON Schema.

Aucun outil ne prend d'identifiant de candidat ni de conversation en argument. Ces valeurs viennent du contexte
authentifié (`AgentContext`). Il est donc impossible de demander, par le message, le profil ou le dossier d'un autre
candidat.

## 3. Sélection des outils

1. **Règles (par défaut).** L'intention reconnue donne un plan déterministe (`supervisor.build_plan`, tableau dans
   `docs/agentic_architecture.md`). Exemples :
   - « 9adech w chnowa chourout el licence ? » → `get_tuition_fees` + `get_admission_conditions` ;
   - « je veux m'inscrire en licence info, combien ça coûte ? » → `prepare_preinscription` + `get_tuition_fees`.
2. **LLM (repli).** Il n'est utilisé que si l'intention n'a pas été reconnue par les règles (`intent_source` vaut `llm`
   ou `default`) et si `AGENT_LLM_TOOL_SELECTION=true`. `plan_with_llm` envoie :
   - la description JSON des outils ;
   - la liste des formations **visibles** (id, code, titre) ;
   - le message du candidat, présenté comme une donnée.

   Le LLM répond par `{"tool_calls": [{"name": ..., "arguments": {...}}]}`. Chaque appel est **validé** : nom dans la
   liste blanche, arguments conformes au modèle Pydantic, au plus `AGENT_MAX_TOOL_CALLS` appels. Les appels refusés
   sont tracés (`unknown_tool`, `invalid_arguments`, `limit_reached`) et ignorés. Si aucun appel n'est valide, le plan
   des règles est conservé.

## 4. Appel des outils (`tool_calling.execute_call`)

Chaque appel suit les mêmes étapes :

1. vérifier que l'outil figure dans le registre, sinon `unknown_tool` ;
2. valider les arguments (`args_model.model_validate`), sinon `invalid_arguments` avec les **noms** des champs fautifs
   (jamais leurs valeurs) ;
3. vérifier que l'outil et ses sources sont activés (SA-67, `capabilities.blocked`), sinon `disabled` et message
   « fonctionnalité désactivée » au candidat ; voir `docs/agent_configuration.md` ;
4. vérifier l'autorisation (SA-63, `guard.authorize`) : un compte du personnel ne peut pas préparer de démarche,
   sinon `refused` ; vérifier le délai du tour, sinon `timeout` ;
5. exécuter le handler avec le contexte du backend (session SQL, utilisateur, conversation, LLM, embeddings) ;
6. convertir les erreurs métier en statut : formation invisible → `not_found`, service indisponible → `unavailable`,
   accès refusé → `refused` ; outil plus lent que `AGENT_TOOL_TIMEOUT_S` → `timeout` (résultat écarté) ;
7. tracer l'appel dans `ToolCallRecord` : outil, agent, type, origine (`rules`, `llm` ou `follow_up`), statut, durée,
   noms des arguments ; depuis SA-63, chaque appel est aussi journalisé dans `audit_log` (`agent.tool_call`).

**Appels séquentiels.** Les étapes s'exécutent dans l'ordre. Le Supervisor passe d'un agent à l'autre jusqu'à la fin du
plan. Un outil peut demander des appels suivants (`follow_up`). Par exemple, « chnowa ynesbni w 9adech el flous ? »
appelle `recommend_formations(include_fees=true)`, puis `get_tuition_fees` pour **chaque** formation recommandée.
Ces appels sont revalidés et comptés.

**Budget.** Un tour compte au plus `AGENT_MAX_TOOL_CALLS` appels (8 par défaut). Les étapes en trop sont abandonnées et
tracées `limit_reached`.

## 5. Intégration avec LangGraph

```mermaid
sequenceDiagram
    participant C as Candidat
    participant API as POST /agent/messages
    participant S as Supervisor (understand / supervisor)
    participant A as Agent (information, profile, orientation, action)
    participant T as execute_call (liste blanche + Pydantic)
    participant B as Services backend
    C->>API: message + X-Session-Token (+ JWT facultatif)
    API->>S: run_agent
    S->>S: intention (règles ou LLM) puis plan (règles ou LLM validé)
    loop tant que le plan n'est pas terminé (≤ AGENT_MAX_STEPS)
        S->>A: agent de la prochaine étape
        A->>T: outil + arguments
        T->>B: handler(ctx, args validés)
        B-->>T: ToolResult (statut fixé par le backend)
        T-->>A: résultat + trace
        A-->>S: faits, sources, actions, appels suivants
    end
    S->>API: respond (LLM sur les faits vérifiés, ou texte du backend)
    API-->>C: réponse + sources + tool_calls + actions + trace
```

## 6. API

### `POST /api/v1/agent/messages`

- En-tête `X-Session-Token` obligatoire (session visiteur : `POST /api/v1/sessions`). Sans session : 401.
- JWT facultatif. Un candidat connecté voit son profil enregistré compléter la conversation. Un JWT invalide donne 401.
- Corps : `{"content": "9adech el flous mta3 el licence info ?"}`. Un message vide ou de plus de 2000 caractères donne
  422.

Réponse (extrait) :

```json
{
  "conversation_id": 42,
  "intent": "program_info", "intent_source": "rules", "plan_source": "rules", "answer_source": "llm",
  "reply": {"sender": "assistant", "content": "…", "detected_language": "arabizi"},
  "sources": [{"kind": "catalogue", "code": "IIT-LIC-INFO", "title": "Licence en Informatique (DEMO)",
               "document_title": "Brochure IIT 2026-2027 (DEMO)"}],
  "tool_calls": [{"tool": "update_candidate_profile", "agent": "profile", "kind": "write", "origin": "rules", "status": "ok"},
                 {"tool": "get_tuition_fees", "agent": "information", "kind": "read", "origin": "rules", "status": "ok",
                  "duration_ms": 6.1, "argument_names": ["formation_id"]}],
  "recommendations": [], "actions": [], "missing_profile_fields": ["niveau", "section_bac", "moyenne", "interets"],
  "trace": ["understand", "supervisor", "profile", "supervisor", "information", "supervisor", "respond"]
}
```

L'échange est enregistré dans la même conversation que `/chat` (`messages`), et l'historique reste lisible par
`GET /api/v1/chat/messages`. La route `/chat/messages` n'est pas modifiée.

### `GET /api/v1/agent/outils`

Renvoie la description publique des 16 outils.

## 7. Scénarios testés

Les tests se trouvent dans `tests/test_agent_api.py`, `tests/test_agent_tools.py` et `tests/test_agent_graph.py`.

| # | Scénario | Résultat vérifié |
|---|---|---|
| 1 | Conditions d'admission | `get_admission_conditions` est appelé, avec la source catalogue `IIT-LIC-INFO`. |
| 2 | Comparaison (« chnowa el far9 bin el licence info w el prepa ? ») | `compare_formations` est appelé sur les 2 formations. |
| 3 | Formations adaptées au profil | Visiteur : recommandations `pending` liées à la conversation. Candidat connecté : son profil enregistré est utilisé, sans question manquante, et les recommandations sont liées à **son** dossier candidat. |
| 4 | Préinscription | `prepare_preinscription` renvoie `needs_confirmation` et l'action est `proposed`. **Aucune** préinscription ni aucun rendez-vous n'est créé. Le message « PAS encore enregistrée » vient du backend. |
| 5 | Plusieurs outils | « Je veux m'inscrire en licence info, combien ça coûte ? » appelle 2 outils de 2 agents. « chnowa ynesbni w 9adech ? » enchaîne la recommandation puis les frais (`follow_up`). |
| 6 | Demande ambiguë | « Je veux m'inscrire » appelle `list_formations`, puis l'agent demande « De quelle formation s'agit-il ? » avec la liste des formations visibles (aucun brouillon). |
| 7 | Outil indisponible | Embeddings en panne : `unavailable` avec un message explicite. QCM : `unavailable`. LLM en panne : réponse construite à partir des faits (`template`). |
| — | Sélection par le LLM | Appels valides exécutés (`origin = llm`). `execute_python` et `run_sql` sont refusés (`unknown_tool`). Les arguments invalides sont refusés. Une réponse non JSON ou un LLM en panne laisse le plan des règles en place. |
| — | Validation | Mauvais type, valeur négative, champ en trop (`sql`) ou champ de profil inconnu (`role`) : refus **avant** exécution. |
| — | Budget | `AGENT_MAX_TOOL_CALLS=3` : exactement 3 appels exécutés, le reste est tracé `limit_reached`. |
| — | RAG | Corpus FICTIF SA-57 : réponse avec citation `[1]` et source `cited`. Sans LLM : passages renvoyés tels quels. Les 3 documents témoins (brouillon, version remplacée, note interne) ne sont **jamais** cités. |

## 7 bis. Consultation des formations (SA-65)

Tests : `tests/test_agent_catalogue_tools.py`.

**Recherche dans le catalogue.** L'intention `program_search` (« quelles formations à l'IIT ? », « propose-moi
les formations en IA », « chnowa el formations fel ISB ? ») appelle `search_formations`. Les critères sont tirés du
message (`programs.search_criteria`) : un sujet (« dans le domaine de… », « en lien avec… », « master en… »), un
établissement et un type de formation. La recherche réutilise le service de `GET /formations` : formations
**publiées** uniquement, recherche plein texte en français sur le titre, le résumé et la description.

**Formation précisée.** Le sujet sert aussi à départager les formations reconnues, segment par segment : « génie
informatique » désigne le cycle ingénieur, pas la licence. Si aucune formation reconnue ne correspond au sujet
(« master en médecine », alors que le seul master est en marketing), aucune n'est retenue. L'agent appelle alors
`search_formations`, qui répond qu'aucune formation publiée ne correspond et liste les formations réelles. La
formation du tour précédent n'est pas reprise.

**Formation courante.** Les formations trouvées par une recherche deviennent la formation courante de la
conversation (« et ses frais ? » au tour suivant). Une recherche sans résultat efface la formation courante.

**Aucune information inventée.**

| Situation | Réponse |
|---|---|
| Recherche sans résultat | `not_found`, avec un fait explicite (« Aucune formation publiée… ne correspond ») et la liste des formations publiées. |
| Frais ou conditions non renseignés | `not_found`, avec un fait explicite (« ne sont pas renseignés dans le catalogue officiel publié »). Aucun montant n'est transmis au LLM. |
| Formation inexistante ou brouillon (identifiant) | `not_found`, avec le message du backend « Cette formation n'existe pas dans le catalogue officiel publié ». Aucun fait ni aucune source : un brouillon n'est pas révélé. |
| Frais ou conditions demandés sans formation | `list_formations`, puis une **demande de précision** (le catalogue fait foi : pas de recherche documentaire). |
| Service du catalogue indisponible | `unavailable`, avec le message du backend « Le service … est momentanément indisponible ». |
| LLM indisponible | Réponse construite par le backend à partir des faits vérifiés. |
| `list_formations` choisi par le LLM | La liste est affichée sous « Formations consultables : ». Elle était auparavant ignorée sans demande de précision. |

## 8. Configuration

| Variable | Défaut | Rôle |
|---|---|---|
| `AGENT_MAX_TOOL_CALLS` | 8 | Nombre maximal d'appels d'outils par tour (plan, appels suivants et propositions du LLM). |
| `AGENT_LLM_TOOL_SELECTION` | `true` | Sélection des outils par le LLM quand les règles ne reconnaissent pas l'intention. |

SA-67 : les outils et les sources autorisés se règlent **sans redémarrage** par l'API `/agent/configuration`
(responsables). Les outils indisponibles ne sont ni planifiés par les règles, ni présentés au LLM, ni exécutés.
Voir `docs/agent_configuration.md`.

## 9. Limites

- La sélection par le LLM n'est réellement exercée qu'avec Ollama. Les tests la simulent avec des réponses JSON
  scriptées, valides et malveillantes.
- Pour un message non reconnu, le LLM est appelé deux fois (intention, puis outils). Ce cas reste minoritaire : les
  règles couvrent les formulations courantes.
- Depuis SA-63, `prepare_preinscription` et `prepare_appointment` enregistrent une demande `proposed` dans
  `agent_action_requests` (renvoyée avec `action_id`). La confirmation, la validation humaine et l'exécution par le
  backend sont décrites dans `docs/agent_security.md`.
