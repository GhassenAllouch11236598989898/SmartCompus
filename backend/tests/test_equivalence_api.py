"""SA-70 — API du dossier de demande d'équivalence (candidat) : demande, pièces, extraction, corrections, validation.

Base de test réelle (transaction annulée), stockage privé dans un dossier temporaire. Sauf le dernier test (marqué
``llm_live``, lancé seulement avec ``LLM_LIVE_TESTS=1`` et un serveur LLM réel), le LLM est SIMULÉ (FakeLLMClient).
"""

import itertools
import json
import os
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.storage import LocalDocumentStorage, get_document_storage, get_equivalence_storage
from app.llm.client import FakeLLMClient, get_llm_client
from app.main import create_app
from app.models import (
    AuditLog,
    Dossier,
    DocumentChunk,
    EquivalenceDocument,
    EquivalenceRequest,
    EquivalenceSubject,
    SourceDocument,
)
from scripts.sample_documents import build_docx, build_pdf, build_scanned_pdf
from test_equivalence_extraction import PROSE_BLOCKS, SYLLABUS_BLOCKS, TRANSCRIPT_BLOCKS

API = "/api/v1/dossiers/me/equivalences"
PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_counter = itertools.count(1)


@pytest.fixture
def storage(tmp_path) -> LocalDocumentStorage:
    return LocalDocumentStorage(tmp_path / "equivalences")


@pytest.fixture
def llm() -> FakeLLMClient:
    return FakeLLMClient(responses=[])


@pytest.fixture
def api(client, storage, llm):
    client.app.dependency_overrides[get_equivalence_storage] = lambda: storage
    client.app.dependency_overrides[get_llm_client] = lambda: llm
    return client


@pytest.fixture
def new_request(api, auth, program_id):
    def _create(who: str = "amine.candidat", program: str = "IIT-ING-GI", **fields) -> dict:
        body = {"target_program_id": program_id(program), "origin_diploma": "Licence (L2) Informatique",
                "origin_institution": "Faculté des sciences (FICTIF)", "origin_country": "TN",
                "origin_level": "bac_plus_2", "specialty": "Informatique",
                "requested_entry_level": "1ère année cycle ingénieur"} | fields
        r = api.post(API, json=body, headers=auth(who))
        assert r.status_code == 201, r.text
        return r.json()

    return _create


@pytest.fixture
def upload(api, auth):
    def _upload(request_id: int, files: list[tuple[str, bytes, str]], document_type: str = "transcript",
                who: str = "amine.candidat"):
        return api.post(f"{API}/{request_id}/documents", data={"document_type": document_type},
                        files=[("files", f) for f in files], headers=auth(who))

    return _upload


def transcript_pdf() -> bytes:
    return build_pdf([*TRANSCRIPT_BLOCKS, ("p", f"Exemplaire FICTIF n°{next(_counter)}")])


def syllabus_docx() -> bytes:
    return build_docx([*SYLLABUS_BLOCKS, ("p", f"Exemplaire FICTIF n°{next(_counter)}")])


def extract(api, auth, request_id: int, who: str = "amine.candidat") -> dict:
    r = api.post(f"{API}/{request_id}/extraction", headers=auth(who))
    assert r.status_code == 200, r.text
    return r.json()


def subjects(api, auth, request_id: int, who: str = "amine.candidat", **params) -> dict:
    r = api.get(f"{API}/{request_id}/matieres", params=params, headers=auth(who))
    assert r.status_code == 200, r.text
    return r.json()


def audit_actions(db: Session, request_id: int) -> list[str]:
    return list(db.scalars(select(AuditLog.action).where(AuditLog.entity_type == "equivalence_requests",
                                                         AuditLog.entity_id == request_id).order_by(AuditLog.id)))


