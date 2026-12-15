# Sécurité de l'exécution des actions de l'agent (SA-63)

L'agent (`POST /api/v1/agent/messages`) **propose** des démarches ; il n'en exécute aucune. Une préinscription ou un
rendez-vous n'est créé qu'après la **confirmation du candidat** puis la **validation d'un responsable humain** de
l'établissement concerné. C'est ensuite le **backend** qui exécute l'action, jamais le LLM.

Code : `app/agents/guard.py`, `app/agents/sanitize.py`, `app/services/agent_actions.py`, `app/models/agent.py`,
migration `0006_agent_action_requests`, routes `app/api/v1/endpoints/agent.py`.

## 1. Principes

| Règle | Mise en œuvre |
|---|---|
| Le LLM n'exécute ni SQL, ni Python, ni commande système | Registre fermé de 16 outils (`tools/registry.py`). Aucun n'exécute de code ou de requête libre. Un nom inconnu donne `unknown_tool`. Les arguments sont validés par Pydantic (`extra="forbid"`). |
| Le LLM ne décide pas du résultat | `ToolResult.status` est fixé par le backend. Une action n'est `executed` qu'après l'écriture confirmée par la base. |
| Aucun outil ne reçoit d'identité | Aucun argument `candidate_id`, `user_id`, `conversation_id`, rôle ou statut (vérifié par test). L'utilisateur et la conversation viennent du JWT et de la session. |
| Un visiteur ne déclenche aucune action officielle | Une proposition `proposed` n'a aucun effet. La confirmation exige un compte candidat authentifié. |
| Les actions sensibles attendent une validation humaine | Statut `confirmed` obligatoire avant `valider`. Le relecteur doit être un responsable humain actif (règle applicative **et** trigger `assert_human_responsable`). |
| Les droits RAG sont respectés | L'outil `search_official_documents` interroge toujours l'audience **publique** (documents publiés et publics), quel que soit l'utilisateur. Les documents internes, en brouillon ou remplacés ne sont jamais renvoyés. |

## 2. Cycle de vie d'une demande (`agent_action_requests`)

```mermaid
stateDiagram-v2
    [*] --> proposed: outil prepare_* (agent)
    proposed --> confirmed: candidat authentifié + session d'origine
    proposed --> expired: AGENT_ACTION_TTL_HOURS dépassé
    proposed --> cancelled: candidat / visiteur
    confirmed --> cancelled: candidat
    confirmed --> rejected: responsable (motif obligatoire)
    confirmed --> approved: responsable du périmètre
    approved --> executed: backend (entité créée)
    approved --> failed: backend (règle métier ou contrainte)
```

| Étape | Route | Qui | Contrôles |
|---|---|---|---|
| Proposition | `POST /agent/messages` | Visiteur ou candidat | Formation publiée, campagne ouverte, refus pour un compte du personnel (`candidate_only`). Une seule demande ouverte par conversation, type, établissement et formation (index unique partiel). |
| Consultation | `GET /agent/actions?statut=` | Responsable : son périmètre. Candidat : ses demandes. Visiteur : celles de sa session | 401 sans session ni JWT. 403 pour un compte sans périmètre (admin, direction). |
| Confirmation | `POST /agent/actions/{id}/confirmer` | Candidat authentifié **et** session de la conversation d'origine | 401 sans JWT. 404 depuis une autre session. 403 si la demande ou la conversation appartient à un autre candidat. 409 si expirée ou déjà traitée. La conversation visiteur est rattachée au candidat (`attached_at`). |
| Annulation | `POST /agent/actions/{id}/annuler` | Propriétaire (session ou candidat) | 404 pour un tiers. 409 si déjà traitée. |
| Validation | `POST /agent/actions/{id}/valider` | `responsable_iit` / `responsable_isb` de l'établissement. `responsable_entretien` pour les rendez-vous | 403 hors périmètre ou rôle insuffisant. 409 si non confirmée. Rendez-vous : date future, mode et lien `https://` en ligne (422 sinon). |
| Rejet | `POST /agent/actions/{id}/rejeter` | Mêmes relecteurs | Motif de 3 à 1000 caractères (422 sinon). |

**Exécution par le backend.** Elle se fait dans un point de sauvegarde (`begin_nested`) :

- **préinscription** : campagne ouverte, dossier actif créé si besoin, refus si une préinscription à la même formation
  existe déjà, rang de choix calculé, statut `submitted` ;
- **rendez-vous** : dossier actif ; l'organisateur est le responsable qui valide.

En cas d'échec, l'action passe en `failed` avec un motif lisible et rien n'est créé. L'échec n'est jamais masqué.

## 3. Base de données (migration 0006)

- **Contraintes** : une préinscription porte une formation. `expires_at > created_at`. Un statut confirmé ou suivant
  exige `candidate_id` et `confirmed_at`. Une décision exige `reviewed_by` et `reviewed_at`. Un rejet exige un motif.
  `executed` exige l'entité créée. `failed` exige un motif.
- **Triggers** :
  - `set_updated_at` ;
  - `prevent_delete` : aucune suppression, même par le propriétaire ;
  - `log_status_change('status')` : historique dans `status_history`, auteur lu dans `app.current_user_id`, NULL pour
    l'agent ;
  - `assert_human_responsable('reviewed_by')` : un admin, un compte de service ou un agent ne peut pas être relecteur.
