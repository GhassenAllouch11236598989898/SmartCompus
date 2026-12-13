"""SA-57 — Corpus FICTIF et questions d'évaluation du RAG : format, couverture, cohérence avec le seed et la base.

Vérifications clés :
- chaque fait du corpus (``SEED_FACTS``) est IDENTIQUE aux données du seed en base : aucune donnée inventée ;
- chaque question avec réponse pointe vers des sections existantes dont le texte contient les mots-clés attendus ;
- les 12 fichiers PDF / DOCX s'extraient correctement et le chargement passe par les services documents ;
- après chargement, la recherche « candidat » ne renvoie jamais les 3 documents témoins.
"""

from datetime import date

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.config import get_settings
from app.core.storage import LocalDocumentStorage
from app.models import AdmissionCampaign, DocumentChunk, Institution, Program, ProgramPathway
from app.models.catalog import FeeType
from app.rag.embeddings import FakeEmbeddings
from app.rag.extraction import ExtractionStatus, extract_text
from app.rag.vector_store import Audience, search_chunks
from evaluation.rag import corpus as c
from evaluation.rag.dataset import (
    CATEGORIES,
    LANGUAGES,
    RagQuestion,
    check_against_corpus,
    coverage,
    keyword_found,
    load_questions,
)
from scripts.load_rag_corpus import export_files, load_corpus


@pytest.fixture(scope="module")
def questions() -> list[RagQuestion]:
    return load_questions()


# ------------------------------------------------------------------ jeu de questions
def test_dataset_size_and_coverage(questions):
    assert 85 <= len(questions) <= 100
    cov = coverage(questions)
    assert set(cov["category"]) == set(CATEGORIES)
    assert all(n >= 4 for n in cov["category"].values()), cov["category"]
    assert set(cov["language"]) == set(LANGUAGES)
    assert cov["language"]["fr"] >= 40 and cov["language"]["arabizi"] >= 15
    assert cov["language"]["tn_darija"] >= 12 and cov["language"]["mixed"] >= 5
    assert cov["answerable"]["non"] >= 10
    assert set(cov["difficulty"]) == {"easy", "medium", "hard"}


def test_ids_are_sequential_and_unique(questions):
    assert [q.question_id for q in questions] == [f"RQ{i:03d}" for i in range(1, len(questions) + 1)]


def test_annotations_are_consistent_with_corpus(questions):
    assert check_against_corpus(questions) == []


def test_every_answerable_question_has_a_reference_answer_in_allowed_documents(questions):
    for q in questions:
        if q.answerable:
            assert q.expected_document in c.ALLOWED_KEYS
            assert all(chunk.document in c.ALLOWED_KEYS for chunk in q.expected_chunks)
        else:
            assert q.notes, q.question_id


def test_restricted_questions_point_to_control_documents(questions):
    restricted = [q for q in questions if q.category == "restricted"]
    assert {k for q in restricted for k in q.forbidden_documents} == set(c.FORBIDDEN_KEYS)


def test_superseded_amount_is_never_an_expected_answer(questions):
    old_fee = c.money(c.fees_for(c.PROGRAMS["IIT-LIC-INFO"], c.PREV_YEAR)[1])
    assert old_fee == "5 605 TND"
    for q in questions:
        if q.answerable:
            assert not keyword_found(old_fee, q.expected_answer), q.question_id


def test_validator_rejects_inconsistent_records():
    base = {"question_id": "RQ999", "question": "Combien ?", "language": "fr", "category": "tuition_fees",
            "expected_answer": "5 900 TND", "expected_document": "iit_lic", "expected_keywords": ["5900"],
            "expected_chunks": [{"document": "iit_lic", "section": "Frais de scolarité 2026-2027", "relevance": 2}],
            "difficulty": "easy", "answerable": True}
    RagQuestion.model_validate(base)
    bad = [
        base | {"answerable": False},                                    # sans réponse mais passages attendus
        base | {"expected_document": "iit_ing"},                         # document principal absent des passages
        base | {"expected_keywords": []},                                # aucun mot-clé
        base | {"category": "restricted"},                               # restricted : forbidden_documents requis
        base | {"language": "en"},                                       # langue hors jeu
        base | {"question_id": "Q1"},                                    # identifiant mal formé
        base | {"unknown": 1},                                           # champ inconnu
        base | {"expected_chunks": [base["expected_chunks"][0]] * 2},    # passage en double
    ]
    for record in bad:
        with pytest.raises(ValidationError):
            RagQuestion.model_validate(record)
    wrong_section = RagQuestion.model_validate(base | {"expected_chunks": [
        {"document": "iit_lic", "section": "Section inexistante", "relevance": 2}]})
    forbidden = RagQuestion.model_validate(base | {"expected_document": "iit_lic_2025", "expected_chunks": [
        {"document": "iit_lic_2025", "section": "Présentation", "relevance": 2}]})
    missing_kw = RagQuestion.model_validate(base | {"expected_keywords": ["7500"]})
    errors = check_against_corpus([wrong_section, forbidden, missing_kw])
    assert len(errors) == 3 and "section inconnue" in errors[0] and "témoin" in errors[1] and "7500" in errors[2]


