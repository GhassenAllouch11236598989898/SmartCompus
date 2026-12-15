"""SA-44 — extraction du texte des documents officiels (PDF et DOCX).

Le texte est restitué en **blocs ordonnés** (titre, paragraphe, élément de liste, tableau) afin que le découpage
(SA-45) respecte les sections du document. Les titres sont repérés quand c'est possible :

- DOCX : styles Word « Titre 1..9 » / « Heading 1..9 » / « Titre » (y compris styles dérivés), niveau hiérarchique
  explicite, ou court paragraphe entièrement en gras ;
- PDF : ligne en police plus grande que le corps du texte, ou courte ligne entièrement en gras
  (cas des documents Word exportés en PDF : « 1. Contexte et motivation »).

Nettoyages : en-têtes / pieds de page répétés et numéros de page retirés (PDF), sommaires ignorés, ligatures et
césures de fin de ligne réparées, tableaux reconstruits ligne par ligne (« En-tête : valeur ; ... »).

Chaque extraction est **qualifiée** (``ExtractionStatus``) et les problèmes sont listés :
- ``ok`` : tout le texte a été lu ;
- ``partial`` : extraction incomplète (page scannée sans texte, texte illisible, zone de texte non lue...) ;
- ``unreadable`` : aucun texte exploitable (scan sans OCR, PDF protégé par mot de passe, fichier corrompu).
"""

import enum
import io
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from importlib.metadata import version
from typing import Any

import docx
import pymupdf
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from app.core.storage import DocumentFormat, detect_format
from app.models.catalog import ExtractionStatus

EXTRACTOR = f"smartcampus-extraction/1 (pymupdf {pymupdf.VersionBind}, python-docx {version('python-docx')})"
if hasattr(pymupdf, "no_recommend_layout"):  # pas de message publicitaire dans les logs de l'API
    pymupdf.no_recommend_layout()

MIN_DOCUMENT_CHARS = 30      # en dessous : aucun texte exploitable
MIN_PAGE_CHARS = 40          # page « vide » si moins de caractères utiles
GARBLED_RATIO = 0.15         # au-delà : texte illisible (police sans table Unicode, encodage cassé)
MARGIN_RATIO = 0.10          # zones haute / basse de la page (en-têtes, pieds de page)
REPEAT_RATIO = 0.5           # texte de marge répété sur >= 50 % des pages : en-tête / pied de page
HEADING_SIZE_RATIO = 1.15    # titre : police >= 115 % du corps du texte
MAX_HEADING_CHARS = 150
MAX_BOLD_HEADING_CHARS = 120

_LIGATURES = str.maketrans({"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st"})
_SPACES = str.maketrans({" ": " ", " ": " ", " ": " ", "​": "", "﻿": "", "­": ""})
_BULLET_RE = re.compile(
    r"^\s*(?:[•●▪■◦‣∙·*\-–—]|\(?\d{1,2}[.)]|[a-zA-Z][.)])\s+"
)
_NUMBERED_RE = re.compile(r"^\s*\(?\d{1,2}(?:\.\d{1,2})*[.)]?\s+\S")
_PAGE_NUMBER_RE = re.compile(r"(?:page\s*)?\d{1,4}(?:\s*(?:/|sur|of|de)\s*\d{1,4})?", re.IGNORECASE)
_TOC_LINE_RE = re.compile(r"(?:\.{4,}|…{2,}|_{4,})\s*\d{1,4}$")
_BAD_CHARS_RE = re.compile(r"[�-\x00-\x08\x0b\x0c\x0e-\x1f]")
_BOLD_FONT_RE = re.compile(r"bold|black|heavy|semibold|demibold", re.IGNORECASE)
_HEADING_STYLE_RE = re.compile(r"^(?:heading|titre|title)\s*(\d)$", re.IGNORECASE)
_HYPHEN_END_RE = re.compile(r"[A-Za-zÀ-ÿ]-$")