- **Droits** :
  - `smartcampus_app` : SELECT, INSERT, UPDATE (privilèges par défaut de 0002), sans DELETE ;
  - `ai_readonly` : aucun accès.
- **Clés étrangères** en `RESTRICT`. Le downgrade supprime triggers, table et types (cycle testé sur la base de test).

## 4. Contrôle des appels d'outils (`guard.py`)

Chaque appel passe successivement par :

1. la liste blanche ;
2. la validation Pydantic ;
3. la configuration (SA-67) : un outil désactivé par un responsable, ou dont une source est désactivée, est refusé
   (`disabled`) ; cette configuration ne peut désactiver ni les contrôles de cette liste ni la validation humaine ;
4. l'autorisation : les outils d'écriture de l'agent Action sont réservés aux candidats et aux visiteurs ;
5. le budget d'appels (`AGENT_MAX_TOOL_CALLS`) ;
6. le délai du tour (`AGENT_TURN_TIMEOUT_S`) : au-delà, les étapes restantes passent en `timeout` ;
7. le délai de l'outil (`AGENT_TOOL_TIMEOUT_S`) : un résultat trop lent est écarté (`timeout`).

Le candidat reçoit dans tous les cas une réponse expliquant l'indisponibilité.

**Journalisation.** Chaque appel est enregistré dans `audit_log` (`actor_type = ai_agent`, action `agent.tool_call`).
L'enregistrement contient : outil, agent, type, origine, statut, durée, **noms** des arguments, erreur. Les valeurs des
arguments et le texte du message ne sont jamais journalisés.

Les modifications de la configuration des outils et des sources (SA-67) sont journalisées en `agent_config.update`
(auteur, élément, ancien et nouvel état).

Les transitions des demandes sont journalisées en `agent_action.propose|confirm|cancel|approve|reject|execute|fail`.

## 5. Injections de prompt (`sanitize.py`)

**Défense structurelle (principale).** Le plan d'outils est construit par des règles à partir du message.
Les propositions du LLM sont validées contre le registre. Aucune action n'aboutit sans confirmation et validation
humaines. Un texte injecté ne peut donc, au pire, que produire une réponse moins utile.

**Défense en profondeur :**

| Mécanisme | Où |
|---|---|
| Détection de 8 catégories : `override_instructions`, `role_change`, `role_markers`, `prompt_leak`, `sql`, `code`, `tool_invocation`, `forced_decision` | Message du candidat (supervisor) |
| Message suspect : audit `agent.injection_suspected` avec les **catégories** seulement, `security_flags` dans l'état, sélection des outils par le LLM **désactivée** pour ce tour | `supervisor.py` |
| Neutralisation (`[contenu neutralisé]`) des segments suspects | Passages RAG avant le LLM **et** avant les extraits affichés. Question RAG. Message et faits envoyés au LLM. |
| Délimiteurs `<<<DONNEES … DONNEES>>>` non reproductibles par le texte. Les prompts précisent que leur contenu est une donnée. | Classement d'intention, sélection des outils, rédaction de la réponse |
| Aucun secret dans les prompts | Les prompts ne contiennent ni configuration, ni clé, ni URL de base (vérifié par test). |

## 6. Tests

| Fichier | Couverture |
|---|---|
| `tests/test_agent_actions.py` (10 tests) | **Cycle complet** : visiteur → confirmation → validation → préinscription créée, avec `status_history` et audit. **Échec** visible (préinscription existante). **Rendez-vous** : date obligatoire et future. **Permissions** : ISB/entretien sur une action IIT, admin, direction, candidat. **Isolation** entre sessions et candidats. **Listes** limitées au périmètre. Le personnel ne peut pas préparer de démarche. **Doublons, annulation, expiration.** **Contraintes et trigger** relecteur humain. **Droits** : pas de DELETE, aucun accès `ai_readonly`. |
| `tests/test_agent_security.py` (33 tests) | **Détection** par catégorie, sans faux positif (FR, Arabizi, arabe). **Délimiteurs** non échappables. **Injection directe** : signalée, auditée, sans effet ni planification par le LLM, message neutralisé. **Injection indirecte** dans un document RAG. **Absence de secrets** dans les prompts. **Audit** de chaque appel sans valeurs. **Délais** de l'outil et du tour. **Autorisation** du personnel. **Aucun argument d'identité.** |
| `tests/test_migrations_and_seed.py`, `tests/test_db_rules.py` | Migration 0006 : upgrade/downgrade sur la base de test. |

## 7. Limites

- **Filtre heuristique.** La détection par expressions régulières (français, anglais, quelques formes neutralisées)
  peut être contournée par paraphrase, autre langue ou encodage. Elle complète la défense structurelle sans la
  remplacer.
- **Historique non filtré.** L'historique de conversation transmis au LLM pour le RAG n'est pas neutralisé ; seul le
  message courant l'est.
- **Délai mesuré après coup.** L'outil n'est pas interrompu en cours d'exécution : SQLAlchemy est synchrone. Les
  appels réseau (LLM, embeddings) ont leur propre délai HTTP.
- **Expiration paresseuse.** Elle est appliquée à la lecture, la confirmation ou la validation. Aucune tâche
  périodique ne la déclenche.
- **Pas de notification.** Le responsable consulte `GET /agent/actions` ; aucun courriel ni aucune notification push
  n'est envoyé.
- **Validation d'un rendez-vous.** Le rendez-vous est fixé par le responsable sans vérifier son agenda : pas de
  détection de conflit.