# ------------------------------------------------------------------------- création et accès
def test_candidate_creates_request_linked_to_own_dossier(new_request, db: Session, user_by_email):
    body = new_request()
    assert body["status"] == "submitted" and body["editable"] is True
    assert body["target_program"]["code"] == "IIT-ING-GI" and body["target_program"]["institution_code"] == "IIT"
    assert body["specialty"] == "Informatique" and body["origin_level"] == "bac_plus_2"
    assert body["documents_count"] == 0 and body["subjects_count"] == 0 and body["subjects_validated_at"] is None
    request = db.get(EquivalenceRequest, body["id"])
    dossier = db.get(Dossier, request.dossier_id)
    assert dossier.candidate.user_id == user_by_email("amine.candidat").id  # dossier du candidat connecté
    assert audit_actions(db, body["id"]) == ["equivalence.create"]


def test_dossier_is_created_when_candidate_has_none(new_request, db: Session, user_by_email):
    body = new_request("yasmine.candidat", "ISB-MAS-MKT", requested_entry_level="Master 1")
    dossier = db.get(Dossier, body["dossier_id"])
    assert dossier.status.value == "open" and dossier.campaign.institution.code == "ISB"
    assert dossier.candidate.user_id == user_by_email("yasmine.candidat").id


def test_visitor_and_other_roles_are_refused(api, auth, program_id):
    body = {"target_program_id": program_id("IIT-ING-GI"), "origin_diploma": "L2", "origin_institution": "FS"}
    assert api.post(API, json=body).status_code == 401
    assert api.get(API).status_code == 401
    for who in ("admin", "responsable.iit", "direction"):
        r = api.post(API, json=body, headers=auth(who))
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"


def test_create_validation_errors(api, auth, program_id):
    headers = auth("amine.candidat")
    base = {"target_program_id": program_id("IIT-ING-GI"), "origin_diploma": "L2", "origin_institution": "FS"}
    assert api.post(API, json=base | {"origin_country": "Tunisie"}, headers=headers).status_code == 422
    assert api.post(API, json=base | {"statut": "accepted"}, headers=headers).status_code == 422  # champ inconnu
    for code in ("IIT-ING-GC", "ISB-LIC-ARCH"):  # brouillon, archivée
        r = api.post(API, json=base | {"target_program_id": program_id(code)}, headers=headers)
        assert r.status_code == 422 and r.json()["error"]["details"][0]["loc"] == ["body", "target_program_id"]


def test_duplicate_request_for_same_program_is_refused(new_request, api, auth, program_id):
    new_request()
    r = api.post(API, json={"target_program_id": program_id("IIT-ING-GI"), "origin_diploma": "L2",
                            "origin_institution": "FS"}, headers=auth("amine.candidat"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "duplicate_request"


def test_list_get_and_update_own_requests(new_request, api, auth, program_id, db: Session):
    created = new_request()
    headers = auth("amine.candidat")
    listed = api.get(API, headers=headers).json()
    assert [r["id"] for r in listed] == [created["id"]]
    r = api.patch(f"{API}/{created['id']}", json={"origin_institution": "ISET (FICTIF)", "specialty": "Réseaux",
                                                  "target_program_id": program_id("IIT-LIC-INFO")}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["origin_institution"] == "ISET (FICTIF)" and r.json()["specialty"] == "Réseaux"
    assert r.json()["target_program"]["code"] == "IIT-LIC-INFO"
    assert api.get(f"{API}/{created['id']}", headers=headers).json()["specialty"] == "Réseaux"
    # Changer d'établissement = autre dossier : refusé ; champ obligatoire vidé : refusé.
    r = api.patch(f"{API}/{created['id']}", json={"target_program_id": program_id("ISB-MAS-MKT")}, headers=headers)
    assert r.status_code == 422
    assert api.patch(f"{API}/{created['id']}", json={"origin_diploma": None}, headers=headers).status_code == 422
    update = db.scalars(select(AuditLog).where(AuditLog.action == "equivalence.update",
                                               AuditLog.entity_id == created["id"])).one()
    assert update.details == {"fields": ["origin_institution", "specialty", "target_program_id"]}


def test_other_candidate_cannot_access_request_or_documents(new_request, upload, api, auth):
    created = new_request()
    rid = created["id"]
    document = upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)]).json()[0]
    other = auth("yasmine.candidat")
    assert api.get(API, headers=other).json() == []
    for method, path in [("get", ""), ("patch", ""), ("get", "/documents"), ("get", f"/documents/{document['id']}"),
                         ("get", f"/documents/{document['id']}/fichier"), ("post", "/extraction"),
                         ("get", "/matieres"), ("post", "/matieres/validation")]:
        kwargs = {"json": {"specialty": "X1"}} if method == "patch" else {}
        r = getattr(api, method)(f"{API}/{rid}{path}", headers=other, **kwargs)
        assert r.status_code == 404, (method, path, r.status_code)
    r = upload(rid, [("autre.pdf", transcript_pdf(), PDF_MIME)], who="yasmine.candidat")
    assert r.status_code == 404
    # Pièce d'une autre demande, même avec le bon candidat : 404.
    other_request = new_request("yasmine.candidat", "ISB-MAS-MKT")
    r = api.get(f"{API}/{other_request['id']}/documents/{document['id']}", headers=other)
    assert r.status_code == 404


