# Préinscription et rendez-vous (SA-73 : SA-74, SA-75, SA-76)

## SA-74 — Préinscription

Migration `0011_preinscription_review`. Service `app/services/preinscriptions.py`.

| Espace | Route | Rôle |
|---|---|---|
| Candidat | `/api/v1/dossiers/me/preinscriptions` | `candidate` |
| Responsable | `/api/v1/preinscriptions` | `responsable_iit`, `responsable_isb` (leur établissement), `admin` |

Cycle : `draft` → `submitted` → `under_review` → `validated` | `rejected` ; `draft` / `submitted` → `cancelled`.
Les transitions sont aussi contrôlées en base (`guard_preinscription_transition`), `reviewed_by` doit être un
responsable humain (`assert_human_responsable`), un refus exige un commentaire (au moins 10 caractères).

- **Création** : formation publiée, campagne ouverte de l'établissement (dossier créé si besoin), une préinscription
  par formation, `PREINSCRIPTION_MAX_CHOICES` vœux en cours au plus. Codes 409 : `preinscription_exists`,
  `preinscription_cancelled`, `too_many_choices`, `campaign_closed`.
- **Éligibilité indicative** (`GET /eligibilite?formation_id=` ou `/{id}/eligibilite`) : profil complet (bloquant),
  campagne ouverte, niveau requis (prérequis), section et moyenne du bac (conditions d'admission). Verdict
  `eligible` / `to_verify` / `not_eligible` / `incomplete` ; jamais une décision.
- **Soumission** : l'éligibilité est figée dans `eligibility`, le dossier passe `in_progress`, notification in-app.
- **Examen et décision** (responsable) : `POST /{id}/examen`, `POST /{id}/decision` ; notification du candidat.

## SA-75 — Rendez-vous

Migration `0012_appointment_slots`. Service `app/services/appointments.py`.

| Espace | Route |
|---|---|
| Candidat | `/api/v1/dossiers/me/rendez-vous` (créneaux, réservation, confirmation, report, annulation) |
| Personnel | `/api/v1/rendez-vous` (créneaux, fermeture, liste, annulation, présence) |

- Les responsables publient des **créneaux** (`appointment_slots`, motif `orientation` ou `interview`, formation
  facultative, au moins une heure à l'avance, sans chevauchement : 409 `slot_overlap`).
- Le candidat réserve un créneau ouvert : un seul rendez-vous actif par créneau (index unique partiel) et par motif ;
  un entretien exige une préinscription soumise (409 `preinscription_required`) ; délai minimal
  `APPOINTMENT_MIN_LEAD_HOURS` (409 `slot_too_soon`).
- Confirmation, report (au plus `APPOINTMENT_MAX_RESCHEDULES`, l'ancien rendez-vous est annulé et relié par
  `rescheduled_from_id`) et annulation jusqu'au délai minimal (409 `too_late`).
- Notifications : confirmation immédiate et rappel planifié `APPOINTMENT_REMINDER_HOURS` avant ; rappels annulés en
  cas de report ou d'annulation.
- Le personnel note la présence (`completed` / `no_show`) une fois le rendez-vous commencé.

## SA-76 — Accompagnement par l'agent

Trois outils en lecture (agent `action`) et un outil d'écriture enrichi :

| Outil | Rôle |
|---|---|
| `check_preinscription_eligibility` | éligibilité indicative du candidat connecté avant de préparer la préinscription |
| `list_appointment_slots` | 5 prochains créneaux disponibles (établissement, motif, formation) |
| `get_application_status` | suivi : préinscriptions (statut, prochaine étape) et rendez-vous à venir |
| `prepare_appointment` | accepte `slot_id` : la demande porte sur un créneau précis ; à la validation humaine, le backend réserve le créneau s'il est toujours libre, sinon la demande passe `failed` avec le motif |

Intention `application_status` (« où en est ma préinscription ? », « mes rendez-vous », « win wselt el dossier »).
Plans : éligibilité puis préparation pour un candidat connecté ; créneaux puis demande de rendez-vous. Un visiteur
n'accède à aucune donnée de dossier (`refused` + invitation à se connecter). L'agent ne soumet, ne réserve et ne
décide jamais seul : la confirmation du candidat et la validation d'un responsable restent obligatoires (SA-63).
