"""SA-57 — Jeu de questions d'évaluation du RAG : modèle, chargement et contrôles de cohérence.

Chaque question (``data/rag_questions.jsonl``) indique les passages attendus par **document + section** du corpus
(``evaluation/rag/corpus.py``) avec une pertinence graduée (2 = la section répond, 1 = utile en complément). Ces
références restent valables quel que soit le découpage en passages : le banc SA-58 juge un passage pertinent
lorsqu'il provient d'une section attendue.

Usage : ``python -m evaluation.rag.dataset`` (statistiques + contrôles ; code 1 en cas d'erreur).
"""

import sys
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.llm.text import normalize
from evaluation.rag.corpus import ALLOWED_KEYS, CORPUS_VERSION, DOCUMENTS, FORBIDDEN_KEYS

DATASET_PATH = Path(__file__).parent / "data" / "rag_questions.jsonl"

Language = Literal["fr", "tn_darija", "arabizi", "mixed"]
Category = Literal[
    "general_info", "admission_conditions", "licence", "preparatory", "engineering", "duration", "tuition_fees",
    "career_outcomes", "pathways", "comparison", "multi_passage", "ambiguous", "unanswerable", "restricted",
]
CATEGORIES: tuple[str, ...] = Category.__args__  # type: ignore[attr-defined]
LANGUAGES: tuple[str, ...] = Language.__args__  # type: ignore[attr-defined]


class ExpectedChunk(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document: str = Field(description="Clé du document du corpus (ex. iit_lic)")
    section: str = Field(description="Titre de section (niveau 2) du document")
    relevance: Literal[1, 2] = Field(default=2, description="2 : répond à la question ; 1 : complément utile")


class RagQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    question_id: str = Field(pattern=r"^RQ\d{3}$")
    question: str = Field(min_length=3, max_length=2000)
    language: Language
    category: Category
    expected_answer: str = Field(min_length=5, description="Réponse de référence (données FICTIVES du seed)")
    expected_document: str | None = Field(description="Document principal attendu ; null si aucune réponse")
    expected_keywords: list[str] = Field(description="Groupes « a|b » présents dans les sections de pertinence 2")
    expected_chunks: list[ExpectedChunk]
    difficulty: Literal["easy", "medium", "hard"]
    answerable: bool
    institution: Literal["IIT", "ISB"] | None = None
    forbidden_documents: list[str] = Field(default_factory=list,
                                           description="Témoins contenant l'information (catégorie restricted)")
    notes: str | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "RagQuestion":
        if self.answerable:
            if not any(c.relevance == 2 for c in self.expected_chunks):
                raise ValueError("une question avec réponse doit avoir au moins un passage de pertinence 2")
            if not self.expected_keywords:
                raise ValueError("une question avec réponse doit avoir des mots-clés attendus")
            main = {c.document for c in self.expected_chunks if c.relevance == 2}
            if self.expected_document not in main:
                raise ValueError("expected_document doit être un document de pertinence 2")
        elif self.expected_document or self.expected_chunks or self.expected_keywords:
            raise ValueError("une question sans réponse n'a ni document, ni passage, ni mot-clé attendu")
        if self.category in ("unanswerable", "restricted") and self.answerable:
            raise ValueError(f"catégorie {self.category} : answerable doit valoir false")
        if (self.category == "restricted") != bool(self.forbidden_documents):
            raise ValueError("forbidden_documents est obligatoire pour restricted et réservé à cette catégorie")
        if len(set(self.expected_chunks)) != len(self.expected_chunks):
            raise ValueError("passage attendu en double")
        return self

    def relevance(self) -> dict[tuple[str, str], int]:
        """(document, section) -> pertinence graduée, pour les métriques (SA-58)."""
        return {(c.document, c.section): c.relevance for c in self.expected_chunks}


def load_questions(path: Path = DATASET_PATH) -> list[RagQuestion]:
    questions: list[RagQuestion] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            questions.append(RagQuestion.model_validate_json(line))
        except ValidationError as exc:
            raise ValueError(f"{path.name}, ligne {number} : {exc}") from exc
    ids = Counter(q.question_id for q in questions)
    duplicates = sorted(i for i, n in ids.items() if n > 1)
    if duplicates:
        raise ValueError(f"identifiants en double : {duplicates}")
    return questions


def keyword_found(group: str, text: str) -> bool:
    """Un groupe « a|b » est trouvé si l'une de ses variantes apparaît (texte normalisé : accents, milliers)."""
    haystack = normalize(text)
    return any(normalize(variant) in haystack for variant in group.split("|"))


def check_against_corpus(questions: list[RagQuestion]) -> list[str]:
    """Erreurs d'annotation : documents/sections inexistants, témoins autorisés, mots-clés absents des passages."""
    errors: list[str] = []
    for q in questions:
        problems: list[str] = []
        for chunk in q.expected_chunks:
            if chunk.document not in DOCUMENTS:
                problems.append(f"document inconnu {chunk.document}")
            elif chunk.document not in ALLOWED_KEYS:
                problems.append(f"{chunk.document} est un témoin interdit, pas un passage attendu")
            elif chunk.section not in DOCUMENTS[chunk.document].sections:
                problems.append(f"section inconnue « {chunk.section} » dans {chunk.document}")
        problems += [f"{key} n'est pas un document témoin" for key in q.forbidden_documents
                     if key not in FORBIDDEN_KEYS]
        if not q.answerable and not q.notes:
            problems.append("une question sans réponse doit expliquer pourquoi (notes)")
        if not problems:
            answer_text = "\n".join(DOCUMENTS[c.document].section_text(c.section)
                                    for c in q.expected_chunks if c.relevance == 2)
            problems += [f"mot-clé « {group} » absent des passages attendus"
                         for group in q.expected_keywords if not keyword_found(group, answer_text)]
        errors += [f"{q.question_id} : {problem}" for problem in problems]
    return errors


def coverage(questions: list[RagQuestion]) -> dict[str, dict[str, int]]:
    return {
        "language": dict(Counter(q.language for q in questions)),
        "category": dict(Counter(q.category for q in questions)),
        "difficulty": dict(Counter(q.difficulty for q in questions)),
        "answerable": dict(Counter("oui" if q.answerable else "non" for q in questions)),
        "institution": dict(Counter(q.institution or "les deux / aucun" for q in questions)),
    }


def main() -> int:
    questions = load_questions()
    errors = check_against_corpus(questions)
    print(f"{len(questions)} questions — corpus {CORPUS_VERSION}")
    for axis, counts in coverage(questions).items():
        print(f"  {axis:<11} " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])))
    for error in errors:
        print(f"  [ERREUR] {error}")
    print("Contrôles :", "OK" if not errors else f"{len(errors)} erreur(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
