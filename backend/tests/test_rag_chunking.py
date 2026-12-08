"""SA-45 — découpage en passages cohérents : sections respectées, tailles maîtrisées, recouvrement, source associée."""

import pytest

from app.rag.chunking import (
    STRATEGY,
    Chunk,
    ChunkingConfig,
    SourceInfo,
    chunk_blocks,
    estimate_tokens,
    split_sentences,
)
from app.rag.extraction import BlockKind, TextBlock, extract_text
from scripts.sample_documents import build_docx

SOURCE = SourceInfo(title="Guide d'admission IIT (DEMO)", version="2026-2027", doc_type="procedure", document_id=7,
                    institution_code="IIT", program_code="IIT-LIC-INFO", program_title="Licence en Informatique")
CONFIG = ChunkingConfig(max_chars=400, overlap_chars=80, min_chars=100)


def H(level: int, text: str, page: int | None = 1) -> TextBlock:  # noqa: N802
    return TextBlock(BlockKind.heading, text, level, page)


def P(text: str, page: int | None = 1) -> TextBlock:  # noqa: N802
    return TextBlock(BlockKind.paragraph, text, page=page)


def sentences(prefix: str, count: int) -> str:
    return " ".join(f"{prefix} phrase numéro {i} avec quelques mots utiles pour le candidat." for i in range(count))


def test_chunks_never_mix_sections():
    blocks = [H(1, "Admission"), P(sentences("Admission", 2)), H(2, "Pièces à fournir"), P(sentences("Pièces", 2)),
              H(1, "Frais"), P(sentences("Frais", 2))]
    chunks = chunk_blocks(blocks, SOURCE, CONFIG)
    assert [c.heading_path for c in chunks] == [("Admission",), ("Admission", "Pièces à fournir"), ("Frais",)]
    assert [c.section_title for c in chunks] == ["Admission", "Admission > Pièces à fournir", "Frais"]
    for chunk in chunks:
        topic = chunk.heading_path[-1].split()[0]
        assert all(s.startswith(topic) for s in split_sentences(chunk.content))
    assert [c.index for c in chunks] == [0, 1, 2]


def test_long_section_is_split_at_sentence_boundaries_with_overlap():
    chunks = chunk_blocks([H(1, "Règlement"), P(sentences("Règlement", 20))], SOURCE, CONFIG)
    assert len(chunks) >= 4
    for chunk in chunks:
        assert len(chunk.content) <= CONFIG.max_chars * 1.25
        assert chunk.content.endswith(".")  # aucun mot coupé : on s'arrête en fin de phrase
    for previous, current in zip(chunks, chunks[1:], strict=False):
        tail = split_sentences(previous.content)[-1]
        assert current.content.startswith(tail)  # recouvrement : la dernière phrase est reprise
        assert len(tail) <= CONFIG.overlap_chars


def test_overlap_never_crosses_sections():
    chunks = chunk_blocks([H(1, "A"), P(sentences("Alpha", 12)), H(1, "B"), P("Bêta est court.")], SOURCE, CONFIG)
    assert chunks[-1].heading_path == ("B",)
    assert chunks[-1].content == "Bêta est court."


def test_small_remainder_is_attached_to_previous_chunk():
    text = sentences("Calendrier", 6) + " Fin."  # dépasse un peu max_chars : un reste minuscule
    chunks = chunk_blocks([H(1, "Calendrier"), P(text)], SOURCE, CONFIG)
    assert chunks[-1].content.endswith("Fin.")
    assert all(len(c.content) >= CONFIG.min_chars for c in chunks)


def test_lists_and_tables_keep_their_shape():
    rows = "\n".join(f"Formation : Parcours {i} ; Frais annuels : {5000 + i} TND" for i in range(25))
    blocks = [H(1, "Pièces"), TextBlock(BlockKind.list_item, "Relevés de notes"),
              TextBlock(BlockKind.list_item, "Copie de la CIN"), H(1, "Tarifs"),
              TextBlock(BlockKind.table, "Formation | Frais annuels\n" + rows)]
    chunks = chunk_blocks(blocks, SOURCE, CONFIG)
    assert chunks[0].content == "- Relevés de notes\n- Copie de la CIN"
    tables = [c for c in chunks if c.heading_path == ("Tarifs",)]
    assert len(tables) > 1
    for chunk in tables:  # découpé entre deux lignes, jamais au milieu d'une ligne
        assert all(line == "Formation | Frais annuels" or line.startswith("Formation : Parcours")
                   for line in chunk.content.split("\n"))
    for previous, current in zip(tables, tables[1:], strict=False):  # recouvrement = dernière ligne entière
        assert current.content.split("\n")[0] == previous.content.split("\n")[-1]


