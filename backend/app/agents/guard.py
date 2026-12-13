"""SA-63 — Contrôle de l'exécution des outils de l'agent (appelé par ``tool_calling.execute_call``).

Chaque appel d'outil passe, dans l'ordre :

1. **liste blanche** (registre) et **validation Pydantic** des arguments (``tool_calling``) ;
2. **autorisation** (``authorize``) : les outils qui préparent une démarche (préinscription, rendez-vous) sont
   réservés aux candidats et aux visiteurs ; un compte du personnel ne peut pas en créer pour un candidat. Le
   périmètre du candidat est structurel : aucun outil ne reçoit d'identifiant de candidat ou de conversation, ils
   viennent du contexte authentifié ;
3. **budget** d'appels par tour (``AGENT_MAX_TOOL_CALLS``, dans ``nodes.execute_steps``) et **délai du tour**
   (``AGENT_TURN_TIMEOUT_S``) : au-delà, les étapes restantes sont abandonnées ;
4. **délai de l'outil** (``AGENT_TOOL_TIMEOUT_S``) : un outil plus lent voit son résultat écarté (``timeout``) ; les
   appels réseau (LLM, embeddings) ont en plus leur propre délai HTTP ;
5. **journalisation** dans ``audit_log`` (``actor_type = ai_agent``) : outil, agent, type, origine, statut, durée,
   noms des arguments — jamais leurs valeurs ni le message du candidat.
"""

import logging
import time
from typing import Any

from app.agents.state import AgentContext
from app.agents.tools.base import AgentTool, ToolKind
from app.core.config import get_settings
from app.models import AuditLog
from app.models.applications import ActorType
from app.models.identity import RoleCode

logger = logging.getLogger("smartcampus.agent")

ACTION_AGENT = "action"
AUDIT_ACTION = "agent.tool_call"


def actor_kind(ctx: AgentContext) -> str:
    """``visitor`` (sans compte), ``candidate`` ou ``staff`` (tout autre rôle)."""
    if ctx.user is None:
        return "visitor"
    return "candidate" if RoleCode.candidate in ctx.user.role_codes else "staff"


def authorize(ctx: AgentContext, tool: AgentTool) -> str | None:
    """Code de refus, ou None si l'appel est autorisé pour cet utilisateur."""
    if tool.agent == ACTION_AGENT and tool.kind == ToolKind.write and actor_kind(ctx) == "staff":
        return "candidate_only"  # le personnel ne prépare pas de démarche au nom d'un candidat via l'agent
    return None


def start_turn(ctx: AgentContext) -> None:
    ctx.extras["deadline"] = time.monotonic() + get_settings().agent_turn_timeout_s
    ctx.extras["tool_calls_executed"] = 0


def turn_expired(ctx: AgentContext) -> bool:
    deadline = ctx.extras.get("deadline")
    return deadline is not None and time.monotonic() > deadline


def tool_too_slow(duration_ms: float) -> bool:
    return duration_ms > get_settings().agent_tool_timeout_s * 1000


def audit(ctx: AgentContext, record: dict[str, Any]) -> None:
    """Trace de l'appel dans audit_log (append-only). Aucune donnée personnelle ni valeur d'argument."""
    details = {k: record.get(k) for k in ("tool", "agent", "kind", "origin", "status", "duration_ms",
                                          "argument_names", "error")}
    ctx.db.add(AuditLog(actor_type=ActorType.ai_agent, actor_user_id=ctx.user.id if ctx.user else None,
                        action=AUDIT_ACTION, entity_type="conversations", entity_id=ctx.conversation.id,
                        details=details))
    if record.get("status") in ("unknown_tool", "invalid_arguments", "refused", "timeout"):
        logger.warning("Agent : appel %s refusé ou interrompu (%s), conversation %s", record.get("tool"),
                       record.get("status"), ctx.conversation.id)