def test_request_under_review_is_read_only(api, auth, db: Session):
    """Demande de démonstration de karim.candidat : à l'étude par un responsable."""
    seeded = api.get(API, headers=auth("karim.candidat")).json()
    assert len(seeded) == 1 and seeded[0]["status"] == "under_review" and seeded[0]["editable"] is False
    rid = seeded[0]["id"]
    headers = auth("karim.candidat")
    assert api.patch(f"{API}/{rid}", json={"specialty": "Autre"}, headers=headers).json()["error"]["code"] == \
        "request_locked"
    for path, kwargs in [("/extraction", {}), ("/matieres", {"json": {"name": "Physique"}}),
                         ("/matieres/validation", {})]:
        assert api.post(f"{API}/{rid}{path}", headers=headers, **kwargs).status_code == 409
    r = api.post(f"{API}/{rid}/documents", data={"document_type": "transcript"},
                 files=[("files", ("r.pdf", transcript_pdf(), PDF_MIME))], headers=headers)
    assert r.status_code == 409


# ------------------------------------------------------------------------- pièces
def test_upload_transcript_pdf_and_syllabus_docx(new_request, upload, api, auth, storage, db: Session):
    rid = new_request()["id"]
    pdf, docx = transcript_pdf(), syllabus_docx()
    r = upload(rid, [("releve_L2.pdf", pdf, PDF_MIME)])
    assert r.status_code == 201, r.text
    (doc,) = r.json()
    assert doc["document_type"] == "transcript" and doc["mime_type"] == PDF_MIME and doc["file_name"] == "releve_L2.pdf"
    assert doc["extraction_status"] == "pending" and doc["size_bytes"] == len(pdf)
    r = upload(rid, [("descriptif.docx", docx, DOCX_MIME)], "syllabus")
    assert r.status_code == 201 and r.json()[0]["mime_type"] == DOCX_MIME
    r = upload(rid, [("diplome.pdf", build_pdf([("p", "Diplôme FICTIF")]), PDF_MIME)], "diploma")
    assert r.json()[0]["extraction_status"] == "not_applicable"
    listed = api.get(f"{API}/{rid}/documents", headers=auth("amine.candidat")).json()
    assert [d["document_type"] for d in listed] == ["transcript", "syllabus", "diploma"]
    # Fichier privé : stocké sous l'espace de la demande, relu à l'identique (SHA-256 vérifié).
    stored = db.get(EquivalenceDocument, doc["id"])
    assert stored.storage_key.startswith(f"eq{rid}/") and storage.read(stored.storage_key) == pdf
    r = api.get(f"{API}/{rid}/documents/{doc['id']}/fichier", headers=auth("amine.candidat"))
    assert r.status_code == 200 and r.content == pdf and r.headers["cache-control"] == "no-store"
    assert audit_actions(db, rid).count("equivalence.document_upload") == 3