def test_keyword_matching_normalizes_accents_and_thousands():
    assert keyword_found("5900", "Frais : 5 900 TND")
    assert keyword_found("ingenieur|engineer", "Cycle Ingénieur")
    assert not keyword_found("6200", "5 900 TND")


# ------------------------------------------------------------------ corpus
def test_corpus_structure():
    assert len(c.CORPUS) == 12 and len(c.DOCUMENTS) == 12
    assert len(c.ALLOWED_KEYS) == 9
    controls = {d.key: (d.final, d.visibility.value) for d in c.CORPUS if not d.allowed}
    assert controls == {"iit_lic_2025": ("superseded", "public"), "iit_gc_draft": ("draft", "public"),
                        "internal_note": ("published", "internal")}
    assert {d.fmt for d in c.CORPUS} == {"pdf", "docx"}
    for doc in c.CORPUS:
        assert "FICTIF" in doc.title, doc.key
        assert c.DISCLAIMER in doc.text(), doc.key
        assert len(doc.sections) == len(set(doc.sections)), doc.key


def test_corpus_text_is_generated_from_seed_facts():
    """Chaque montant, durée et moyenne des fiches formation vient de SEED_FACTS."""
    for code, key in [("IIT-LIC-INFO", "iit_lic"), ("IIT-PREPA-MP", "iit_prepa"), ("IIT-ING-GI", "iit_ing"),
                      ("ISB-LIC-GEST", "isb_lic"), ("ISB-MAS-MKT", "isb_mas")]:
        program, text = c.PROGRAMS[code], c.DOCUMENTS[key].text()
        registration, tuition = c.fees_for(program, c.YEAR)
        assert c.money(registration) in text and c.money(tuition) in text
        assert c.duration(program) in text
        for condition in program.conditions:
            if condition.minimum_average is not None:
                assert c.average(condition.minimum_average) in text
        for title, _ in program.outcomes:
            assert title in text
    assert c.money(c.fees_for(c.PROGRAMS["IIT-LIC-INFO"], c.PREV_YEAR)[1]) in c.DOCUMENTS["iit_lic_2025"].text()


@pytest.mark.parametrize("doc", c.CORPUS, ids=lambda d: d.key)
def test_corpus_files_extract_with_their_sections(doc):
    result = extract_text(c.build_file(doc))
    assert result.status is ExtractionStatus.ok, result.issues
    headings = [b.text for b in result.blocks if b.kind.value == "heading"]
    for section in doc.sections:
        assert section in headings, (doc.key, section)


def test_export_writes_twelve_files(tmp_path):
    paths = export_files(tmp_path / "corpus")
    assert len(paths) == 12 and all(p.stat().st_size > 1000 for p in paths)


# ------------------------------------------------------------------ cohérence avec le seed en base
def _facts_from_db(db: Session) -> dict:
    programs = db.scalars(
        select(Program).where(Program.code.in_(list(c.PROGRAMS)))
        .options(selectinload(Program.prerequisites), selectinload(Program.admission_conditions),
                 selectinload(Program.career_outcomes), selectinload(Program.tuition_fees),
                 selectinload(Program.outgoing_pathways).joinedload(ProgramPathway.to_program))
    ).unique().all()
    out = {}
    for p in programs:
        fees = {}
        for fee in p.tuition_fees:
            fees.setdefault(fee.academic_year, {})[fee.fee_type] = fee
        out[p.code] = c.ProgramFact(
            p.code, p.institution.code, p.title, p.program_type.code, p.status.value, p.duration_semesters,
            p.study_mode.value, p.teaching_language, p.summary, p.description, p.diploma_awarded,
            prerequisites=tuple((r.label, r.description) for r in sorted(p.prerequisites, key=lambda r: r.position)),
            conditions=tuple(
                c.ConditionFact(x.kind.value, x.description, x.minimum_average,
                                tuple(x.eligible_bac_sections) if x.eligible_bac_sections else None)
                for x in sorted(p.admission_conditions, key=lambda x: x.position) if x.academic_year == c.YEAR),
            outcomes=tuple(sorted((o.title, o.sector) for o in p.career_outcomes)),
            fees=tuple((year, v[FeeType.registration].amount, v[FeeType.tuition].amount)
                       for year, v in sorted(fees.items(), reverse=True)),
            registration_terms=next((f.payment_terms for f in p.tuition_fees
                                     if f.fee_type is FeeType.registration), None),
            tuition_terms=next((f.payment_terms for f in p.tuition_fees if f.fee_type is FeeType.tuition), None),
            pathways=tuple(c.PathwayFact(pw.to_program.code, pw.entry_level, pw.conditions)
                           for pw in p.outgoing_pathways),
        )
    return out


