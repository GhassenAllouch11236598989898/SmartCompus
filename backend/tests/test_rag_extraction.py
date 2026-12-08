"""SA-44 — extraction du texte des PDF / DOCX : titres et sections conservés, documents illisibles signalés."""

import io
import zipfile

import docx
import pymupdf
import pytest
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import parse_xml

from app.core.storage import DocumentFormat
from app.models.catalog import ExtractionStatus
from app.rag.extraction import (
    EXTRACTOR,
    BlockKind,
    TextBlock,
    _join_lines,
    clean_table,
    extract_text,
    garbled_ratio,
    render_table,
)
from scripts.sample_documents import (
    append_scanned_page,
    build_docx,
    build_encrypted_pdf,
    build_pdf,
    build_scanned_pdf,
)

GUIDE = [
    ("h1", "Guide d'admission IIT (DEMO)"),
    ("p", "Les candidats déposent leur dossier en ligne avant le 31 juillet. " * 3),
    ("h2", "Pièces à fournir"),
    ("li", "Relevés de notes du baccalauréat"),
    ("li", "Copie de la carte d'identité"),
    ("h2", "Frais de scolarité"),
    ("table", [["Formation", "Frais annuels"], ["Licence", "5 900 TND"], ["Ingénieur", "7 500 TND"]]),
    ("bold", "Remarque importante"),
    ("p", "Le paiement peut se faire en trois tranches."),
    ("pagebreak", None),
    ("h2", "Calendrier"),
    ("p", "Les entretiens ont lieu en septembre."),
]

EXPECTED = [
    (BlockKind.heading, 1, "Guide d'admission IIT (DEMO)"),
    (BlockKind.paragraph, 0, None),
    (BlockKind.heading, 2, "Pièces à fournir"),
    (BlockKind.list_item, 0, "Relevés de notes du baccalauréat"),
    (BlockKind.list_item, 0, "Copie de la carte d'identité"),
    (BlockKind.heading, 2, "Frais de scolarité"),
    (BlockKind.table, 0, "Formation | Frais annuels\nFormation : Licence ; Frais annuels : 5 900 TND\n"
                         "Formation : Ingénieur ; Frais annuels : 7 500 TND"),
    (BlockKind.heading, 3, "Remarque importante"),
    (BlockKind.paragraph, 0, "Le paiement peut se faire en trois tranches."),
    (BlockKind.heading, 2, "Calendrier"),
    (BlockKind.paragraph, 0, "Les entretiens ont lieu en septembre."),
]


def _shape(result) -> list[tuple]:
    return [(b.kind, b.level, b.text if expected is not None else None)
            for b, (_, _, expected) in zip(result.blocks, EXPECTED, strict=True)]


@pytest.mark.parametrize("fmt", ["pdf", "docx"])
def test_structure_is_preserved(fmt):
    data = build_pdf(GUIDE, header="Guide d'admission IIT 2026-2027 (DEMO)", page_numbers=True) \
        if fmt == "pdf" else build_docx(GUIDE)
    result = extract_text(data)
    assert result.format is DocumentFormat(fmt)
    assert result.status is ExtractionStatus.ok
    assert _shape(result) == EXPECTED
    assert result.blocks[1].text.startswith("Les candidats déposent leur dossier")
    assert (result.headings, result.tables, result.page_count) == (5, 1, 2)
    assert [b.page for b in result.blocks if b.text == "Calendrier"] == [2]  # page d'origine conservée
    if fmt == "pdf":  # en-tête répété et numéros de page retirés, mais signalés pour information
        assert [i.code for i in result.issues] == ["entetes_retires"]
        assert "2026-2027 (DEMO)" not in result.text() and "1 / 2" not in result.text()
        assert all(i.severity == "info" for i in result.issues)


def test_text_and_report():
    result = extract_text(build_docx(GUIDE))
    assert result.text().startswith("# Guide d'admission IIT (DEMO)\n\nLes candidats")
    assert "\n\n- Relevés de notes du baccalauréat\n\n" in result.text()
    report = result.report()
    assert report | {"issues": []} == {
        "format": "docx", "status": "ok", "pages": 2, "pages_with_text": None, "characters": result.characters,
        "blocks": 11, "headings": 5, "tables": 1, "issues": [], "extractor": EXTRACTOR,
    }


