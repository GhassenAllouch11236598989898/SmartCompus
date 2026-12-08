"""SA-42 — stockage des fichiers importés et enregistrement de leurs informations dans PostgreSQL."""

from datetime import UTC, datetime

import pytest
from psycopg import errors as pg
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.storage import (
    URI_PREFIX,
    DocumentFormat,
    LocalDocumentStorage,
    StorageError,
    StoredFileCorruptedError,
    StoredFileMissingError,
    detect_format,
    key_from_uri,
    sha256_hex,
)
from app.models import Institution, Program, SourceDocument, StatusHistory
from app.models.catalog import DocumentVisibility, ExtractionStatus, SourceDocumentStatus
from scripts.sample_documents import build_docx, build_pdf

PDF = build_pdf([("h1", "Règlement (DEMO)"), ("p", "Texte du règlement.")])
DOCX = build_docx([("h1", "FAQ (DEMO)"), ("p", "Question et réponse.")])


# ------------------------------------------------------------------- type de fichier
def test_detect_format_by_content_not_extension():
    assert detect_format(PDF) is DocumentFormat.pdf
    assert detect_format(b"\n\n" + PDF) is DocumentFormat.pdf  # octets tolérés avant %PDF-
    assert detect_format(DOCX) is DocumentFormat.docx


@pytest.mark.parametrize("data", [
    b"",
    b"bonjour, je ne suis pas un PDF",
    b"PK\x03\x04 archive tronquee",
    b"\x89PNG\r\n\x1a\n",
])
def test_detect_format_rejects_other_files(data):
    assert detect_format(data) is None


def test_plain_zip_is_not_a_docx(tmp_path):
    import zipfile

    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("notes.txt", "pas un document Word")
    assert detect_format(path.read_bytes()) is None


# ------------------------------------------------------------------------- stockage
def test_save_and_read_roundtrip(tmp_path):
    storage = LocalDocumentStorage(tmp_path)
    stored = storage.save(PDF, DocumentFormat.pdf)
    digest = sha256_hex(PDF)
    assert stored.sha256 == digest and stored.size_bytes == len(PDF)
    assert stored.key == f"{digest[:2]}/{digest}.pdf"
    assert stored.uri == URI_PREFIX + stored.key and key_from_uri(stored.uri) == stored.key
    assert (tmp_path / stored.key).read_bytes() == PDF
    assert storage.read(stored.key, expected_sha256=digest) == PDF
    assert storage.exists(stored.key)


def test_same_content_is_stored_once_and_atomically(tmp_path):
    storage = LocalDocumentStorage(tmp_path)
    first = storage.save(DOCX, DocumentFormat.docx)
    second = storage.save(DOCX, DocumentFormat.docx)
    assert first == second
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files == [tmp_path / first.key]  # aucun fichier temporaire ".upload-*.tmp" restant


@pytest.mark.parametrize("key", [
    "../../etc/passwd",
    "ab/../../secret.pdf",
    "ab/" + "0" * 64 + ".exe",
    "AB/" + "A" * 64 + ".pdf",
    "",
])
def test_invalid_keys_are_rejected(tmp_path, key):
    with pytest.raises(StorageError):
        LocalDocumentStorage(tmp_path).read(key)


def test_missing_and_tampered_files_are_detected(tmp_path):
    storage = LocalDocumentStorage(tmp_path)
    stored = storage.save(PDF, DocumentFormat.pdf)
    (tmp_path / stored.key).write_bytes(PDF + b"modification")
    with pytest.raises(StoredFileCorruptedError):
        storage.read(stored.key, expected_sha256=stored.sha256)
    (tmp_path / stored.key).unlink()
    with pytest.raises(StoredFileMissingError):
        storage.read(stored.key)


def test_key_from_uri_ignores_demo_documents():
    assert key_from_uri("demo://iit_brochure.pdf") is None
    assert key_from_uri(None) is None


# ------------------------------------------------- informations en base (PostgreSQL)
def _doc(db: Session, **values) -> SourceDocument:
    iit = db.scalars(select(Institution).where(Institution.code == "IIT")).one()
    data = {
        "institution_id": iit.id, "title": "Guide test SA-42", "doc_type": "procedure", "version": "v1",
        "content_hash": sha256_hex(repr(values).encode()), "uri": "storage://test",
    } | values
    document = SourceDocument(**data)
    db.add(document)
    db.flush()
    return document


def test_file_information_is_saved_with_defaults(db: Session):
    program = db.scalars(select(Program).where(Program.code == "IIT-LIC-INFO")).one()
    document = _doc(db, program_id=program.id, original_filename="guide.pdf", mime_type="application/pdf",
                    size_bytes=1234)
    db.refresh(document)
    assert document.status is SourceDocumentStatus.draft
    assert document.visibility is DocumentVisibility.public
    assert document.extraction_status is ExtractionStatus.pending
    assert document.program.code == "IIT-LIC-INFO" and document.institution.code == "IIT"
    assert (document.original_filename, document.mime_type, document.size_bytes) == ("guide.pdf",
                                                                                     "application/pdf", 1234)


@pytest.mark.parametrize("values", [
    {"status": "active"},                       # publié sans date de publication
    {"status": "archived"},                     # retiré sans date de retrait
    {"size_bytes": 0},
])
def test_check_constraints(db: Session, values):
    with pytest.raises(IntegrityError) as exc:
        _doc(db, **values)
    assert isinstance(exc.value.orig, pg.CheckViolation)


def test_version_lineage_is_linear(db: Session):
    v1 = _doc(db, title="Brochure lignée", version="v1")
    _doc(db, title="Brochure lignée", version="v2", previous_version_id=v1.id)
    with pytest.raises(IntegrityError) as exc:
        _doc(db, title="Brochure lignée", version="v2-bis", previous_version_id=v1.id)
    assert isinstance(exc.value.orig, pg.UniqueViolation)


def test_title_and_version_are_unique(db: Session):
    _doc(db, title="Doublon", version="v1")
    with pytest.raises(IntegrityError):
        _doc(db, title="Doublon", version="v1", content_hash="f" * 64)


def test_publication_status_is_historised_with_actor(db: Session, user_by_email):
    actor = user_by_email("responsable.iit")
    db.execute(text("SELECT set_config('app.current_user_id', :u, true)"), {"u": str(actor.id)})
    document = _doc(db)
    document.status = "active"
    document.published_at = datetime.now(UTC)
    db.flush()
    rows = db.execute(
        select(StatusHistory.old_status, StatusHistory.new_status, StatusHistory.changed_by)
        .where(StatusHistory.entity_type == "source_documents", StatusHistory.entity_id == document.id)
        .order_by(StatusHistory.id)
    ).all()
    assert rows == [(None, "draft", actor.id), ("draft", "active", actor.id)]


def test_migration_adds_columns_and_trigger(owner_db: Session):
    columns = set(owner_db.scalars(text(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'source_documents'"
    )))
    assert {"program_id", "original_filename", "mime_type", "size_bytes", "uploaded_by", "visibility",
            "previous_version_id", "published_at", "archived_at", "extraction_status",
            "extraction_report"} <= columns
    assert owner_db.scalar(text(
        "SELECT count(*) FROM pg_trigger WHERE tgname = 'trg_source_documents_status_history'"
    )) == 1