def test_several_files_in_one_upload(new_request, upload):
    rid = new_request()["id"]
    r = upload(rid, [("s1.pdf", transcript_pdf(), PDF_MIME), ("s2.pdf", transcript_pdf(), PDF_MIME)])
    assert r.status_code == 201 and len(r.json()) == 2


def test_documents_stay_private_and_out_of_rag(new_request, upload, api, auth, db: Session, tmp_path, storage):
    rid = new_request()["id"]
    before = (db.scalar(select(func.count()).select_from(SourceDocument)),
              db.scalar(select(func.count()).select_from(DocumentChunk)))
    upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)])
    extract(api, auth, rid)
    after = (db.scalar(select(func.count()).select_from(SourceDocument)),
             db.scalar(select(func.count()).select_from(DocumentChunk)))
    assert before == after  # ni document officiel, ni passage indexé
    assert get_settings().equivalence_storage_dir != get_settings().documents_storage_dir
    assert storage.root != get_document_storage().root
    # Les responsables n'y ont pas accès par l'API des documents officiels.
    assert api.get("/api/v1/documents", params={"q": "releve"}, headers=auth("admin")).json()["total"] == 0


@pytest.mark.parametrize(("name", "content", "mime", "code"), [
    ("notes.txt", b"Algorithmique 14/20", "text/plain", "unsupported_format"),
    ("faux.pdf", b"MZ\x90\x00 executable renomme", PDF_MIME, "unsupported_format"),
    ("abime.pdf", b"%PDF-1.7\n1 0 obj << /Type /Catalog >> fichier tronque", PDF_MIME, "corrupted_file"),
    ("abime.docx", b"PK\x03\x04 archive tronquee", DOCX_MIME, "unsupported_format"),
    ("vide.pdf", b"", PDF_MIME, "value_error"),
])
def test_invalid_or_corrupted_files_are_refused(new_request, upload, db: Session, name, content, mime, code):
    rid = new_request()["id"]
    r = upload(rid, [(name, content, mime)])
    assert r.status_code == 422, r.text
    assert r.json()["error"]["details"][0]["type"] == code
    assert db.scalar(select(func.count()).select_from(EquivalenceDocument)
                     .where(EquivalenceDocument.equivalence_request_id == rid)) == 0


def test_too_large_file_is_refused(new_request, upload, monkeypatch):
    rid = new_request()["id"]
    monkeypatch.setattr(get_settings(), "equivalence_max_upload_mb", 1)
    big = build_pdf([("p", "Relevé FICTIF")]) + b"0" * (1024 * 1024)
    r = upload(rid, [("gros.pdf", big, PDF_MIME)])
    assert r.status_code == 422 and "trop volumineux" in r.json()["error"]["message"]


def test_duplicate_file_and_invalid_batch_store_nothing(new_request, upload, db: Session):
    rid = new_request()["id"]
    pdf = transcript_pdf()
    assert upload(rid, [("releve.pdf", pdf, PDF_MIME)]).status_code == 201
    r = upload(rid, [("copie.pdf", pdf, PDF_MIME)])
    assert r.status_code == 409 and r.json()["error"]["code"] == "duplicate_document"
    r = upload(rid, [("a.pdf", transcript_pdf(), PDF_MIME), ("b.txt", b"texte", "text/plain")])
    assert r.status_code == 422  # tout ou rien : le PDF valide n'est pas enregistré
    twice = transcript_pdf()
    r = upload(rid, [("a.pdf", twice, PDF_MIME), ("a-bis.pdf", twice, PDF_MIME)])
    assert r.status_code == 409
    assert db.scalar(select(func.count()).select_from(EquivalenceDocument)
                     .where(EquivalenceDocument.equivalence_request_id == rid)) == 1