UNREADABLE_CODES = {"fichier_illisible", "pdf_protege", "format_non_pris_en_charge", "aucun_texte"}


class BlockKind(str, enum.Enum):
    heading = "heading"
    paragraph = "paragraph"
    list_item = "list_item"
    table = "table"


@dataclass(frozen=True)
class TextBlock:
    kind: BlockKind
    text: str
    level: int = 0           # 1..6 pour un titre
    page: int | None = None  # page d'origine (PDF, ou DOCX quand les sauts de page sont connus)
    # Tableau : cellules nettoyées (1re ligne = en-têtes), pour les lectures structurées (SA-70 : relevés de notes).
    rows: tuple[tuple[str, ...], ...] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class ExtractionIssue:
    code: str
    message: str
    page: int | None = None
    severity: str = "warning"  # warning : extraction incomplète ; info : simple remarque

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "page": self.page, "severity": self.severity}


@dataclass
class ExtractionResult:
    format: DocumentFormat | None
    blocks: list[TextBlock] = field(default_factory=list)
    issues: list[ExtractionIssue] = field(default_factory=list)
    page_count: int | None = None
    pages_with_text: int | None = None
    status: ExtractionStatus = ExtractionStatus.ok

    @property
    def characters(self) -> int:
        return sum(len(b.text) for b in self.blocks)

    @property
    def headings(self) -> int:
        return sum(1 for b in self.blocks if b.kind is BlockKind.heading)

    @property
    def tables(self) -> int:
        return sum(1 for b in self.blocks if b.kind is BlockKind.table)

    @property
    def warnings(self) -> list[ExtractionIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    def text(self) -> str:
        """Texte complet, titres marqués à la façon Markdown (utile pour vérifier une extraction)."""
        parts = []
        for block in self.blocks:
            if block.kind is BlockKind.heading:
                parts.append(f"{'#' * min(block.level, 6)} {block.text}")
            elif block.kind is BlockKind.list_item:
                parts.append(f"- {block.text}")
            else:
                parts.append(block.text)
        return "\n\n".join(parts)

    def report(self) -> dict[str, Any]:
        """Rapport stocké dans source_documents.extraction_report."""
        return {
            "format": self.format.value if self.format else None,
            "status": self.status.value,
            "pages": self.page_count,
            "pages_with_text": self.pages_with_text,
            "characters": self.characters,
            "blocks": len(self.blocks),
            "headings": self.headings,
            "tables": self.tables,
            "issues": [i.as_dict() for i in self.issues],
            "extractor": EXTRACTOR,
        }


# ------------------------------------------------------------------------- outils
def clean_text(text: str) -> str:
    return " ".join(text.translate(_SPACES).translate(_LIGATURES).split())


def garbled_ratio(text: str) -> float:
    """Part de caractères inexploitables (U+FFFD, zone privée Unicode, caractères de contrôle)."""
    useful = _BULLET_RE.sub("", text).strip()
    return len(_BAD_CHARS_RE.findall(useful)) / max(1, len(useful))


def _join_lines(parts: list[str]) -> str:
    """Recolle les lignes d'un paragraphe en réparant les césures (« infor- / matique »)."""
    text = ""
    for part in parts:
        if not text:
            text = part
        elif _HYPHEN_END_RE.search(text):
            # « infor- / matique » -> « informatique » ; « Bac- / Sciences » -> « Bac-Sciences »
            text = text[:-1] + part if part[:1].islower() else text + part
        else:
            text = f"{text} {part}"
    return text


def _strip_bullet(text: str) -> str:
    return _BULLET_RE.sub("", text, count=1).strip()


def _merge_complementary_columns(grid: list[list[str]]) -> list[list[str]]:
    """Fusionne les colonnes voisines jamais remplies sur la même ligne (cellules fusionnées découpées)."""
    j = 0
    while grid and j < len(grid[0]) - 1:
        if all(not (row[j] and row[j + 1]) for row in grid):
            for row in grid:
                row[j] = row[j] or row[j + 1]
                del row[j + 1]
        else:
            j += 1
    return grid


def clean_table(rows: list[list[str | None]], *, merge_continuations: bool) -> list[list[str]] | None:
    """Nettoie un tableau ; None s'il n'a pas au moins 2 lignes et 2 colonnes utiles (faux tableau de mise en page)."""
    grid = [[clean_text(cell or "") for cell in row] for row in rows if row]
    if not grid:
        return None
    width = max(len(row) for row in grid)
    grid = [row + [""] * (width - len(row)) for row in grid]
    keep = [j for j in range(width) if any(row[j] for row in grid)]
    grid = [[row[j] for j in keep] for row in grid if any(row[j] for j in keep)]
    grid = _merge_complementary_columns(grid)
    if merge_continuations:  # PDF : une cellule sur plusieurs lignes devient plusieurs lignes « physiques »
        merged: list[list[str]] = []
        for row in grid:
            if merged and not row[0]:
                merged[-1] = [f"{a} {b}".strip() if b else a for a, b in zip(merged[-1], row, strict=True)]
            else:
                merged.append(row)
        grid = merged
    if len(grid) < 2 or not grid or len(grid[0]) < 2:
        return None
    return grid


def render_table(rows: list[list[str]]) -> str:
    """Une ligne de texte par ligne du tableau, chaque valeur accompagnée de son en-tête de colonne."""
    header, body = rows[0], rows[1:]
    filled = [h for h in header if h]
    if len(filled) >= max(2, math.ceil(len(header) / 2)) and all(len(h) <= 60 for h in filled):
        lines = [" | ".join(h for h in header if h)]
        for row in body:
            lines.append(" ; ".join(f"{h} : {v}" if h else v for h, v in zip(header, row, strict=True) if v))
        return "\n".join(lines)
    return "\n".join(" | ".join(cell for cell in row if cell) for row in rows)


def _frozen(rows: list[list[str]]) -> tuple[tuple[str, ...], ...]:
    return tuple(tuple(row) for row in rows)


def _finalize(result: ExtractionResult) -> ExtractionResult:
    if result.characters < MIN_DOCUMENT_CHARS:
        if not any(i.code in UNREADABLE_CODES for i in result.issues):
            result.issues.append(ExtractionIssue(
                "aucun_texte", "Aucun texte exploitable : document scanné sans OCR, vide ou composé d'images."
            ))
        result.status = ExtractionStatus.unreadable
    elif result.warnings:
        result.status = ExtractionStatus.partial
    else:
        result.status = ExtractionStatus.ok
    return result


def _unreadable(fmt: DocumentFormat | None, code: str, message: str) -> ExtractionResult:
    return _finalize(ExtractionResult(format=fmt, issues=[ExtractionIssue(code, message)]))


# ---------------------------------------------------------------------------- PDF
@dataclass
class _Line:
    page: int
    block: int
    text: str
    size: float
    bold: bool
    rect: pymupdf.Rect


def _pdf_lines(page: pymupdf.Page, page_no: int) -> list[_Line]:
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    lines: list[_Line] = []
    for block in page.get_text("dict", flags=flags)["blocks"]:
        if block.get("type") != 0:
            continue
        for line in block["lines"]:
            if abs(line.get("dir", (1.0, 0.0))[1]) > 0.1:  # texte vertical (filigrane, marge) ignoré
                continue
            spans = [s for s in line["spans"] if s["text"].strip()]
            text = clean_text("".join(s["text"] for s in line["spans"]))
            if not spans or not text:
                continue
            weights = [(len(s["text"].strip()), s) for s in spans]
            total = sum(w for w, _ in weights)
            size = max(weights, key=lambda item: item[0])[1]["size"]
            bold_chars = sum(w for w, s in weights if s["flags"] & 16 or _BOLD_FONT_RE.search(s.get("font", "")))
            lines.append(_Line(page_no, block["number"], text, round(size * 2) / 2, bold_chars >= 0.7 * total,
                               pymupdf.Rect(line["bbox"])))
    return lines


def _pdf_tables(page: pymupdf.Page) -> list[tuple[pymupdf.Rect, list[list[str]]]]:
    try:
        finder = page.find_tables()
    except Exception:  # noqa: BLE001 - la détection de tableaux est un bonus, jamais bloquante
        return []
    tables = []
    for table in finder.tables:
        try:
            rows = clean_table(table.extract(), merge_continuations=True)
        except Exception:  # noqa: BLE001
            continue
        if rows:
            tables.append((pymupdf.Rect(table.bbox), rows))
    return tables


def _table_index(line: _Line, tables: list[tuple[pymupdf.Rect, Any]]) -> int | None:
    point = pymupdf.Point(line.rect.x0 + 1, (line.rect.y0 + line.rect.y1) / 2)
    return next((i for i, (rect, _) in enumerate(tables) if rect.contains(point)), None)


def _in_margin(line: _Line, height: float) -> bool:
    return line.rect.y1 <= height * MARGIN_RATIO or line.rect.y0 >= height * (1 - MARGIN_RATIO)


def _margin_key(text: str) -> str:
    return re.sub(r"\d+", "#", text.lower())


def _is_pdf_heading(line: _Line, body_size: float) -> bool:
    text = line.text
    if len(text) > MAX_HEADING_CHARS or not any(ch.isalpha() for ch in text):
        return False
    if _BULLET_RE.match(text) and not _NUMBERED_RE.match(text):
        return False
    if line.size >= body_size * HEADING_SIZE_RATIO:
        return True
    # Titre « Word » : ligne courte en gras, pas plus petite que le corps du texte (sinon : en-tête, légende...).
    return (line.bold and line.size >= body_size * 0.95 and len(text) <= MAX_BOLD_HEADING_CHARS
            and not text.endswith((",", ";")))


def _extract_pdf(data: bytes) -> ExtractionResult:
    result = ExtractionResult(format=DocumentFormat.pdf)
    try:
        pdf = pymupdf.open(stream=data, filetype="pdf")
    except Exception:  # noqa: BLE001
        return _unreadable(DocumentFormat.pdf, "fichier_illisible", "Fichier PDF corrompu ou illisible.")
    with pdf:
        if pdf.needs_pass and not pdf.authenticate(""):
            return _unreadable(DocumentFormat.pdf, "pdf_protege",
                               "PDF protégé par mot de passe : fournir une version non protégée.")
        result.page_count = pdf.page_count
        pages: list[tuple[float, list[_Line], list[tuple[pymupdf.Rect, list[list[str]]]]]] = []
        for index, page in enumerate(pdf):
            page_no = index + 1
            try:
                lines, tables = _pdf_lines(page, page_no), _pdf_tables(page)
            except Exception:  # noqa: BLE001
                result.issues.append(ExtractionIssue("erreur_page", f"Page {page_no} : lecture impossible.", page_no))
                pages.append((page.rect.height, [], []))
                continue
            page_text = " ".join(line.text for line in lines)
            if lines and garbled_ratio(page_text) > GARBLED_RATIO:
                result.issues.append(ExtractionIssue(
                    "texte_illisible", f"Page {page_no} : texte illisible (police sans correspondance Unicode).",
                    page_no))
                lines, tables = [], []
            elif len(page_text) < MIN_PAGE_CHARS and page.get_images():
                result.issues.append(ExtractionIssue(
                    "page_sans_texte", f"Page {page_no} : aucun texte lisible, page scannée ? (OCR nécessaire).",
                    page_no))
            pages.append((page.rect.height, lines, tables))

    # En-têtes / pieds de page : textes de marge répétés sur la plupart des pages, et numéros de page.
    # (le contenu d'un tableau n'est jamais pris pour un en-tête, même s'il touche le haut ou le bas de la page)
    margin_pages: Counter[str] = Counter()
    for height, lines, tables in pages:
        margin_pages.update({_margin_key(line.text) for line in lines
                             if _in_margin(line, height) and _table_index(line, tables) is None})
    threshold = max(2, math.ceil(REPEAT_RATIO * len(pages)))
    repeated = {key for key, count in margin_pages.items() if len(pages) >= 2 and count >= threshold}
    removed = toc_lines = 0
    kept_pages = []
    for height, lines, tables in pages:
        kept = []
        for line in lines:
            if (_in_margin(line, height) and _table_index(line, tables) is None
                    and (_margin_key(line.text) in repeated or _PAGE_NUMBER_RE.fullmatch(line.text))):
                removed += 1
            elif _TOC_LINE_RE.search(line.text):
                toc_lines += 1
            else:
                kept.append(line)
        kept_pages.append((kept, tables))
    if removed:
        result.issues.append(ExtractionIssue(
            "entetes_retires", f"{removed} ligne(s) d'en-tête, de pied de page ou de numéro de page retirée(s).",
            severity="info"))
    if toc_lines:
        result.issues.append(ExtractionIssue("sommaire_ignore", f"{toc_lines} ligne(s) de sommaire ignorée(s).",
                                             severity="info"))

    _merge_tables_across_pages(kept_pages)

    sizes: Counter[float] = Counter()
    for lines, tables in kept_pages:
        for line in lines:
            if _table_index(line, tables) is None:
                sizes[line.size] += len(line.text)
    body_size = sizes.most_common(1)[0][0] if sizes else 11.0
    heading_sizes = sorted({line.size for lines, _ in kept_pages for line in lines
                            if line.size >= body_size * HEADING_SIZE_RATIO}, reverse=True)
    size_level = {size: min(i + 1, 6) for i, size in enumerate(heading_sizes)}
    bold_level = min(len(heading_sizes) + 1, 6)

    with_text = 0
    for lines, tables in kept_pages:
        if lines or tables:
            with_text += 1
        result.blocks.extend(_assemble_pdf_page(lines, tables, body_size, size_level, bold_level))
    result.pages_with_text = with_text
    return _finalize(result)


def _merge_tables_across_pages(pages: list[tuple[list[_Line], list[tuple[pymupdf.Rect, Any]]]]) -> None:
    """Tableau sur plusieurs pages : la suite (en haut de page, même nombre de colonnes, aucun texte entre les deux)
    est rattachée au tableau de la page précédente, qui garde ainsi ses en-têtes de colonnes."""
    for i in range(1, len(pages)):
        previous_lines, previous_tables = pages[i - 1]
        lines, tables = pages[i]
        if not previous_tables or not tables or previous_tables[-1][1] is None or tables[0][1] is None:
            continue
        (previous_rect, previous_rows), (rect, rows) = previous_tables[-1], tables[0]
        text_between = (any(line.rect.y0 > previous_rect.y1 for line in previous_lines)
                        or any(line.rect.y1 < rect.y0 for line in lines))
        if len(rows[0]) != len(previous_rows[0]) or text_between:
            continue
        if rows[0] == previous_rows[0]:  # ligne d'en-tête répétée sur chaque page
            rows = rows[1:]
        elif not rows[0][0]:  # ligne commencée sur la page précédente
            previous_rows[-1] = [f"{a} {b}".strip() if b else a
                                 for a, b in zip(previous_rows[-1], rows[0], strict=True)]
            rows = rows[1:]
        previous_rows.extend(rows)
        tables[0] = (rect, None)  # rattaché : ses lignes ne sont plus affichées sur cette page


def _assemble_pdf_page(
    lines: list[_Line], tables: list[tuple[pymupdf.Rect, list[list[str]] | None]], body_size: float,
    size_level: dict[float, int], bold_level: int,
) -> list[TextBlock]:
    blocks: list[TextBlock] = []
    emitted_tables: set[int] = set()
    buffer: list[_Line] = []
    buffer_kind = BlockKind.paragraph

    def flush() -> None:
        nonlocal buffer
        if buffer:
            parts = [line.text for line in buffer]
            if buffer_kind is BlockKind.list_item:
                parts[0] = _strip_bullet(parts[0])
            text = _join_lines(parts)
            if text:
                blocks.append(TextBlock(buffer_kind, text, page=buffer[0].page))
        buffer = []

    previous: _Line | None = None
    for line in lines:
        table_index = _table_index(line, tables)
        if table_index is not None:
            flush()
            rows = tables[table_index][1]
            if table_index not in emitted_tables and rows is not None:
                emitted_tables.add(table_index)
                blocks.append(TextBlock(BlockKind.table, render_table(rows), page=line.page, rows=_frozen(rows)))
            previous = None
            continue
        if _is_pdf_heading(line, body_size):
            flush()
            level = size_level.get(line.size, bold_level)
            last = blocks[-1] if blocks else None
            if (last is not None and last.kind is BlockKind.heading and last.level == level and previous is not None
                    and previous.block == line.block and line.rect.y0 - previous.rect.y1 < previous.rect.height):
                blocks[-1] = TextBlock(BlockKind.heading, f"{last.text} {line.text}", level, last.page)
            else:
                blocks.append(TextBlock(BlockKind.heading, line.text, level, line.page))
        elif _BULLET_RE.match(line.text):
            flush()
            buffer, buffer_kind = [line], BlockKind.list_item
        elif (buffer and previous is not None and previous.block == line.block
              and line.rect.y0 - previous.rect.y1 < 0.6 * previous.rect.height):
            buffer.append(line)
        else:
            flush()
            buffer, buffer_kind = [line], BlockKind.paragraph
        previous = line
    flush()
    for index, (_, rows) in enumerate(tables):  # tableau sans ligne de texte repérée : ajouté en fin de page
        if index not in emitted_tables and rows is not None:
            blocks.append(TextBlock(BlockKind.table, render_table(rows), page=lines[-1].page if lines else None,
                                    rows=_frozen(rows)))
    return blocks


# --------------------------------------------------------------------------- DOCX
def _docx_heading_level(paragraph: Paragraph) -> int | None:
    style, depth = paragraph.style, 0
    while style is not None and depth < 5:  # styles dérivés d'un style de titre
        name = (style.name or "").strip()
        if name.lower() in {"title", "titre"}:
            return 1
        match = _HEADING_STYLE_RE.match(name)
        if match:
            return max(1, int(match.group(1)))
        style, depth = style.base_style, depth + 1
    ppr = paragraph._p.pPr
    outline = ppr.find(qn("w:outlineLvl")) if ppr is not None else None
    if outline is not None:
        level = int(outline.get(qn("w:val"), "9"))
        if level < 9:
            return level + 1
    return None


def _docx_is_bold(paragraph: Paragraph) -> bool:
    runs = [run for run in paragraph.runs if run.text.strip()]
    if not runs:
        return False
    paragraph_bold = bool(paragraph.style is not None and paragraph.style.font.bold)
    return all(run.bold if run.bold is not None else
               bool(run.style is not None and run.style.font.bold) or paragraph_bold for run in runs)


def _docx_is_list(paragraph: Paragraph) -> bool:
    name = paragraph.style.name if paragraph.style is not None else ""
    if re.search(r"list|liste", name or "", re.IGNORECASE):
        return True
    ppr = paragraph._p.pPr
    return ppr is not None and ppr.numPr is not None


def _docx_page_breaks(element: Any, rendered: bool) -> int:
    if rendered:  # document enregistré par Word : sauts de page réels
        return len(element.findall(".//" + qn("w:lastRenderedPageBreak")))
    explicit = sum(1 for br in element.iter(qn("w:br")) if br.get(qn("w:type")) == "page")
    return explicit


def _docx_table_rows(table: Table) -> list[list[str]]:
    rows = []
    for row in table.rows:
        cells, previous = [], None
        for cell in row.cells:
            if cell._tc is previous:  # cellule fusionnée horizontalement, répétée par python-docx
                continue
            previous = cell._tc
            cells.append(cell.text)
        rows.append(cells)
    return rows


def _extract_docx(data: bytes) -> ExtractionResult:
    result = ExtractionResult(format=DocumentFormat.docx)
    try:
        document = docx.Document(io.BytesIO(data))
        items = list(document.iter_inner_content())
    except Exception:  # noqa: BLE001
        return _unreadable(DocumentFormat.docx, "fichier_illisible", "Fichier DOCX corrompu ou illisible.")
    body = document.element.body
    rendered = body.find(".//" + qn("w:lastRenderedPageBreak")) is not None
    has_pages = rendered or any(br.get(qn("w:type")) == "page" for br in body.iter(qn("w:br")))
    page = 1
    toc = 0
    for item in items:
        current_page = page if has_pages else None
        if isinstance(item, Table):
            rows = clean_table(_docx_table_rows(item), merge_continuations=False)
            if rows:
                result.blocks.append(TextBlock(BlockKind.table, render_table(rows), page=current_page,
                                               rows=_frozen(rows)))
            else:  # tableau de mise en page (une seule colonne) : son texte est repris comme paragraphes
                for row in _docx_table_rows(item):
                    text = clean_text(" ".join(row))
                    if text:
                        result.blocks.append(TextBlock(BlockKind.paragraph, text, page=current_page))
            page += _docx_page_breaks(item._tbl, rendered) if has_pages else 0
            continue
        paragraph: Paragraph = item
        if has_pages and paragraph.paragraph_format.page_break_before:
            page += 1
            current_page = page
        text = clean_text(paragraph.text)
        style_name = (paragraph.style.name if paragraph.style is not None else "") or ""
        if text and style_name.lower().startswith("toc"):
            toc += 1
        elif text:
            level = _docx_heading_level(paragraph)
            if level is not None:
                result.blocks.append(TextBlock(BlockKind.heading, text, level, current_page))
            elif _docx_is_list(paragraph):
                result.blocks.append(TextBlock(BlockKind.list_item, _strip_bullet(text) or text, page=current_page))
            elif (_docx_is_bold(paragraph) and len(text) <= MAX_BOLD_HEADING_CHARS
                  and not text.endswith((".", ",", ";"))):
                result.blocks.append(TextBlock(BlockKind.heading, text, 3, current_page))
            else:
                result.blocks.append(TextBlock(BlockKind.paragraph, text, page=current_page))
        if has_pages:
            page += _docx_page_breaks(paragraph._p, rendered)
    result.page_count = page if has_pages else None
    if toc:
        result.issues.append(ExtractionIssue("sommaire_ignore", f"{toc} ligne(s) de sommaire ignorée(s).",
                                             severity="info"))
    text_boxes = len(body.findall(".//" + qn("w:txbxContent")))
    if text_boxes:
        result.issues.append(ExtractionIssue(
            "zones_de_texte_non_lues", f"{text_boxes} zone(s) de texte non lue(s) : leur contenu manque."))
    images = len(document.inline_shapes)
    if images:
        severity = "warning" if result.characters < 200 else "info"
        result.issues.append(ExtractionIssue(
            "images_non_lues", f"{images} image(s) : le texte contenu dans les images n'est pas lu.",
            severity=severity))
    return _finalize(result)


# ------------------------------------------------------------------------ entrée
def extract_text(data: bytes, fmt: DocumentFormat | None = None) -> ExtractionResult:
    """Extrait le texte structuré d'un PDF ou d'un DOCX (le type réel est détecté si ``fmt`` est absent)."""
    fmt = fmt or detect_format(data)
    if fmt is DocumentFormat.pdf:
        return _extract_pdf(data)
    if fmt is DocumentFormat.docx:
        return _extract_docx(data)
    return _unreadable(None, "format_non_pris_en_charge", "Format non pris en charge : PDF ou DOCX attendu.")
