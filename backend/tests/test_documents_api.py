"""SA-41 / SA-42 — API des documents officiels : import, consultation, modification, publication, versions, retrait.

Les fichiers sont écrits dans un dossier temporaire (stockage remplacé), la base est la vraie base de test.
"""

import itertools

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage, get_document_storage, key_from_uri, sha256_hex
from app.models import AuditLog, Program, SourceDocument, StatusHistory
from scripts.sample_documents import build_docx, build_pdf

API = "/api/v1/documents"
PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_counter = itertools.count(1)


def pdf(text: str | None = None) -> bytes:
    """PDF unique à chaque appel (le SHA-256 d'un fichier est unique en base)."""
    return build_pdf([("h1", "Guide d'admission (DEMO)"), ("p", text or f"Contenu de test n°{next(_counter)}.")])


@pytest.fixture
def storage(tmp_path) -> LocalDocumentStorage:
    return LocalDocumentStorage(tmp_path / "documents")


@pytest.fixture
def api(client, storage):
    client.app.dependency_overrides[get_document_storage] = lambda: storage
    return client


@pytest.fixture
def upload(api, auth):
    def _upload(who: str = "admin", *, content: bytes | None = None, filename: str = "guide.pdf",
                mime: str = PDF_MIME, **fields):
        data = {"title": f"Guide d'admission test {next(_counter)}", "doc_type": "procedure",
                "version": "2026-2027"} | {k: str(v).lower() if isinstance(v, bool) else str(v)
                                          for k, v in fields.items()}
        return api.post(API, data=data, files={"file": (filename, content or pdf(), mime)}, headers=auth(who))

    return _upload


def _created(resp) -> dict:
    assert resp.status_code == 201, resp.text
    return resp.json()


# ------------------------------------------------------------------- droits d'accès
def test_upload_requires_authentication(api):
    r = api.post(API, data={"title": "Test", "doc_type": "faq", "version": "v1"},
                 files={"file": ("a.pdf", pdf(), PDF_MIME)})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"


@pytest.mark.parametrize("who", ["amine.candidat", "direction", "responsable.entretien"])
def test_upload_forbidden_for_other_roles(upload, who):
    r = upload(who)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"


def test_list_forbidden_for_candidates(api, auth):
    assert api.get(API, headers=auth("amine.candidat")).status_code == 403
    assert api.get(API).status_code == 401


# --------------------------------------------------------------------------- import
def test_admin_uploads_pdf_as_draft(upload, storage, db: Session, user_by_email, program_id):
    content = pdf("Conditions d'admission en licence.")
    body = _created(upload(content=content, filename="Guide été 2026.pdf", institution_id=1,
                           program_id=program_id("IIT-LIC-INFO"), document_date="2026-09-15"))
    admin = user_by_email("admin")
    assert body["status"] == "draft" and body["published_at"] is None
    assert body["visibility"] == "public" and body["extraction_status"] == "pending"
    assert body["institution"]["code"] == "IIT" and body["program"]["code"] == "IIT-LIC-INFO"
    assert body["document_date"] == "2026-09-15" and body["uploaded_by"] == admin.id
    assert body["chunk_count"] == 0 and body["is_demo"] is False
    assert body["file"] == {
        "has_file": True, "original_filename": "Guide été 2026.pdf", "mime_type": PDF_MIME,
        "size_bytes": len(content), "sha256": sha256_hex(content),
        "download_url": f"{API}/{body['id']}/fichier",
    }
    # lien fichier <-> informations : le fichier stocké est retrouvé par l'uri enregistrée en base
    document = db.get(SourceDocument, body["id"])
    assert storage.read(key_from_uri(document.uri), expected_sha256=document.content_hash) == content
    audit = db.scalars(select(AuditLog).where(AuditLog.entity_type == "source_documents",
                                              AuditLog.entity_id == body["id"])).one()
    assert audit.action == "document.create" and audit.actor_user_id == admin.id
    history = db.scalars(select(StatusHistory).where(StatusHistory.entity_type == "source_documents",
                                                     StatusHistory.entity_id == body["id"])).one()
    assert (history.new_status, history.changed_by) == ("draft", admin.id)


def test_upload_docx_and_publish_immediately(upload):
    content = build_docx([("h1", "FAQ (DEMO)"), ("p", f"Réponse {next(_counter)}")])
    body = _created(upload(content=content, filename="faq.docx", mime="application/octet-stream",
                           doc_type="faq", publish=True))
    assert body["file"]["mime_type"] == DOCX_MIME  # type réel détecté, pas le type annoncé
    assert body["status"] == "active" and body["published_at"] is not None