def test_same_file_for_two_candidates_is_stored_separately(new_request, upload, db: Session):
    pdf = transcript_pdf()
    first = upload(new_request()["id"], [("r.pdf", pdf, PDF_MIME)]).json()[0]
    rid = new_request("yasmine.candidat", "ISB-MAS-MKT")["id"]
    second = upload(rid, [("r.pdf", pdf, PDF_MIME)], who="yasmine.candidat").json()[0]
    keys = {db.get(EquivalenceDocument, d["id"]).storage_key for d in (first, second)}
    assert len(keys) == 2


def test_upload_type_must_be_predefined(new_request, upload):
    rid = new_request()["id"]
    assert upload(rid, [("id.pdf", transcript_pdf(), PDF_MIME)], "identity").status_code == 422
    assert upload(rid, [("x.pdf", transcript_pdf(), PDF_MIME)], "script").status_code == 422


def test_document_limit(new_request, upload, monkeypatch):
    rid = new_request()["id"]
    monkeypatch.setattr(get_settings(), "equivalence_max_documents", 1)
    assert upload(rid, [("a.pdf", transcript_pdf(), PDF_MIME)]).status_code == 201
    r = upload(rid, [("b.pdf", transcript_pdf(), PDF_MIME)])
    assert r.status_code == 409 and r.json()["error"]["code"] == "too_many_documents"


# ------------------------------------------------------------------------- extraction
def test_structured_extraction_of_subjects_and_grades(new_request, upload, api, auth, llm, db: Session):
    rid = new_request()["id"]
    transcript = upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)]).json()[0]
    upload(rid, [("descriptif.docx", syllabus_docx(), DOCX_MIME)], "syllabus")
    run = extract(api, auth, rid)
    assert run["subjects_added"] == 6 and run["subjects_total"] == 6
    assert {d["extraction_status"] for d in run["documents"]} == {"succeeded"}
    assert all(d["extraction"]["method"] == "regles" for d in run["documents"])
    assert llm.calls == []  # documents structurés : aucun appel au LLM
    listing = subjects(api, auth, rid)
    assert listing["editable"] is True and listing["subjects_validated_at"] is None
    algo = next(s for s in listing["items"] if s["code"] == "INF101")
    assert algo["name"] == "Algorithmique et programmation" and algo["origin"] == "extracted"
    assert (Decimal(algo["grade"]), Decimal(algo["grade_scale"])) == (Decimal("14.5"), Decimal("20"))
    assert algo["semester"] == "S1" and algo["academic_year"] == "2023-2024" and Decimal(algo["hours"]) == 63
    assert algo["source"] == {"document_id": transcript["id"], "file_name": "releve.pdf", "page": 1,
                              "excerpt": algo["source"]["excerpt"]}
    assert "INF101" in algo["source"]["excerpt"]
    assert algo["extracted"]["name"] == algo["name"] and algo["corrected_fields"] == []
    poo = next(s for s in listing["items"] if s["code"] == "INF201")
    assert poo["competencies"] == ["Concevoir des classes et des interfaces", "Utiliser l'héritage"]
    # Les pièces déjà lues ne sont pas relues (corrections préservées).
    again = extract(api, auth, rid)
    assert again["documents"] == [] and again["subjects_added"] == 0 and "Aucune pièce" in again["message"]
    details = db.scalars(select(AuditLog.details).where(AuditLog.action == "equivalence.extraction",
                                                        AuditLog.entity_id == rid)).one()
    assert details["subjects_added"] == 6 and "Algorithmique" not in json.dumps(details, ensure_ascii=False)


def test_extraction_with_missing_information(new_request, upload, api, auth):
    rid = new_request()["id"]
    upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)])
    extract(api, auth, rid)
    english = next(s for s in subjects(api, auth, rid)["items"] if s["name"] == "Anglais")
    assert english["grade"] is None and english["hours"] is None and english["description"] is None
    assert {"grade", "grade_scale", "hours", "description", "competencies"} <= set(english["missing_fields"])
    assert english["extracted"]["grade"] is None


