"""Génération de documents PDF / DOCX d'exemple pour les tests et la démonstration du RAG (epic SA-39).

Tout le contenu produit ici est FICTIF (DEMO) : il sert à vérifier l'import, l'extraction, le découpage
et la recherche, jamais à informer un candidat.

Un document est décrit par une liste de blocs ``(type, contenu)`` :

- ``("h1" | "h2" | "h3", "Titre")`` : titre de niveau 1 à 3 ;
- ``("p", "Texte")`` : paragraphe ; ``("li", "Texte")`` : élément de liste ;
- ``("bold", "Texte")`` : paragraphe entièrement en gras (titre « à la main », sans style) ;
- ``("table", [["En-tête", ...], ["cellule", ...]])`` : tableau ;
- ``("pagebreak", None)`` : saut de page.
"""

from collections.abc import Sequence
from html import escape
from io import BytesIO
from typing import Any

import docx
import pymupdf

Block = tuple[str, Any]

_PDF_CSS = """
body { font-family: sans-serif; font-size: 10.5pt; line-height: 1.3; }
h1 { font-size: 20pt; font-weight: bold; margin: 0 0 8pt 0; }
h2 { font-size: 15pt; font-weight: bold; margin: 10pt 0 6pt 0; }
h3 { font-size: 12.5pt; font-weight: bold; margin: 8pt 0 4pt 0; }
p, li { margin: 0 0 6pt 0; }
td, th { border: 1px solid black; padding: 3pt; font-size: 10pt; }
"""


# ----------------------------------------------------------------------------- DOCX
def build_docx(blocks: Sequence[Block]) -> bytes:
    document = docx.Document()
    for kind, content in blocks:
        if kind in {"h1", "h2", "h3"}:
            document.add_heading(content, level=int(kind[1]))
        elif kind == "p":
            document.add_paragraph(content)
        elif kind == "li":
            document.add_paragraph(content, style="List Bullet")
        elif kind == "bold":
            document.add_paragraph().add_run(content).bold = True
        elif kind == "table":
            rows = content
            table = document.add_table(rows=len(rows), cols=len(rows[0]))
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    table.cell(r, c).text = str(value)
        elif kind == "pagebreak":
            document.add_page_break()
        else:  # pragma: no cover - erreur de programmation
            raise ValueError(f"type de bloc inconnu : {kind}")
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


# ------------------------------------------------------------------------------ PDF
def _blocks_to_html_pages(blocks: Sequence[Block]) -> list[str]:
    pages: list[list[str]] = [[]]
    for kind, content in blocks:
        if kind == "pagebreak":
            pages.append([])
        elif kind in {"h1", "h2", "h3"}:
            pages[-1].append(f"<{kind}>{escape(content)}</{kind}>")
        elif kind == "p":
            pages[-1].append(f"<p>{escape(content)}</p>")
        elif kind == "li":
            pages[-1].append(f"<ul><li>{escape(content)}</li></ul>")
        elif kind == "bold":
            pages[-1].append(f"<p><b>{escape(content)}</b></p>")
        elif kind == "table":
            rows = "".join(
                "<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>" for row in content
            )
            pages[-1].append(f"<table>{rows}</table>")
        else:  # pragma: no cover
            raise ValueError(f"type de bloc inconnu : {kind}")
    return ["".join(p) for p in pages]


def build_pdf(blocks: Sequence[Block], *, header: str | None = None, page_numbers: bool = False) -> bytes:
    """PDF texte (non scanné). ``header`` et ``page_numbers`` ajoutent un en-tête / pied de page répétés."""
    buffer = BytesIO()
    writer = pymupdf.DocumentWriter(buffer)
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (56, 64, -56, -64)
    for html in _blocks_to_html_pages(blocks):
        story = pymupdf.Story(html=html or "<p></p>", user_css=_PDF_CSS)
        more = True
        while more:
            device = writer.begin_page(mediabox)
            more, _ = story.place(where)
            story.draw(device)
            writer.end_page()
    writer.close()
    if not header and not page_numbers:
        return buffer.getvalue()
    pdf = pymupdf.open(stream=buffer.getvalue(), filetype="pdf")
    total = pdf.page_count
    for number, page in enumerate(pdf, start=1):
        if header:
            page.insert_text((56, 36), header, fontsize=8, fontname="helv")
        if page_numbers:
            page.insert_text((page.rect.width / 2 - 10, page.rect.height - 30), f"{number} / {total}",
                             fontsize=8, fontname="helv")
    return pdf.tobytes()


def build_scanned_pdf(text_pages: Sequence[str]) -> bytes:
    """PDF « scanné » : chaque page est une image du texte, sans couche texte (OCR nécessaire)."""
    output = pymupdf.open()
    for text in text_pages:
        rendered = pymupdf.open(stream=build_pdf([("p", text)]), filetype="pdf")
        pixmap = rendered[0].get_pixmap(dpi=72)
        page = output.new_page(width=rendered[0].rect.width, height=rendered[0].rect.height)
        page.insert_image(page.rect, pixmap=pixmap)
        rendered.close()
    return output.tobytes()


def append_scanned_page(pdf_bytes: bytes, text: str) -> bytes:
    """Ajoute à un PDF texte une page scannée (image seule) : extraction incomplète attendue."""
    pdf = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    pdf.insert_pdf(pymupdf.open(stream=build_scanned_pdf([text]), filetype="pdf"))
    return pdf.tobytes()


def build_encrypted_pdf(blocks: Sequence[Block], password: str = "secret") -> bytes:
    """PDF protégé par mot de passe (illisible sans le mot de passe)."""
    pdf = pymupdf.open(stream=build_pdf(blocks), filetype="pdf")
    return pdf.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw=password + "-owner", user_pw=password)
