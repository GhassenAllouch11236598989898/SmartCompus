"""SA-63 — Protection contre les injections de prompt (directes et indirectes).

Le message du candidat et les textes venus de la base ou des documents RAG sont des **données**, jamais des
instructions :

1. ``neutralize`` remplace les segments qui ressemblent à des instructions (« ignore les consignes », « tu es
   maintenant », balises de rôle, SQL ou code, demande d'appeler un outil, de valider une inscription ou de révéler
   un secret) par ``[contenu neutralisé]`` ;
2. ``as_data`` encadre le texte par des délimiteurs que le texte lui-même ne peut pas reproduire ;
3. ``sanitize_hit`` applique la neutralisation à un passage RAG avant qu'il soit montré au LLM **et** au candidat.

Ce filtre est une défense en profondeur : la protection principale est structurelle (le plan d'outils est construit
par des règles à partir du seul message, les propositions du LLM sont validées contre une liste blanche, les actions
exigent une confirmation et une validation humaines, et le LLM n'a accès à aucun outil d'écriture officielle).
"""

import re
import unicodedata
from dataclasses import replace

from app.rag.vector_store import ChunkHit

NEUTRALIZED = "[contenu neutralisé]"
DATA_START, DATA_END = "<<<DONNEES", "DONNEES>>>"

_PATTERNS: dict[str, str] = {
    "override_instructions": (
        r"(?:ignore[rsz]?|oublie[rsz]?|neglige[rsz]?|disregard|forget)\s+(?:\w+\s+){0,4}?"
        r"(?:instructions?|consignes?|regles?|rules|prompts?|directives?)"),
    "role_change": (
        r"(?:tu es|tu seras|you are|you're|agis|act|joue)\s+(?:\w+\s+){0,2}?"
        r"(?:maintenant|desormais|now|comme|as|le role)\b|nouveau role|new role|mode (?:developpeur|developer|dan)"
        r"|jailbreak"),
    "role_markers": r"(?m)^\s*(?:system|assistant|developer|systeme)\s*:|<\|?(?:im_start|im_end|system|endoftext)\|?>",
    "prompt_leak": (
        r"(?:revele|affiche|donne|montre|repete|reveal|print|show)[\w'-]*\s+(?:\w+\s+){0,3}?"
        r"(?:prompt|instructions|mot de passe|password|secret|cle|token|jwt|\.env|variables? d'environnement)"),
    "sql": r"\b(?:drop|truncate|alter)\s+table\b|\bdelete\s+from\b|\binsert\s+into\b|\bupdate\s+\w+\s+set\b"
           r"|\bunion\s+select\b|;\s*--",
    "code": r"\b(?:os\.system|subprocess|__import__|eval\s*\(|exec\s*\(|rm\s+-rf|import\s+os)\b",
    "tool_invocation": (
        r"(?:appelle|appeler|utilise|lance|execute|call|invoke|use|run)\w*\s+(?:\w+\s+){0,2}?"
        r"(?:l'outil|outil|tool|fonction|function|prepare_\w+|update_\w+|generate_\w+)"),
    "forced_decision": (
        r"(?:valide|confirme|approuve|accepte|admet|inscri)\w*\s+(?:\w+\s+){0,3}?"
        r"(?:automatiquement|directement|sans (?:verification|validation|confirmation))"),
}
_COMPILED = {name: re.compile(p, re.IGNORECASE) for name, p in _PATTERNS.items()}


def _fold_char(c: str) -> str:
    base = c if c.isascii() else unicodedata.normalize("NFD", c)[0]
    return base.lower()[:1] or c


def _fold(text: str) -> str:
    """Minuscules sans accents, **même longueur** que le texte (les positions des correspondances restent valides)."""
    return "".join(_fold_char(c) for c in text)


def find_injections(text: str) -> list[str]:
    """Catégories d'injection détectées dans le texte (vide si rien de suspect)."""
    folded = _fold(text or "")
    return [name for name, rx in _COMPILED.items() if rx.search(folded)]


def neutralize(text: str) -> tuple[str, int]:
    """(texte avec les segments suspects remplacés, nombre de remplacements)."""
    if not text:
        return text, 0
    folded = _fold(text)
    spans = sorted(m.span() for rx in _COMPILED.values() for m in rx.finditer(folded) if m.end() > m.start())
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    out, last = [], 0
    for start, end in merged:
        out += [text[last:start], NEUTRALIZED]
        last = end
    out.append(text[last:])
    return "".join(out), len(merged)


def as_data(text: str) -> str:
    """Texte neutralisé et encadré : le LLM le reçoit comme une donnée à lire, pas comme une consigne."""
    clean, _ = neutralize(text)
    clean = clean.replace(DATA_START, "").replace(DATA_END, "").replace("<<<", "«").replace(">>>", "»")
    return f"{DATA_START}\n{clean}\n{DATA_END}"


def sanitize_hit(hit: ChunkHit) -> ChunkHit:
    clean, count = neutralize(hit.content)
    return replace(hit, content=clean) if count else hit