# --------------------------------------------------------------------------- DOCX
def test_docx_custom_styles_outline_levels_and_toc():
    document = docx.Document()
    document.styles.add_style("TOC 1", WD_STYLE_TYPE.PARAGRAPH)
    chapter = document.styles.add_style("Titre Chapitre SmartCampus", WD_STYLE_TYPE.PARAGRAPH)
    chapter.base_style = document.styles["Heading 1"]
    document.add_paragraph("Sommaire ........ 2", style="TOC 1")
    document.add_paragraph("Admission", style="Titre Chapitre SmartCampus")
    outlined = document.add_paragraph("Conditions particulières")
    outlined._p.get_or_add_pPr().append(parse_xml(
        '<w:outlineLvl xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" w:val="1"/>'))
    document.add_paragraph("Le dossier complet est étudié par la commission.")
    buffer = io.BytesIO()
    document.save(buffer)
    result = extract_text(buffer.getvalue())
    assert [(b.kind, b.level, b.text) for b in result.blocks] == [
        (BlockKind.heading, 1, "Admission"),
        (BlockKind.heading, 2, "Conditions particulières"),
        (BlockKind.paragraph, 0, "Le dossier complet est étudié par la commission."),
    ]
    assert [(i.code, i.severity) for i in result.issues] == [("sommaire_ignore", "info")]
    assert result.page_count is None  # aucun saut de page connu : pages non estimées


def test_docx_text_boxes_make_extraction_partial():
    document = docx.Document()
    document.add_paragraph("Texte principal du règlement des études, suffisamment long pour être exploitable.")
    paragraph = document.add_paragraph()
    paragraph._p.append(parse_xml(
        '<w:r xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:v="urn:schemas-microsoft-com:vml"><w:pict><v:shape><v:textbox><w:txbxContent>'
        '<w:p><w:r><w:t>Encadré : frais de dossier 50 TND</w:t></w:r></w:p>'
        '</w:txbxContent></v:textbox></v:shape></w:pict></w:r>'))
    buffer = io.BytesIO()
    document.save(buffer)
    result = extract_text(buffer.getvalue())
    assert result.status is ExtractionStatus.partial
    assert [i.code for i in result.warnings] == ["zones_de_texte_non_lues"]


def _png() -> io.BytesIO:
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), 0)
    pixmap.clear_with(200)
    return io.BytesIO(pixmap.tobytes("png"))


@pytest.mark.parametrize(("text", "status", "severity"), [
    ("Annexe", ExtractionStatus.unreadable, "warning"),                  # document fait d'images
    ("Le calendrier des admissions est affiché ci-dessous. " * 5, ExtractionStatus.ok, "info"),
])
def test_docx_images_are_reported(text, status, severity):
    document = docx.Document()
    document.add_paragraph(text)
    document.add_picture(_png())
    buffer = io.BytesIO()
    document.save(buffer)
    result = extract_text(buffer.getvalue())
    assert result.status is status
    assert [(i.code, i.severity) for i in result.issues if i.code == "images_non_lues"] == [("images_non_lues",
                                                                                              severity)]


def test_docx_layout_table_with_one_column_becomes_paragraphs():
    result = extract_text(build_docx([("table", [["Bienvenue à l'IIT"], ["Institut International de Technologie"]]),
                                      ("p", "Suite du document de présentation.")]))
    assert [(b.kind, b.text) for b in result.blocks] == [
        (BlockKind.paragraph, "Bienvenue à l'IIT"),
        (BlockKind.paragraph, "Institut International de Technologie"),
        (BlockKind.paragraph, "Suite du document de présentation."),
    ]


# ---------------------------------------------------------------- documents illisibles
def test_scanned_pdf_is_unreadable():
    result = extract_text(build_scanned_pdf(["Règlement scanné page 1", "Règlement scanné page 2"]))
    assert result.status is ExtractionStatus.unreadable
    assert [(i.code, i.page) for i in result.issues] == [("page_sans_texte", 1), ("page_sans_texte", 2),
                                                         ("aucun_texte", None)]
    assert result.pages_with_text == 0


def test_pdf_with_a_scanned_page_is_partial():
    result = extract_text(append_scanned_page(build_pdf(GUIDE), "Annexe scannée"))
    assert result.status is ExtractionStatus.partial
    assert [(i.code, i.page) for i in result.warnings] == [("page_sans_texte", 3)]
    assert (result.page_count, result.pages_with_text) == (3, 2)
    assert result.headings == 5  # le reste du document est extrait normalement