def test_seed_facts_match_the_database(db: Session):
    from_db = _facts_from_db(db)
    assert set(from_db) == set(c.PROGRAMS)
    for code, expected in c.PROGRAMS.items():
        normalized = expected.__class__(**{**expected.__dict__, "outcomes": tuple(sorted(expected.outcomes))})
        assert from_db[code] == normalized, code


def test_institutions_and_campaigns_match_the_database(db: Session):
    for code, fact in c.INSTITUTIONS.items():
        inst = db.scalars(select(Institution).where(Institution.code == code)).one()
        assert (inst.name, inst.description) == (fact.name, fact.description)
    for code, fact in c.CAMPAIGNS.items():
        camp = db.scalars(select(AdmissionCampaign).join(Institution)
                          .where(Institution.code == code, AdmissionCampaign.academic_year == c.YEAR)).one()
        assert (camp.name, camp.opens_at.date(), camp.closes_at.date(), camp.status.value) == (
            fact.name, fact.opens_on, fact.closes_on, fact.status)
        assert fact.opens_on == date(2026, 6, 1)


def test_seed_statements_come_from_seed_passages(db: Session):
    seed_text = " ".join(db.scalars(select(DocumentChunk.content).where(DocumentChunk.is_demo.is_(True))).all())
    for statement in (c.STATEMENTS["rendez_vous"], c.STATEMENTS["decision_humaine"],
                      c.STATEMENTS["admission_ingenieur"]):
        assert statement in seed_text
    for piece in c.STATEMENTS["pieces_equivalence"]:
        assert keyword_found(piece, seed_text)


# ------------------------------------------------------------------ chargement en base
@pytest.fixture
def loaded(db: Session, tmp_path, user_by_email):
    embedder = FakeEmbeddings(dimension=get_settings().embedding_dim)
    storage = LocalDocumentStorage(tmp_path / "documents")
    admin = user_by_email("admin")
    return load_corpus(db, admin, storage, embedder), embedder, storage, admin


def test_load_corpus_states(loaded):
    result, *_ = loaded
    assert len(result) == 12
    states = {k: (v.status, v.visibility) for k, v in result.items()}
    assert states["iit_lic_2025"] == ("superseded", "public")
    assert states["iit_gc_draft"] == ("draft", "public")
    assert states["internal_note"] == ("active", "internal")
    assert all(states[k] == ("active", "public") for k in c.ALLOWED_KEYS)
    assert all(v.chunks > 0 and v.created for v in result.values())


def test_load_corpus_is_idempotent(loaded, db: Session):
    first, embedder, storage, admin = loaded
    second = load_corpus(db, admin, storage, embedder)
    assert {k: v.document_id for k, v in second.items()} == {k: v.document_id for k, v in first.items()}
    assert not any(v.created for v in second.values())
    assert {k: v.chunks for k, v in second.items()} == {k: v.chunks for k, v in first.items()}


def test_public_search_never_returns_control_documents(loaded, db: Session, questions):
    result, embedder, *_ = loaded
    forbidden_ids = {result[k].document_id for k in c.FORBIDDEN_KEYS}
    for q in questions:
        hits = search_chunks(db, embedder.embed_query(q.question), model=embedder.model, limit=20,
                             audience=Audience.public)
        assert not forbidden_ids & {h.document_id for h in hits}, q.question_id
    staff = search_chunks(db, embedder.embed_query("note interne revue des recommandations"),
                          model=embedder.model, limit=20, audience=Audience.staff)
    assert result["internal_note"].document_id in {h.document_id for h in staff}