def test_very_long_sentence_is_split_between_words():
    long_sentence = " ".join(["mot"] * 300)  # aucune ponctuation
    chunks = chunk_blocks([P(long_sentence)], SOURCE, CONFIG)
    assert len(chunks) > 1
    assert all(set(c.content.split()) == {"mot"} for c in chunks)


def test_source_information_is_attached_to_each_chunk():
    chunks = chunk_blocks([H(1, "Admission"), P("Le dossier est déposé en ligne.", page=2),
                           P("La commission répond sous 15 jours.", page=3)], SOURCE, CONFIG)
    chunk = chunks[0]
    assert (chunk.page_start, chunk.page_end) == (2, 3)
    assert chunk.metadata() == {
        "heading_path": ["Admission"], "page_start": 2, "page_end": 3, "chars": len(chunk.content),
        "source": {"document_id": 7, "title": "Guide d'admission IIT (DEMO)", "version": "2026-2027",
                   "doc_type": "procedure", "institution_code": "IIT", "program_code": "IIT-LIC-INFO",
                   "program_title": "Licence en Informatique", "language": "fr"},
        "chunker": {"strategy": STRATEGY, "max_chars": 400, "overlap_chars": 80, "min_chars": 100},
    }
    assert chunk.embedding_text() == (
        "Document : Guide d'admission IIT (DEMO) (procedure, version 2026-2027)\n"
        "Établissement : IIT\nFormation : Licence en Informatique\nSection : Admission\n\n"
        "Le dossier est déposé en ligne.\nLa commission répond sous 15 jours."
    )
    assert chunk.token_count == estimate_tokens(chunk.content)


def test_text_before_any_heading_has_no_section():
    chunks = chunk_blocks([P("Introduction sans titre.", page=None)], SourceInfo("FAQ", "v1", "faq"), CONFIG)
    assert chunks[0].section_title is None and chunks[0].heading_path == ()
    assert (chunks[0].page_start, chunks[0].page_end) == (None, None)
    assert chunks[0].embedding_text() == "Document : FAQ (faq, version v1)\n\nIntroduction sans titre."


def test_chunking_is_deterministic_and_skips_empty_sections():
    blocks = [H(1, "Titre seul"), H(1, "Suite"), P(sentences("Suite", 9)), P("   ")]
    first, second = chunk_blocks(blocks, SOURCE, CONFIG), chunk_blocks(blocks, SOURCE, CONFIG)
    assert first == second
    assert all(c.heading_path == ("Suite",) for c in first)


def test_extracted_document_end_to_end():
    data = build_docx([("h1", "Guide (DEMO)"), ("p", sentences("Intro", 3)), ("h2", "Frais"),
                       ("table", [["Formation", "Frais"], ["Licence", "5 900 TND"]]), ("h2", "Calendrier"),
                       ("li", "Dépôt des dossiers : juillet"), ("li", "Entretiens : septembre")])
    chunks = chunk_blocks(extract_text(data).blocks, SOURCE)  # configuration par défaut
    assert [(c.section_title, c.content) for c in chunks][1:] == [
        ("Guide (DEMO) > Frais", "Formation | Frais\nFormation : Licence ; Frais : 5 900 TND"),
        ("Guide (DEMO) > Calendrier", "- Dépôt des dossiers : juillet\n- Entretiens : septembre"),
    ]


@pytest.mark.parametrize("values", [
    {"max_chars": 400, "overlap_chars": 200},
    {"max_chars": 400, "min_chars": 400},
    {"overlap_chars": -1},
])
def test_invalid_configuration(values):
    with pytest.raises(ValueError):
        ChunkingConfig(**values)


def test_estimate_tokens():
    assert estimate_tokens("") == 1
    assert estimate_tokens("x" * 1200) == 300


def test_chunk_dataclass_defaults():
    chunk = Chunk(index=0, content="x", heading_path=(), page_start=None, page_end=None, source=SOURCE)
    assert chunk.config == ChunkingConfig()
