"""SA-45 — découpage des documents en passages cohérents (chunks) associés à leurs informations de source.

Stratégie « par sections, puis par taille » (``STRATEGY``) :

1. Les titres extraits (SA-44) forment le chemin de section, ex. « Admission > Pièces à fournir ».
   **Un passage ne mélange jamais deux sections** : la citation d'une source reste précise.
2. Dans une section, paragraphes, listes et tableaux sont regroupés jusqu'à ``max_chars`` (1 200 caractères par
   défaut, soit ~250-300 tokens) : assez pour répondre à une question, assez court pour rester ciblé.
3. Un paragraphe trop long est coupé en fin de phrase (jamais au milieu d'un mot) ; un tableau, entre deux lignes.
4. Recouvrement : les dernières phrases d'un passage (jusqu'à ``overlap_chars``) sont reprises au début du
   suivant dans la même section, pour ne pas perdre une information à cheval sur deux passages.
5. Un reste trop court (< ``min_chars``) est rattaché au passage précédent de la même section.
6. Le texte vectorisé = petit en-tête de contexte (document, établissement, formation, section) + contenu :
   un passage isolé reste compréhensible par le modèle d'embeddings.
"""

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from app.rag.extraction import BlockKind, TextBlock

STRATEGY = "sections-puis-taille/v1"

_SENTENCE_END_RE = re.compile(r"(?<=[.!?…;])\s+(?=[\"«(\[]?[A-ZÀ-ÖØ-Ý0-9])")


@dataclass(frozen=True)
class ChunkingConfig:
    max_chars: int = 1200
    overlap_chars: int = 150
    min_chars: int = 200

    def __post_init__(self) -> None:
        if not 0 <= self.overlap_chars < self.max_chars // 2:
            raise ValueError("overlap_chars doit être inférieur à la moitié de max_chars")
        if not 0 <= self.min_chars < self.max_chars:
            raise ValueError("min_chars doit être inférieur à max_chars")

    def as_dict(self) -> dict[str, Any]:
        return {"strategy": STRATEGY, "max_chars": self.max_chars, "overlap_chars": self.overlap_chars,
                "min_chars": self.min_chars}


@dataclass(frozen=True)
class SourceInfo:
    """Informations de source rattachées à chaque passage (affichées et citées par l'agent)."""

    title: str
    version: str
    doc_type: str
    document_id: int | None = None
    institution_code: str | None = None
    program_code: str | None = None
    program_title: str | None = None
    language: str = "fr"

    def as_dict(self) -> dict[str, Any]:
        return {"document_id": self.document_id, "title": self.title, "version": self.version,
                "doc_type": self.doc_type, "institution_code": self.institution_code,
                "program_code": self.program_code, "program_title": self.program_title, "language": self.language}


def estimate_tokens(text: str) -> int:
    """Estimation sans tokenizer : ~4 caractères par token pour du français (ordre de grandeur pour bge-m3)."""
    return max(1, math.ceil(len(text) / 4))


@dataclass(frozen=True)
class Chunk:
    index: int
    content: str
    heading_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    source: SourceInfo
    config: ChunkingConfig = field(default_factory=ChunkingConfig)

    @property
    def section_title(self) -> str | None:
        return " > ".join(self.heading_path)[:255] or None

    @property
    def token_count(self) -> int:
        return estimate_tokens(self.content)

    def embedding_text(self) -> str:
        """Texte envoyé au modèle d'embeddings : contexte de source + contenu."""
        context = [f"Document : {self.source.title} ({self.source.doc_type}, version {self.source.version})"]
        if self.source.institution_code:
            context.append(f"Établissement : {self.source.institution_code}")
        if self.source.program_title:
            context.append(f"Formation : {self.source.program_title}")
        if self.heading_path:
            context.append(f"Section : {' > '.join(self.heading_path)}")
        return "\n".join(context) + "\n\n" + self.content

    def metadata(self) -> dict[str, Any]:
        """Stocké dans document_chunks.chunk_metadata."""
        return {
            "heading_path": list(self.heading_path),
            "page_start": self.page_start,
            "page_end": self.page_end,
            "chars": len(self.content),
            "source": self.source.as_dict(),
            "chunker": self.config.as_dict(),
        }