def test_llm_fallback_through_api_sends_no_identity(new_request, upload, api, auth, llm):
    rid = new_request()["id"]
    upload(rid, [("programme.pdf", build_pdf(PROSE_BLOCKS), PDF_MIME)], "curriculum")
    llm.responses.append(json.dumps({"matieres": [{"name": "Réseaux informatiques", "code": "RES301",
                                                   "hours": 42, "credits": 4, "grade": 17}]}))
    run = extract(api, auth, rid)
    assert run["documents"][0]["extraction"]["method"] == "llm" and run["subjects_added"] == 1
    (network,) = subjects(api, auth, rid)["items"]
    assert network["grade"] is None and Decimal(network["hours"]) == 42  # note inventée écartée
    prompt = llm.calls[0][1].content
    assert "Amine" not in prompt and "Karim" not in prompt


def test_extraction_failure_is_reported_and_retryable(new_request, upload, api, auth, llm):
    rid = new_request()["id"]
    upload(rid, [("programme.pdf", build_pdf(PROSE_BLOCKS), PDF_MIME)], "curriculum")
    llm.fail = True
    run = extract(api, auth, rid)
    (document,) = run["documents"]
    assert document["extraction_status"] == "failed" and run["subjects_added"] == 0
    assert document["extraction"]["issues"][-1]["code"] == "llm_indisponible" and "relancer" in run["message"]
    r = api.post(f"{API}/{rid}/matieres/validation", headers=auth("amine.candidat"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_subjects"
    llm.fail = False  # service rétabli : la pièce en échec est relue
    llm.responses.append(json.dumps({"matieres": [{"name": "Compilation"}]}))
    run = extract(api, auth, rid)
    assert run["documents"][0]["extraction_status"] == "succeeded" and run["subjects_added"] == 1


def test_scanned_pdf_is_flagged_at_upload(new_request, upload, api, auth, llm):
    rid = new_request()["id"]
    r = upload(rid, [("scan.pdf", build_scanned_pdf(["Relevé FICTIF scanné"]), PDF_MIME)])
    assert r.status_code == 201
    document = r.json()[0]
    assert document["extraction_status"] == "unreadable"
    assert document["extraction"]["issues"][0]["code"] == "ocr_indisponible"
    assert extract(api, auth, rid)["documents"] == [] and llm.calls == []


def test_tampered_stored_file_fails_extraction(new_request, upload, api, auth, storage, db: Session):
    rid = new_request()["id"]
    doc = upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)]).json()[0]
    key = db.get(EquivalenceDocument, doc["id"]).storage_key
    (storage.root / key).write_bytes(b"%PDF-1.7 fichier remplace")
    run = extract(api, auth, rid)
    assert run["documents"][0]["extraction_status"] == "failed"
    assert run["documents"][0]["extraction"]["issues"][0]["code"] == "fichier_altere"
    assert api.get(f"{API}/{rid}/documents/{doc['id']}/fichier", headers=auth("amine.candidat")).status_code == 500


