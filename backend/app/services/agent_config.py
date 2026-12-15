"""SA-67 — Configuration des outils et des sources de l'agent (API du futur Dashboard responsable).

* Liste fermée : seuls les outils de la liste blanche (``agents.tools.registry``) et les sources prédéfinies
  (``agents.tools.base.SOURCES``) existent ; un autre identifiant donne 404, rien ne peut être ajouté.
* Les éléments indispensables (``configurable=False``) ne peuvent pas être désactivés (409).
* Persistance : ``agent_capability_settings`` ; sans ligne, l'élément est activé (comportement d'origine).
* Chaque changement d'état est journalisé dans ``audit_log`` (auteur, élément, ancien et nouvel état).
* L'agent relit la configuration à chaque message (``agents.capabilities``) : aucun redémarrage n'est nécessaire.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.capabilities import CATEGORIES, load_settings, load_state
from app.agents.tools.base import SOURCES
from app.agents.tools.registry import REGISTRY
from app.core.errors import ConflictError, NotFoundError
from app.models import AgentCapabilitySetting, AuditLog, User
from app.models.agent import AgentCapabilityScope

AUDIT_ACTION = "agent_config.update"


def _settings_by_key(db: Session) -> dict[tuple[AgentCapabilityScope, str], AgentCapabilitySetting]:
    return {(s.scope, s.code): s for s in load_settings(db)}


def _change(setting: AgentCapabilitySetting | None) -> dict[str, Any]:
    return {"updated_at": setting.updated_at if setting else None,
            "updated_by": setting.updated_by if setting else None}


def tool_views(db: Session) -> list[dict[str, Any]]:
    settings, state = _settings_by_key(db), load_state(db)
    views = []
    for tool in REGISTRY.tools:
        setting = settings.get((AgentCapabilityScope.tool, tool.name))
        views.append({
            "id": tool.name, "name": tool.title, "description": tool.description, "category": tool.agent,
            "category_label": CATEGORIES.get(tool.agent, tool.agent), "kind": tool.kind.value,
            "sources": list(tool.sources), "configurable": tool.configurable,
            "enabled": tool.name not in state.disabled_tools, "available": state.blocked(tool) is None,
            "unavailable_reason": state.blocked(tool), **_change(setting),
        })
    return views


def source_views(db: Session) -> list[dict[str, Any]]:
    settings, state = _settings_by_key(db), load_state(db)
    return [{
        "id": source.code, "name": source.name, "description": source.description,
        "configurable": source.configurable, "enabled": state.source_enabled(source.code),
        "tools": [t.name for t in REGISTRY.tools if source.code in t.sources],
        **_change(settings.get((AgentCapabilityScope.source, source.code))),
    } for source in SOURCES.values()]


def _set(db: Session, scope: AgentCapabilityScope, code: str, enabled: bool, user: User) -> None:
    setting = db.scalars(select(AgentCapabilitySetting).where(
        AgentCapabilitySetting.scope == scope, AgentCapabilitySetting.code == code).with_for_update()).one_or_none()
    previous = True if setting is None else setting.enabled
    if setting is None:
        setting = AgentCapabilitySetting(scope=scope, code=code, enabled=enabled, updated_by=user.id)
        db.add(setting)
    elif previous == enabled:
        return  # aucun changement : rien à enregistrer ni à journaliser
    else:
        setting.enabled, setting.updated_by = enabled, user.id
    db.flush()
    db.add(AuditLog(actor_type="user", actor_user_id=user.id, action=AUDIT_ACTION,
                    entity_type="agent_capability_settings", entity_id=setting.id,
                    details={"scope": scope.value, "code": code, "previous": previous, "enabled": enabled}))
    try:
        db.commit()
    except IntegrityError:  # deux modifications simultanées du même élément
        db.rollback()
        raise ConflictError("La configuration a été modifiée en même temps. Réessayez.") from None


def set_tool(db: Session, tool_id: str, enabled: bool, user: User) -> dict[str, Any]:
    if tool_id not in REGISTRY:
        raise NotFoundError("Outil inconnu : seuls les outils prédéfinis de l'agent sont configurables.",
                            code="unknown_tool")
    if not REGISTRY.get(tool_id).configurable:
        raise ConflictError("Cet outil est indispensable au fonctionnement de l'agent et ne peut pas être désactivé.",
                            code="not_configurable")
    _set(db, AgentCapabilityScope.tool, tool_id, enabled, user)
    return next(v for v in tool_views(db) if v["id"] == tool_id)


def set_source(db: Session, source_id: str, enabled: bool, user: User) -> dict[str, Any]:
    if source_id not in SOURCES:
        raise NotFoundError("Source inconnue : seules les sources prédéfinies de l'agent sont configurables.",
                            code="unknown_source")
    if not SOURCES[source_id].configurable:
        raise ConflictError("Cette source est indispensable au fonctionnement de l'agent et ne peut pas être "
                            "désactivée.", code="not_configurable")
    _set(db, AgentCapabilityScope.source, source_id, enabled, user)
    return next(v for v in source_views(db) if v["id"] == source_id)
