"""SA-48 — Détection automatique des changements des documents (table document_changes + trigger)."""

import itertools

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage, get_document_storage
from app.models import DocumentChange
from app.rag.embeddings import FakeEmbeddings, get_embedding_client
from scripts.sample_documents import build_pdf

DOCS = "/api/v1/documents"
CHANGES = "/api/v1/synchronisation/changements"
PDF_MIME = "application/pdf"
_counter = itertools.count(1)


def pdf(text: str | None = None) -> bytes:
    return build_pdf([("h1", "Guide d'admission (DEMO)"), ("p", text or f"Contenu SA-48 n°{next(_counter)}.")])


@pytest.fixture
def api(client, tmp_path):
    storage = LocalDocumentStorage(tmp_path / "documents")
    client.app.dependency_overrides[get_document_storage] = lambda: storage
    client.app.dependency_overrides[get_embedding_client] = lambda: FakeEmbeddings(
        dimension=get_settings().embedding_dim
    )
    return client


@pytest.fixture
def upload(api, auth):
    def _upload(who: str = "admin", **fields) -> dict:
        data = {"title": f"Document SA-48 {next(_counter)}", "doc_type": "procedure", "version": "2026-2027"}
        data |= {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in fields.items()}
        r = api.post(DOCS, data=data, files={"file": ("guide.pdf", pdf(), PDF_MIME)}, headers=auth(who))
        assert r.status_code == 201, r.text
        return r.json()

    return _upload


def _changes(db: Session, document_id: int) -> list[DocumentChange]:
    db.expire_all()
    return list(db.scalars(select(DocumentChange).where(DocumentChange.source_document_id == document_id)
                           .order_by(DocumentChange.id)).all())


def _types(db: Session, document_id: int) -> list[str]:
    return [c.change_type.value for c in _changes(db, document_id)]


def test_upload_records_created_change(upload, db, user_by_email):
    doc = upload()
    changes = _changes(db, doc["id"])
    assert [c.change_type.value for c in changes] == ["created"]
    change = changes[0]
    assert change.new_status == "draft" and change.old_status is None
    assert change.processed_at is None  # en attente de synchronisation
    assert change.content_hash == doc["file"]["sha256"]
    assert change.changed_by == user_by_email("admin").id


def test_publish_and_withdraw_are_recorded(upload, api, auth, db):
    doc = upload()
    headers = auth("admin")
    assert api.post(f"{DOCS}/{doc['id']}/publier", headers=headers).status_code == 200
    assert api.post(f"{DOCS}/{doc['id']}/retirer", headers=headers).status_code == 200
    changes = _changes(db, doc["id"])
    assert [c.change_type.value for c in changes] == ["created", "published", "withdrawn"]
    assert (changes[1].old_status, changes[1].new_status) == ("draft", "active")
    assert (changes[2].old_status, changes[2].new_status) == ("active", "archived")


def test_new_version_records_created_and_superseded(upload, api, auth, db):
    old = upload(publish=True)
    r = api.post(f"{DOCS}/{old['id']}/versions", data={"version": "2027-2028", "publish": "true"},
                 files={"file": ("v2.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
    assert r.status_code == 201, r.text
    new = r.json()
    assert _types(db, old["id"])[-1] == "superseded"
    assert "created" in _types(db, new["id"])
    assert _types(db, new["id"])[-1] in ("created", "published")
    assert new["status"] == "active"


def test_metadata_update_lists_changed_fields(upload, api, auth, db):
    doc = upload()
    r = api.patch(f"{DOCS}/{doc['id']}", json={"title": "Nouveau titre SA-48"}, headers=auth("admin"))
    assert r.status_code == 200, r.text
    change = _changes(db, doc["id"])[-1]
    assert change.change_type.value == "metadata_updated"
    assert change.changed_fields == ["title"]


def test_indexing_does_not_create_a_change(upload, api, auth, db):
    """L'indexation met à jour last_synced_at / extraction_status : ce n'est pas un changement du document."""
    doc = upload()
    before = _types(db, doc["id"])
    r = api.post(f"{DOCS}/{doc['id']}/indexer", headers=auth("admin"))
    assert r.status_code == 200, r.text
    assert _types(db, doc["id"]) == before


def test_history_cannot_be_deleted(upload, db):
    doc = upload()
    with pytest.raises(DBAPIError):
        db.execute(delete(DocumentChange).where(DocumentChange.source_document_id == doc["id"]))
        db.flush()
    db.rollback()


def test_api_lists_pending_changes_with_filters(upload, api, auth):
    doc = upload()
    headers = auth("admin")
    api.post(f"{DOCS}/{doc['id']}/publier", headers=headers)
    r = api.get(CHANGES, params={"document": doc["id"], "a_traiter": "true"}, headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2
    assert [item["change_type"] for item in body["items"]] == ["published", "created"]  # plus récent d'abord
    assert all(item["processed"] is False for item in body["items"])
    assert body["items"][0]["document_title"] == doc["title"]

    r = api.get(CHANGES, params={"document": doc["id"], "type": "published"}, headers=headers)
    assert r.json()["total"] == 1
    assert api.get(CHANGES, params={"document": doc["id"], "a_traiter": "false"}, headers=headers).json()["total"] == 0


def test_summary_counts_pending_changes(upload, api, auth):
    headers = auth("admin")
    before = api.get(f"{CHANGES}/resume", headers=headers).json()
    upload()
    after = api.get(f"{CHANGES}/resume", headers=headers).json()
    assert after["pending"] == before["pending"] + 1
    assert after["pending_documents"] == before["pending_documents"] + 1
    assert after["by_type"]["created"] == before["by_type"].get("created", 0) + 1


def test_responsable_only_sees_own_institution(upload, api, auth):
    iit_doc = upload("responsable.iit")
    isb_doc = upload("responsable.isb")
    r = api.get(CHANGES, params={"taille": 100, "a_traiter": "true"}, headers=auth("responsable.isb"))
    ids = {item["document_id"] for item in r.json()["items"]}
    assert isb_doc["id"] in ids
    assert iit_doc["id"] not in ids


def test_access_is_restricted(api, auth):
    assert api.get(CHANGES).status_code == 401
    assert api.get(CHANGES, headers=auth("amine.candidat")).status_code == 403
    assert api.get(CHANGES, headers=auth("direction")).status_code == 200