# ------------------------------------------------------------------------- corrections et validation
def test_correct_complete_add_remove_and_validate(new_request, upload, api, auth, db: Session):
    rid = new_request()["id"]
    headers = auth("amine.candidat")
    upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)])
    extract(api, auth, rid)
    r = api.post(f"{API}/{rid}/matieres/validation", headers=headers)
    assert r.status_code == 200
    items = {s["name"]: s for s in subjects(api, auth, rid)["items"]}

    # Correction d'une valeur fausse + complément d'une valeur manquante.
    algo = items["Algorithmique et programmation"]
    r = api.patch(f"{API}/{rid}/matieres/{algo['id']}", json={"grade": "15.00"}, headers=headers)
    assert r.status_code == 200 and r.json()["corrected_fields"] == ["grade"]
    english = items["Anglais"]
    r = api.patch(f"{API}/{rid}/matieres/{english['id']}",
                  json={"grade": 13, "grade_scale": 20, "hours": 21, "competencies": ["Rédiger un rapport"]},
                  headers=headers)
    body = r.json()
    assert r.status_code == 200 and body["corrected_fields"] == ["grade", "grade_scale", "hours", "competencies"]
    assert body["extracted"]["grade"] is None  # valeur d'origine conservée à part
    assert subjects(api, auth, rid)["subjects_validated_at"] is None  # correction : validation à refaire

    # Corrections invalides.
    assert api.patch(f"{API}/{rid}/matieres/{english['id']}", json={"grade": 25}, headers=headers).status_code == 422
    assert api.patch(f"{API}/{rid}/matieres/{english['id']}", json={"name": None}, headers=headers).status_code == 422
    assert api.patch(f"{API}/{rid}/matieres/{english['id']}", json={"note": 12}, headers=headers).status_code == 422

    # Matière oubliée, matière extraite par erreur.
    r = api.post(f"{API}/{rid}/matieres", json={"name": "Physique", "semester": "S1", "credits": 3}, headers=headers)
    assert r.status_code == 201 and r.json()["origin"] == "manual" and r.json()["extracted"] is None
    manual_id = r.json()["id"]
    analyse = items["Analyse 1"]
    assert api.delete(f"{API}/{rid}/matieres/{analyse['id']}", headers=headers).status_code == 204
    assert api.delete(f"{API}/{rid}/matieres/{analyse['id']}", headers=headers).status_code == 404
    current = subjects(api, auth, rid)["items"]
    assert "Analyse 1" not in {s["name"] for s in current} and len(current) == 4
    removed = subjects(api, auth, rid, inclure_ecartees="true")["items"]
    assert next(s for s in removed if s["id"] == analyse["id"])["removed"] is True

    # Validation finale.
    r = api.post(f"{API}/{rid}/matieres/validation", headers=headers)
    assert r.status_code == 200, r.text
    validation = r.json()
    assert validation["subjects_count"] == 4 and validation["subjects_validated_at"]
    assert any(i["id"] == manual_id and "grade" in i["missing_fields"] for i in validation["incomplete"])
    request = api.get(f"{API}/{rid}", headers=headers).json()
    assert request["subjects_count"] == 4 and request["subjects_validated_at"] == validation["subjects_validated_at"]

    # Traçabilité en base : valeurs d'origine, corrections, ligne écartée conservée, journal d'audit.
    stored = db.get(EquivalenceSubject, algo["id"])
    db.refresh(stored)
    assert stored.grade == Decimal("15.00") and stored.extracted_data["grade"] == "14.50"
    assert db.get(EquivalenceSubject, analyse["id"]).removed_at is not None
    actions = audit_actions(db, rid)
    for action in ("equivalence.subject_update", "equivalence.subject_add", "equivalence.subject_remove",
                   "equivalence.subjects_validate"):
        assert action in actions


def test_validation_requires_all_documents_read(new_request, upload, api, auth):
    rid = new_request()["id"]
    headers = auth("amine.candidat")
    api.post(f"{API}/{rid}/matieres", json={"name": "Physique"}, headers=headers)
    upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)])
    r = api.post(f"{API}/{rid}/matieres/validation", headers=headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "extraction_pending"


def test_original_extracted_data_is_frozen_in_database(new_request, upload, api, auth, db: Session):
    rid = new_request()["id"]
    upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)])
    extract(api, auth, rid)
    subject_id = subjects(api, auth, rid)["items"][0]["id"]
    with pytest.raises(DBAPIError, match="figees"), db.begin_nested():
        db.execute(text("UPDATE equivalence_subjects SET extracted_data = '{\"name\": \"x\"}' WHERE id = :id"),
                   {"id": subject_id})
    with pytest.raises(DBAPIError), db.begin_nested():
        db.execute(text("DELETE FROM equivalence_subjects WHERE id = :id"), {"id": subject_id})


