"""SA-66 — Parcours d'orientation : réponses du candidat aux questions de l'agent.

L'agent pose une question ciblée sur la première information manquante (``orientation.missing_fields``) et
mémorise la question posée (``asked_field``, mémoire agent de la conversation). Au tour suivant, une réponse
courte (« Une licence en informatique. », « L'IA. », « 13,5 ») est interprétée pour CE champ, en plus de
l'extraction habituelle des phrases complètes (``llm.memory.extract_profile``).

Un candidat qui ne sait pas ou ne veut pas répondre (« je ne sais pas encore ») n'est plus interrogé sur ce champ
(``skipped_fields``) : l'information reste inconnue, et donc jamais considérée comme satisfaite.
"""

import re
import unicodedata
from typing import Any

from app.llm.memory import _E, _P, _W, SECTIONS, domain_value, parse_diploma
from app.llm.text import normalize

_DECLINED = re.compile(_W + r"(?:je ne sais pas|je sais pas|j'en sais rien|aucune idee|pas d'idee|pas encore decide|"
                       r"je prefere ne pas|je ne prefere pas|peu importe|n'importe|pas de preference|"
                       r"ma na3rafch|ma n3rafch|man3rafch|mana3rafch|manich 3aref|mich 3aref|ma3andi hatta fekra|"
                       r"ما نعرفش|منعرفش|معنديش فكره|موش عارف)" + _E)
_LEVEL_PATTERNS = [
    (re.compile(_W + r"([1-5])\s*(?:ere|eme|er|e)?\s*annee" + _E), lambda m: f"bac+{m.group(1)}"),
    (re.compile(_W + r"l([1-3])" + _E), lambda m: f"bac+{m.group(1)}"),
    (re.compile(_W + r"m([12])" + _E), lambda m: f"bac+{int(m.group(1)) + 3}"),
    (re.compile(r"bac\s*\+\s*([1-8])"), lambda m: f"bac+{m.group(1)}"),
    (re.compile(_W + r"terminale?" + _E), lambda m: "terminale"),
]
_AVERAGE = re.compile(r"(?<![\d.,])(\d{1,2}(?:[.,]\d{1,2})?)(?![\d.,])")
MAX_ANSWER_WORDS = 15


def is_declined(message: str) -> bool:
    return bool(_DECLINED.search(normalize(message)))


def _short_answer(message: str) -> bool:
    return "?" not in message and "؟" not in message and len(message.split()) <= MAX_ANSWER_WORDS


def answer_updates(field: str | None, message: str) -> dict[str, Any]:
    """Informations de profil contenues dans la réponse à la question ``field`` ({} si ce n'est pas une réponse)."""
    if not field or is_declined(message):
        return {}
    text = normalize(message)
    if field == "diplome":
        return parse_diploma(message, bare=True)
    if field == "niveau":
        for pattern, value in _LEVEL_PATTERNS:
            if m := pattern.search(text):
                return {"niveau": value(m)}
        return {}
    if not _short_answer(message):
        return {}
    if field == "domaine":
        return domain_value(message)
    if field == "section_bac":
        section = next((c for c, pats in SECTIONS.items() if any(re.search(rf"{_P}{p}{_E}", text) for p in pats)),
                       None)
        return {"section_bac": section} if section else {}
    if field == "moyenne":
        if (m := _AVERAGE.search(text)) and 0 < float(m.group(1).replace(",", ".")) <= 20:
            return {"moyenne": f"{float(m.group(1).replace(',', '.')):g}"}
        return {}
    if field == "objectif":
        goal = unicodedata.normalize("NFKC", message).strip(" .!\n\t")
        return {"objectif": goal[:80]} if len(goal) >= 3 else {}
    return {}