@pytest.mark.parametrize(("data", "code"), [
    (build_encrypted_pdf(GUIDE), "pdf_protege"),
    (b"%PDF-1.7\n" + b"\x00\x01 contenu corrompu " * 20, "fichier_illisible"),
    (b"texte brut", "format_non_pris_en_charge"),
])
def test_unreadable_files(data, code):
    result = extract_text(data)
    assert result.status is ExtractionStatus.unreadable
    assert [i.code for i in result.issues] == [code]
    assert result.blocks == []


def test_corrupted_docx_is_unreadable():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<pas du xml word")
    result = extract_text(buffer.getvalue(), DocumentFormat.docx)
    assert result.status is ExtractionStatus.unreadable
    assert [i.code for i in result.issues] == ["fichier_illisible"]


def test_garbled_text_detection():
    assert garbled_ratio("Texte français normal, accentué : élève, été.") == 0
    assert garbled_ratio(" Élément de liste avec puce Symbol") == 0  # puce Word en zone privée : ignorée
    assert garbled_ratio("�� abc") == 0.5  # 4 caractères illisibles sur 8


def test_pdf_with_unmapped_font_text_is_flagged(monkeypatch):
    import app.rag.extraction as extraction

    real_lines = extraction._pdf_lines

    def garbled(page, page_no):
        lines = real_lines(page, page_no)
        if page_no == 2:
            for line in lines:
                line.text = " " + line.text[:3]
        return lines

    monkeypatch.setattr(extraction, "_pdf_lines", garbled)
    result = extract_text(build_pdf(GUIDE))
    assert result.status is ExtractionStatus.partial
    assert [(i.code, i.page) for i in result.warnings] == [("texte_illisible", 2)]
    assert all(b.page == 1 for b in result.blocks)  # le texte illisible n'est pas gardé


# ------------------------------------------------------------------------- outils
def test_hyphenated_line_breaks_are_repaired():
    assert _join_lines(["Les étudiants en infor-", "matique et en", "Bac-", "Sciences"]) == \
        "Les étudiants en informatique et en Bac-Sciences"


def test_pdf_tables_split_by_lines_are_rebuilt():
    rows = [
        ["", "Étape", "", "Service", ""],
        ["1", "", "Conversation", "", "Comprendre le candidat"],
        ["", "", "", "", "et garder le contexte."],
        ["2", "", "Orientation", "", "Poser des questions"],
    ]
    assert clean_table(rows, merge_continuations=True) == [
        ["Étape", "Service", ""],
        ["1", "Conversation", "Comprendre le candidat et garder le contexte."],
        ["2", "Orientation", "Poser des questions"],
    ]
    assert clean_table([["Seule colonne"], ["autre ligne"]], merge_continuations=False) is None


@pytest.mark.parametrize("repeat_header", [False, True])
def test_table_spanning_two_pages_keeps_its_header(repeat_header):
    rows = [["Formation", "Frais annuels", "Durée"]] + [
        [f"Formation n°{i}", f"{4000 + i * 100} TND", f"{2 + i % 4} ans"] for i in range(1, 41)
    ]
    second_page = ([rows[0]] if repeat_header else []) + rows[26:]
    result = extract_text(build_pdf([("h1", "Tarifs 2026-2027 (DEMO)"), ("table", rows[:26]), ("pagebreak", None),
                                     ("table", second_page), ("p", "Fin du document des tarifs.")],
                                    page_numbers=True))
    tables = [b for b in result.blocks if b.kind is BlockKind.table]
    assert len(tables) == 1  # une seule table logique, sur deux pages
    lines = tables[0].text.split("\n")
    assert len(lines) == 41  # en-tête + 40 lignes : aucune ligne prise pour un en-tête / pied de page
    assert lines[-1] == "Formation : Formation n°40 ; Frais annuels : 8000 TND ; Durée : 2 ans"
    assert result.blocks[-1].text == "Fin du document des tarifs."
    assert "1 / 2" not in result.text()


def test_render_table_without_header_row():
    rows = [["Licence", "5 900 TND et une description très longue qui ne ressemble pas du tout à un en-tête"],
            ["Ingénieur", "7 500 TND"]]
    assert render_table(rows) == ("Licence | 5 900 TND et une description très longue qui ne ressemble pas du tout "
                                  "à un en-tête\nIngénieur | 7 500 TND")


def test_text_block_defaults():
    block = TextBlock(BlockKind.paragraph, "x")
    assert (block.level, block.page) == (0, None)