def test_subject_table_privileges(owner_db: Session):
    grants = set(owner_db.execute(text(
        "SELECT grantee, privilege_type FROM information_schema.role_table_grants "
        "WHERE table_name = 'equivalence_subjects' AND grantee IN ('smartcampus_app', 'ai_readonly')")).all())
    assert {p for g, p in grants if g == "smartcampus_app"} == {"SELECT", "INSERT", "UPDATE"}
    assert not any(g == "ai_readonly" for g, _ in grants)


# ------------------------------------------------------------------------- persistance
def test_data_persists_across_application_restart(new_request, upload, api, auth, db: Session, storage):
    rid = new_request()["id"]
    upload(rid, [("releve.pdf", transcript_pdf(), PDF_MIME)])
    extract(api, auth, rid)
    subject_id = subjects(api, auth, rid)["items"][0]["id"]
    api.patch(f"{API}/{rid}/matieres/{subject_id}", json={"hours": 60}, headers=auth("amine.candidat"))
    api.post(f"{API}/{rid}/matieres/validation", headers=auth("amine.candidat"))

    restarted = create_app()  # nouvelle application : rien n'est gardé en mémoire
    restarted.dependency_overrides[get_db] = lambda: db
    restarted.dependency_overrides[get_equivalence_storage] = lambda: LocalDocumentStorage(storage.root)
    from fastapi.testclient import TestClient

    with TestClient(restarted) as fresh:
        headers = auth("amine.candidat")
        request = fresh.get(f"{API}/{rid}", headers=headers).json()
        assert request["documents_count"] == 1 and request["subjects_count"] == 4
        assert request["subjects_validated_at"] is not None
        listing = fresh.get(f"{API}/{rid}/matieres", headers=headers).json()
        first = next(s for s in listing["items"] if s["id"] == subject_id)
        assert Decimal(first["hours"]) == 60 and first["corrected_fields"] == ["hours"]
        document_id = fresh.get(f"{API}/{rid}/documents", headers=headers).json()[0]["id"]
        assert fresh.get(f"{API}/{rid}/documents/{document_id}/fichier", headers=headers).status_code == 200


def test_openapi_documents_equivalence_routes(api):
    paths = api.get("/openapi.json").json()["paths"]
    expected = {
        API: {"get", "post"}, f"{API}/{{request_id}}": {"get", "patch"},
        f"{API}/{{request_id}}/documents": {"get", "post"},
        f"{API}/{{request_id}}/documents/{{document_id}}": {"get"},
        f"{API}/{{request_id}}/documents/{{document_id}}/fichier": {"get"},
        f"{API}/{{request_id}}/extraction": {"post"},
        f"{API}/{{request_id}}/matieres": {"get", "post"},
        f"{API}/{{request_id}}/matieres/{{subject_id}}": {"patch", "delete"},
        f"{API}/{{request_id}}/matieres/validation": {"post"},
    }
    for path, methods in expected.items():
        assert methods <= set(paths[path]), path
        for method in methods:
            assert paths[path][method]["summary"]


# ------------------------------------------------------------------------- LLM réel (facultatif)
@pytest.mark.llm_live
@pytest.mark.skipif(os.environ.get("LLM_LIVE_TESTS") != "1", reason="LLM_LIVE_TESTS=1 requis (serveur LLM réel)")
def test_real_llm_extracts_prose_curriculum_without_inventing():
    from app.core.storage import DocumentFormat
    from app.llm.client import get_llm_client as real_client
    from app.models.applications import EquivalenceDocumentType
    from app.services.equivalence_extraction import read_document

    real_client.cache_clear()
    reading = read_document(build_pdf(PROSE_BLOCKS), DocumentFormat.pdf, EquivalenceDocumentType.curriculum,
                            llm=real_client(), names=["Karim", "Démo"])
    assert reading.method == "llm" and reading.status.value == "succeeded", reading.report()
    found = {s.values["name"]: s.values for s in reading.subjects}
    network = next(v for n, v in found.items() if "seaux" in n)
    assert network["grade"] is None and network["grade_scale"] is None  # aucune note dans le document
    assert network["hours"] in (None, Decimal("42")) and network["credits"] in (None, Decimal("4"))