@dataclass(frozen=True)
class _Piece:
    text: str
    page: int | None
    block: int            # morceaux d'un même bloc : recollés avec ``joiner`` ; blocs différents : saut de ligne
    joiner: str = " "
    overlap: bool = False
    table: bool = False   # ligne(s) de tableau


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END_RE.split(text) if s.strip()]


def _split_words(text: str, max_chars: int) -> list[str]:
    parts, current = [], ""
    for word in text.split():
        if current and len(current) + 1 + len(word) > max_chars:
            parts.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        parts.append(current)
    return parts


def _sections(blocks: Sequence[TextBlock]) -> list[tuple[tuple[str, ...], list[TextBlock]]]:
    sections: list[tuple[tuple[str, ...], list[TextBlock]]] = []
    path: list[tuple[int, str]] = []
    units: list[TextBlock] = []
    for block in blocks:
        if block.kind is BlockKind.heading:
            if units:
                sections.append((tuple(title for _, title in path), units))
                units = []
            while path and path[-1][0] >= block.level:
                path.pop()
            path.append((block.level, block.text))
        elif block.text.strip():
            units.append(block)
    if units:
        sections.append((tuple(title for _, title in path), units))
    return sections


def _pieces(units: list[TextBlock], max_chars: int) -> list[_Piece]:
    pieces: list[_Piece] = []
    for number, block in enumerate(units):
        text = f"- {block.text}" if block.kind is BlockKind.list_item else block.text
        is_table = block.kind is BlockKind.table
        joiner = "\n" if is_table else " "
        if len(text) <= max_chars:
            pieces.append(_Piece(text, block.page, number, joiner, table=is_table))
            continue
        parts = text.split("\n") if is_table else split_sentences(text)
        for part in parts:
            for sub in (_split_words(part, max_chars) if len(part) > max_chars else [part]):
                pieces.append(_Piece(sub, block.page, number, joiner, table=is_table))
    return pieces


def _join(pieces: Sequence[_Piece]) -> str:
    text = ""
    for i, piece in enumerate(pieces):
        if i == 0:
            text = piece.text
        else:
            text += (piece.joiner if piece.block == pieces[i - 1].block else "\n") + piece.text
    return text


def _overlap(group: list[_Piece], overlap_chars: int) -> list[_Piece]:
    """Dernières phrases entières du passage (au plus ``overlap_chars``), reprises au début du suivant."""
    if overlap_chars == 0:
        return []
    last = group[-1]
    if last.table:  # tableau : la dernière ligne entière, ou rien (jamais une demi-ligne hors contexte)
        row = last.text.split("\n")[-1]
        return [_Piece(row, last.page, last.block, last.joiner, overlap=True, table=True)] \
            if len(row) <= overlap_chars else []
    tail: list[str] = []
    for sentence in reversed(split_sentences(last.text)):
        if sum(len(s) + 1 for s in tail) + len(sentence) > overlap_chars:
            break
        tail.insert(0, sentence)
    if not tail:
        return []
    return [_Piece(" ".join(tail), last.page, last.block, last.joiner, overlap=True)]


def _pack(pieces: list[_Piece], config: ChunkingConfig) -> list[list[_Piece]]:
    groups: list[list[_Piece]] = []
    current: list[_Piece] = []
    for piece in pieces:
        has_new = any(not p.overlap for p in current)
        if has_new and len(_join([*current, piece])) > config.max_chars:
            groups.append(current)
            current = _overlap(current, config.overlap_chars)
        current.append(piece)
    new = [p for p in current if not p.overlap]
    if new:
        previous = groups[-1] if groups else None
        if (previous is not None and len(_join(new)) < config.min_chars
                and len(_join([*previous, *new])) <= config.max_chars * 1.25):
            groups[-1] = [*previous, *new]
        else:
            groups.append(current)
    return groups


def chunk_blocks(
    blocks: Sequence[TextBlock], source: SourceInfo, config: ChunkingConfig | None = None
) -> list[Chunk]:
    """Découpe le texte extrait d'un document en passages ordonnés (index 0..n-1)."""
    config = config or ChunkingConfig()
    chunks: list[Chunk] = []
    for path, units in _sections(blocks):
        for group in _pack(_pieces(units, config.max_chars), config):
            pages = [p.page for p in group if p.page is not None]
            chunks.append(Chunk(
                index=len(chunks), content=_join(group), heading_path=path,
                page_start=min(pages) if pages else None, page_end=max(pages) if pages else None,
                source=source, config=config,
            ))
    return chunks
