# Configuration des outils et des sources de l'agent (SA-67)

Les responsables peuvent choisir quels **outils métier** et quelles **sources de données** l'agent SmartCampus a le
droit d'utiliser. Cette API prépare le futur Dashboard responsable : elle n'a pas encore d'interface.

## 1. Principes

- **Liste fermée.** Les outils sont ceux de la liste blanche (`app/agents/tools/registry.py`, 16 outils). Les sources
  sont celles de `SOURCES` (`app/agents/tools/base.py`). L'API ne peut qu'activer ou désactiver un élément existant :
  un autre identifiant donne `404`, et aucun outil ne peut être ajouté.
- **Comportement par défaut inchangé.** Sans modification, tout est activé. Seuls les changements sont enregistrés
  (table `agent_capability_settings`, migration `0007`).
- **Effet réel, sans redémarrage.** L'agent relit la configuration au début de chaque message.
- **Éléments indispensables non désactivables** (`configurable = false`, réponse `409`) : la mémoire de la conversation
  et les outils `get_candidate_profile` et `update_candidate_profile`, nécessaires au parcours d'orientation (SA-66).
- **Sécurité et validation humaine hors configuration.** Liste blanche, validation des arguments, autorisation,
  budget d'appels, audit et validation humaine des démarches (SA-63) ne sont pas des outils : aucune configuration ne
  peut les désactiver.

## 2. Sources de données

| Identifiant | Nom | Configurable | Outils qui en dépendent |
|---|---|---|---|
| `catalogue` | Catalogue officiel des formations | oui | les 6 outils de consultation du catalogue, les 3 outils d'orientation, `prepare_preinscription`, `prepare_appointment` |
| `documents_officiels` | Documents officiels (RAG) | oui | `search_official_documents` |
| `profil_enregistre` | Profil enregistré du candidat | oui | aucun outil n'en dépend entièrement : il complète le profil de la conversation (accès indirect, voir section 4) |
| `memoire_conversation` | Mémoire de la conversation | **non** | `get_candidate_profile`, `update_candidate_profile` |

## 3. Endpoints

Préfixe : `/api/v1/agent/configuration`. Le JWT d'un membre du personnel est obligatoire.

| Méthode | Chemin | Rôles | Rôle de l'endpoint |
|---|---|---|---|
| `GET` | `/agent/configuration` | admin, direction, responsables | Outils et sources en une seule réponse (tableau de bord). |
| `GET` | `/agent/configuration/outils` | admin, direction, responsables | Outils et leur état. |
| `PATCH` | `/agent/configuration/outils/{tool_id}` | admin, responsable IIT, responsable ISB | Active ou désactive un outil. |
| `GET` | `/agent/configuration/sources` | admin, direction, responsables | Sources et leur état. |
| `PATCH` | `/agent/configuration/sources/{source_id}` | admin, responsable IIT, responsable ISB | Autorise ou désactive une source. |

Les droits de modification sont ceux de la gestion du catalogue (`CatalogManager`). La direction et le responsable
d'entretien peuvent consulter mais pas modifier (`403`). Un candidat reçoit `403` et un visiteur sans JWT `401`.

**Corps de la modification.** Seul le champ `enabled` est accepté ; tout autre champ donne `422`.

```json
{"enabled": false}
```

**Outil** (`GET /outils`, `PATCH /outils/{id}`) :

```json
{
  "id": "get_tuition_fees",
  "name": "Frais de scolarité",
  "description": "Frais de l'année académique la plus récente d'une formation (détail et total).",
  "category": "information",
  "category_label": "Information",
  "kind": "read",
  "sources": ["catalogue"],
  "configurable": true,
  "enabled": false,
  "available": false,
  "unavailable_reason": "tool_disabled",
  "updated_at": "2026-12-15T10:12:03.512Z",
  "updated_by": 2
}
```

- `enabled` : état choisi pour l'outil lui-même.
- `available` : l'outil est réellement utilisable, c'est-à-dire activé avec toutes ses sources activées.
- `unavailable_reason` : `tool_disabled` ou `source_disabled`.
- `category` : agent spécialisé qui exécute l'outil (`information`, `profile`, `orientation` ou `action`).

**Source** :

```json
{
  "id": "documents_officiels",
  "name": "Documents officiels (RAG)",
  "description": "...",
  "configurable": true,
  "enabled": false,
  "tools": ["search_official_documents"],
  "updated_at": "...",
  "updated_by": 2
}
```

**Erreurs** (format commun `{"error": {"code", "message", "details"}}`) :