def test_responsable_uploads_for_own_institution_by_default(upload):
    body = _created(upload("responsable.isb"))
    assert body["institution"]["code"] == "ISB"


def test_institution_deduced_from_program(upload, program_id):
    body = _created(upload(program_id=program_id("ISB-MAS-MKT")))
    assert body["institution"]["code"] == "ISB"


@pytest.mark.parametrize("fields", [{"institution_id": 2}, {"program_code": "ISB-LIC-GEST"}])
def test_responsable_cannot_upload_outside_scope(upload, program_id, fields):
    if "program_code" in fields:
        fields = {"program_id": program_id(fields["program_code"])}
    r = upload("responsable.iit", **fields)
    assert r.status_code == 403


def test_transverse_documents_are_reserved_to_admin(upload, api, auth):
    body = _created(upload("admin"))  # sans établissement ni formation : document transverse
    assert body["institution"] is None
    assert api.get(f"{API}/{body['id']}", headers=auth("responsable.iit")).status_code == 200  # lisible
    r = api.patch(f"{API}/{body['id']}", json={"title": "Nouveau titre"}, headers=auth("responsable.iit"))
    assert r.status_code == 403  # mais pas modifiable


@pytest.mark.parametrize(("fields", "loc"), [
    ({"program_id": 999999}, "program_id"),
    ({"institution_id": 999999}, "institution_id"),
    ({"institution_id": 2, "program_code": "IIT-LIC-INFO"}, "program_id"),  # formation d'un autre établissement
    ({"program_code": "ISB-LIC-ARCH"}, "program_id"),                        # formation archivée
])
def test_invalid_references(upload, program_id, fields, loc):
    fields = dict(fields)
    if "program_code" in fields:
        fields["program_id"] = program_id(fields.pop("program_code"))
    r = upload(**fields)
    assert r.status_code == 422
    assert r.json()["error"]["details"][0]["loc"] == ["body", loc]


@pytest.mark.parametrize(("content", "filename"), [
    (b"Ceci est un simple fichier texte.", "piege.pdf"),          # extension trompeuse
    (b"\x89PNG\r\n\x1a\n" + b"0" * 64, "image.pdf"),              # image renommée
    (b"PK\x03\x04 archive zip qui n'est pas un docx", "faux.docx"),
])
def test_rejects_files_that_are_not_pdf_or_docx(upload, content, filename):
    r = upload(content=content, filename=filename)
    assert r.status_code == 422
    assert r.json()["error"]["details"][0]["type"] == "unsupported_format"


def test_rejects_empty_file(api, auth):
    r = api.post(API, data={"title": "Vide", "doc_type": "faq", "version": "v1"},
                 files={"file": ("vide.pdf", b"", PDF_MIME)}, headers=auth("admin"))
    assert r.status_code == 422


def test_rejects_too_large_file(upload, monkeypatch):
    monkeypatch.setattr(get_settings(), "documents_max_upload_mb", 1)
    r = upload(content=b"%PDF-1.7\n" + b"0" * (1024 * 1024 + 10))
    assert r.status_code == 422
    assert "trop volumineux" in r.json()["error"]["message"]


@pytest.mark.parametrize("data", [
    {"doc_type": "faq", "version": "v1"},                                   # titre manquant
    {"title": "Titre", "doc_type": "inconnu", "version": "v1"},             # catégorie invalide
    {"title": "Titre", "doc_type": "faq", "version": "v1", "language": "français"},
    {"title": "Titre", "doc_type": "faq", "version": "v1", "visibility": "secret"},
])
def test_upload_form_validation(api, auth, data):
    r = api.post(API, data=data, files={"file": ("a.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


def test_same_file_cannot_be_imported_twice(upload):
    content = pdf()
    first = _created(upload(content=content, institution_id=1))
    r = upload(content=content, institution_id=1)
    assert r.status_code == 409
    assert r.json()["error"]["details"] == {"document_id": first["id"]}


def test_duplicate_does_not_reveal_documents_outside_scope(upload):
    content = pdf()
    _created(upload("responsable.iit", content=content, visibility="internal"))
    r = upload("responsable.isb", content=content)
    assert r.status_code == 409
    assert "autre périmètre" in r.json()["error"]["message"]
    assert r.json()["error"]["details"] is None


def test_title_and_version_must_be_unique(upload):
    _created(upload(title="Brochure unique", version="v1", institution_id=1))
    assert upload(title="Brochure unique", version="v1", institution_id=1).status_code == 409


# ------------------------------------------------------------------------ lecture
def test_list_filters_and_scope(upload, api, auth, program_id):
    iit = _created(upload(title="Règlement des examens IIT", doc_type="procedure", institution_id=1,
                          visibility="internal"))
    isb = _created(upload(title="Brochure master marketing", doc_type="brochure",
                          program_id=program_id("ISB-MAS-MKT"), publish=True))

    def ids(who: str, **params) -> set[int]:
        r = api.get(API, params=params, headers=auth(who))
        assert r.status_code == 200, r.text
        return {d["id"] for d in r.json()["items"]}

    assert {iit["id"], isb["id"]} <= ids("admin")
    assert {iit["id"], isb["id"]} <= ids("direction")
    assert iit["id"] in ids("responsable.iit") and isb["id"] not in ids("responsable.iit")
    assert isb["id"] in ids("responsable.isb") and iit["id"] not in ids("responsable.isb")
    assert ids("admin", etablissement="isb") & {iit["id"], isb["id"]} == {isb["id"]}
    assert ids("admin", categorie="brochure", q="master") == {isb["id"]}
    assert ids("admin", visibilite="internal") & {iit["id"], isb["id"]} == {iit["id"]}
    assert ids("admin", statut="draft") & {iit["id"], isb["id"]} == {iit["id"]}
    assert ids("admin", formation=program_id("ISB-MAS-MKT")) == {isb["id"]}
    assert ids("admin", q="100%_") == set()


def test_list_pagination_and_seed_documents(api, auth):
    r = api.get(API, params={"taille": 2, "tri": "titre", "statut": "active"}, headers=auth("admin"))
    body = r.json()
    assert body["total"] >= 5 and body["pages"] >= 3 and len(body["items"]) == 2
    assert all(item["is_demo"] for item in body["items"])  # documents DEMO du seed


def test_detail_outside_scope_is_404(upload, api, auth):
    doc = _created(upload("responsable.iit"))
    r = api.get(f"{API}/{doc['id']}", headers=auth("responsable.isb"))
    assert r.status_code == 404
    assert api.get(f"{API}/999999", headers=auth("admin")).status_code == 404


def test_download_original_file(upload, api, auth):
    content = pdf()
    doc = _created(upload(content=content, filename="Règlement été.pdf"))
    r = api.get(f"{API}/{doc['id']}/fichier", headers=auth("direction"))
    assert r.status_code == 200
    assert r.content == content
    assert r.headers["content-type"] == PDF_MIME
    assert r.headers["x-content-type-options"] == "nosniff"
    disposition = r.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="Reglement ete.pdf"')
    assert "filename*=UTF-8''R%C3%A8glement%20%C3%A9t%C3%A9.pdf" in disposition


def test_download_seed_document_without_file_is_404(api, auth, db: Session):
    demo = db.scalars(select(SourceDocument).where(SourceDocument.version == "DEMO")).first()
    r = api.get(f"{API}/{demo.id}/fichier", headers=auth("admin"))
    assert r.status_code == 404


def test_download_detects_tampered_file(upload, api, auth, storage, db: Session):
    doc = _created(upload())
    key = key_from_uri(db.get(SourceDocument, doc["id"]).uri)
    (storage.root / key).write_bytes(b"%PDF-1.7 fichier remplace sur le disque")
    r = api.get(f"{API}/{doc['id']}/fichier", headers=auth("admin"))
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "file_integrity_error"


# --------------------------------------------------------------------- modification
def test_patch_metadata(upload, api, auth, db: Session, program_id):
    doc = _created(upload("responsable.iit"))
    payload = {"title": "Guide  renommé ", "doc_type": "faq", "visibility": "internal",
               "program_id": program_id("IIT-PREPA-MP"), "document_date": "2026-10-01", "version": "v2-brouillon"}
    r = api.patch(f"{API}/{doc['id']}", json=payload, headers=auth("responsable.iit"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["title"], body["doc_type"], body["visibility"], body["version"]) == (
        "Guide renommé", "faq", "internal", "v2-brouillon")
    assert body["program"]["code"] == "IIT-PREPA-MP" and body["document_date"] == "2026-10-01"
    audit = db.scalars(select(AuditLog).where(AuditLog.entity_id == doc["id"], AuditLog.action == "document.update")
                       ).one()
    assert audit.details["fields"] == ["doc_type", "document_date", "program_id", "title", "version", "visibility"]
    # dissocier la formation
    r = api.patch(f"{API}/{doc['id']}", json={"program_id": None}, headers=auth("responsable.iit"))
    assert r.json()["program"] is None and r.json()["institution"]["code"] == "IIT"


@pytest.mark.parametrize(("payload", "code"), [
    ({"content_hash": "0" * 64}, 422),     # champ inconnu (le fichier ne se modifie pas)
    ({"title": None}, 422),
    ({"title": "ab"}, 422),
    ({"institution_id": 2}, 403),          # vers un autre établissement
])
def test_patch_rejections(upload, api, auth, payload, code):
    doc = _created(upload("responsable.iit"))
    r = api.patch(f"{API}/{doc['id']}", json=payload, headers=auth("responsable.iit"))
    assert r.status_code == code, r.text


def test_version_label_is_frozen_once_published(upload, api, auth):
    doc = _created(upload(publish=True, institution_id=1))
    r = api.patch(f"{API}/{doc['id']}", json={"version": "autre"}, headers=auth("admin"))
    assert r.status_code == 422


def test_other_institution_cannot_patch(upload, api, auth):
    doc = _created(upload("responsable.iit"))
    r = api.patch(f"{API}/{doc['id']}", json={"title": "Piratage"}, headers=auth("responsable.isb"))
    assert r.status_code == 404  # hors périmètre : invisible


# ----------------------------------------------------------- publication et versions
def test_publish_new_version_and_history(upload, api, auth, db: Session, program_id):
    headers = auth("responsable.iit")
    v1 = _created(upload("responsable.iit", title="Brochure licence", version="2025-2026",
                         program_id=program_id("IIT-LIC-INFO"), visibility="public"))
    r = api.post(f"{API}/{v1['id']}/publier", headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "active" and r.json()["published_at"]
    assert api.post(f"{API}/{v1['id']}/publier", headers=headers).json()["status"] == "active"  # idempotent

    r = api.post(f"{API}/{v1['id']}/versions", data={"version": "2026-2027"},
                 files={"file": ("brochure-2026.pdf", pdf(), PDF_MIME)}, headers=headers)
    assert r.status_code == 201, r.text
    v2 = r.json()
    assert v2["status"] == "draft" and v2["previous_version_id"] == v1["id"]
    assert (v2["title"], v2["doc_type"], v2["program"]["code"], v2["institution"]["code"]) == (
        "Brochure licence", "procedure", "IIT-LIC-INFO", "IIT")
    assert api.get(f"{API}/{v1['id']}", headers=headers).json()["next_version_id"] == v2["id"]

    versions = api.get(f"{API}/{v2['id']}/versions", headers=headers).json()
    assert [v["id"] for v in versions["versions"]] == [v1["id"], v2["id"]]
    assert versions["current_version_id"] == v1["id"]

    r = api.post(f"{API}/{v2['id']}/publier", headers=headers)
    assert r.status_code == 200 and r.json()["status"] == "active"
    old = api.get(f"{API}/{v1['id']}", headers=headers).json()
    assert old["status"] == "superseded"
    assert api.get(f"{API}/{v1['id']}/versions", headers=headers).json()["current_version_id"] == v2["id"]

    history = db.execute(select(StatusHistory.new_status).where(
        StatusHistory.entity_type == "source_documents", StatusHistory.entity_id == v1["id"]
    ).order_by(StatusHistory.id)).scalars().all()
    assert history == ["draft", "active", "superseded"]
    actions = set(db.scalars(select(AuditLog.action).where(AuditLog.entity_id.in_([v1["id"], v2["id"]]),
                                                           AuditLog.entity_type == "source_documents")))
    assert actions == {"document.create", "document.publish", "document.new_version"}


def test_new_version_published_immediately(upload, api, auth):
    v1 = _created(upload(publish=True, institution_id=1))
    r = api.post(f"{API}/{v1['id']}/versions", data={"version": "v2", "title": "Guide mis à jour",
                                                     "publish": "true"},
                 files={"file": ("v2.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
    assert r.status_code == 201 and r.json()["status"] == "active" and r.json()["title"] == "Guide mis à jour"
    assert api.get(f"{API}/{v1['id']}", headers=auth("admin")).json()["status"] == "superseded"


def test_superseded_versions_are_listed_on_request(upload, api, auth):
    v1 = _created(upload(publish=True, institution_id=1))
    api.post(f"{API}/{v1['id']}/versions", data={"version": "v2", "publish": "true"},
             files={"file": ("v2.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
    default_ids = {d["id"] for d in api.get(API, params={"taille": 100}, headers=auth("admin")).json()["items"]}
    superseded = api.get(API, params={"statut": "superseded"}, headers=auth("admin")).json()["items"]
    assert v1["id"] not in default_ids and v1["id"] in {d["id"] for d in superseded}


def test_versions_must_follow_the_latest_one(upload, api, auth):
    v1 = _created(upload(institution_id=1))
    r = api.post(f"{API}/{v1['id']}/versions", data={"version": "v2"},
                 files={"file": ("v2.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
    v2 = r.json()
    r = api.post(f"{API}/{v1['id']}/versions", data={"version": "v3"},
                 files={"file": ("v3.pdf", pdf(), PDF_MIME)}, headers=auth("admin"))
    assert r.status_code == 409 and r.json()["error"]["details"] == {"latest_version_id": v2["id"]}
    r = api.post(f"{API}/{v1['id']}/publier", headers=auth("admin"))  # brouillon plus ancien que v2
    assert r.status_code == 409
    same_file = api.post(f"{API}/{v2['id']}/versions", data={"version": "v3"},
                         files={"file": ("v3.pdf", api.get(f"{API}/{v2['id']}/fichier",
                                                           headers=auth("admin")).content, PDF_MIME)},
                         headers=auth("admin"))
    assert same_file.status_code == 409  # fichier identique à la version précédente


def test_withdraw_document(upload, api, auth, db: Session):
    doc = _created(upload("responsable.isb", publish=True))
    headers = auth("responsable.isb")
    r = api.post(f"{API}/{doc['id']}/retirer", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "archived" and body["archived_at"] is not None
    assert api.post(f"{API}/{doc['id']}/retirer", headers=headers).json()["archived_at"] == body["archived_at"]
    assert api.get(f"{API}/{doc['id']}", headers=headers).status_code == 200  # reste consultable
    assert api.patch(f"{API}/{doc['id']}", json={"title": "Modif"}, headers=headers).status_code == 409
    assert api.post(f"{API}/{doc['id']}/publier", headers=headers).status_code == 409
    # un document retiré peut revenir sous la forme d'une nouvelle version
    r = api.post(f"{API}/{doc['id']}/versions", data={"version": "2027", "publish": "true"},
                 files={"file": ("retour.pdf", pdf(), PDF_MIME)}, headers=headers)
    assert r.status_code == 201 and r.json()["status"] == "active"
    assert db.get(SourceDocument, doc["id"]).status.value == "archived"


def test_delete_is_not_allowed(upload, api, auth):
    doc = _created(upload())
    r = api.delete(f"{API}/{doc['id']}", headers=auth("admin"))
    assert r.status_code == 405
    assert r.json()["error"]["code"] == "method_not_allowed"


def test_direction_is_read_only(upload, api, auth):
    doc = _created(upload())
    headers = auth("direction")
    assert api.get(f"{API}/{doc['id']}/versions", headers=headers).status_code == 200
    assert api.post(f"{API}/{doc['id']}/publier", headers=headers).status_code == 403
    assert api.post(f"{API}/{doc['id']}/retirer", headers=headers).status_code == 403
    assert api.patch(f"{API}/{doc['id']}", json={"title": "Direction"}, headers=headers).status_code == 403


def test_program_change_updates_indexed_chunks(upload, api, auth, db: Session, program_id):
    from app.models import DocumentChunk

    doc = _created(upload(program_id=program_id("IIT-LIC-INFO")))
    db.add(DocumentChunk(source_document_id=doc["id"], chunk_index=0, content="Passage",
                         program_id=program_id("IIT-LIC-INFO")))
    db.flush()
    api.patch(f"{API}/{doc['id']}", json={"program_id": program_id("IIT-ING-GI")}, headers=auth("admin"))
    db.expire_all()
    chunk = db.scalars(select(DocumentChunk).where(DocumentChunk.source_document_id == doc["id"])).one()
    assert chunk.program_id == db.scalars(select(Program.id).where(Program.code == "IIT-ING-GI")).one()