| Code HTTP | Cas |
|---|---|
| `401` / `403` | Utilisateur non authentifié ou rôle insuffisant. |
| `404` | Outil ou source inconnu (`unknown_tool` / `unknown_source`). |
| `409` | Élément indispensable (`not_configurable`) ou modification simultanée. |
| `422` | Identifiant hors format, corps invalide ou champ inconnu. |

## 4. Application dans l'agent (`app/agents/capabilities.py`)

Un outil est **indisponible** s'il est désactivé, ou si l'une des sources dont il a besoin l'est. La règle s'applique
à chaque étape :

1. **Sélection par les règles** (`supervisor.understand`) : les étapes indisponibles sont retirées du plan et tracées
   avec le statut `disabled` dans `tool_calls` et `audit_log`.
2. **Sélection par le LLM** (`tool_calling.plan_with_llm`) : les outils indisponibles ne figurent pas dans la liste
   présentée au LLM. S'il en demande un quand même, l'appel est refusé (`disabled`). Si le catalogue est désactivé, la
   liste des formations n'est pas transmise au LLM.
3. **Exécution** (`tool_calling.execute_call`) : chaque appel est revérifié, appels successifs (`follow_up`) compris.
4. **Accès indirects** :
   - si le `catalogue` est désactivé, le Supervisor ne le lit pas pour reconnaître les formations citées ;
   - si `profil_enregistre` est désactivé, `stored_profile` ne lit pas `candidate_profiles` : l'agent n'utilise que les
     informations données dans la conversation.
5. **Information du candidat** : la réponse contient le message du backend `feature_disabled` (FR, Arabizi, tunisien),
   par exemple « Cette fonctionnalité de l'assistant est momentanément désactivée par l'établissement… ». Rien n'est
   inventé à la place des données manquantes. Les autres parties de la demande sont traitées normalement.

**Prise en compte des changements.** La configuration est lue une fois par message, au premier besoin, puis gardée
pour ce message. Une modification prend effet au message suivant, et un message en cours reste cohérent.

## 5. Persistance et audit

**Table `agent_capability_settings`** (migration `0007_agent_capability_settings`) :

| Colonne | Contenu |
|---|---|
| `scope` | `tool` ou `source` |
| `code` | identifiant de l'outil ou de la source |
| `enabled` | état choisi |
| `updated_by` | utilisateur qui a fait la dernière modification |
| `created_at`, `updated_at` | dates de création et de modification |

Protections :
- contrainte d'unicité sur (`scope`, `code`) ;
- format du code vérifié par une contrainte `CHECK` ;
- trigger `prevent_delete` : une ligne n'est jamais supprimée, on la réactive ;
- droits du rôle applicatif : `SELECT`, `INSERT`, `UPDATE` ;
- aucun accès pour `ai_readonly`.

**Audit.** Chaque changement d'état est journalisé dans `audit_log`, avec `action = agent_config.update`,
`entity_type = agent_capability_settings`, l'auteur, et des détails `{scope, code, previous, enabled}`. Une requête qui
ne change pas l'état n'est pas journalisée.

## 6. Tests (`tests/test_agent_configuration.py`, 17 tests)

| Domaine | Ce qui est vérifié |
|---|---|
| API | Consultation par le personnel. Activation et désactivation d'un outil et d'une source, avec la disponibilité qui en découle. Refus pour un candidat (`403`), un visiteur (`401`), la direction et le responsable d'entretien en modification (`403`). Outil ou source inexistant (`404`). Identifiant invalide ou champ inconnu (`422`). Élément indispensable (`409`). Liste blanche inchangée. |
| Persistance | État relu après création d'une nouvelle application. Audit `previous` / `enabled`. Droits de la table, suppression interdite, aucun accès pour `ai_readonly`. |
| Agent | Outil retiré du plan des règles et candidat informé. Outil absent de la liste présentée au LLM et refusé s'il est demandé. Refus d'un appel successif. Documents officiels jamais consultés quand la source est désactivée. Catalogue jamais lu (y compris pour reconnaître les formations) quand il est désactivé. Profil enregistré ignoré. Réactivation effective au message suivant, sans redémarrage. Les refus de sécurité de SA-63 restent appliqués. |

## 7. Limites

- La configuration est **globale** : elle n'est pas propre à un établissement. Un responsable IIT ou ISB modifie donc
  le comportement de l'agent pour tous les candidats. Un périmètre par établissement serait une évolution du Dashboard.
- La route historique `/chat/messages` (SA-34/37) n'utilise pas les outils de l'agent : elle n'est pas concernée.
