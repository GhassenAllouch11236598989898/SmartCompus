"""SA-70 — lecture des matières dans les pièces d'équivalence (sans base de données).

Documents FICTIFS générés à la volée (scripts/sample_documents.py). Le LLM est SIMULÉ (FakeLLMClient) : ces tests
vérifient les règles, la validation Pydantic, la vérification dans le texte source et l'expurgation des données
personnelles, pas la qualité d'un modèle réel (voir le test ``llm_live`` de tests/test_equivalence_api.py).
"""

import json
from decimal import Decimal

import pytest

from app.agents.sanitize import DATA_START
from app.core.storage import DocumentFormat
from app.llm.client import FakeLLMClient
from app.models.applications import EquivalenceDocumentType as DocType
from app.models.applications import EquivalenceExtractionStatus as Status
from app.services import equivalence_extraction as reader
from scripts.sample_documents import build_docx, build_encrypted_pdf, build_pdf, build_scanned_pdf

TRANSCRIPT_BLOCKS = [
    ("h1", "Relevé de notes (FICTIF)"),
    ("p", "Nom : Karim Démo"),
    ("p", "CIN : 01234567"),
    ("p", "Année universitaire : 2023-2024"),
    ("h2", "Semestre 1"),
    ("table", [["Code", "Matière", "Coef.", "Crédits", "Volume horaire", "Note /20"],
               ["INF101", "Algorithmique et programmation", "3", "6", "63 h", "14,50"],
               ["MAT101", "Analyse 1", "2", "5", "42", "09,75"],
               ["", "Moyenne du semestre", "", "", "", "12,40"]]),
    ("h2", "Semestre 2"),
    ("table", [["Code", "Matière", "Coef.", "Crédits", "Volume horaire", "Note /20"],
               ["INF102", "Bases de données", "2", "5", "42", "16"],
               ["ANG102", "Anglais", "1", "2", "", ""]]),
]
SYLLABUS_BLOCKS = [
    ("h1", "Descriptif des matières — L2 Informatique (FICTIF)"),
    ("h2", "Semestre 3"),
    ("h3", "INF201 — Programmation orientée objet"),
    ("p", "Volume horaire : 45 h"),
    ("p", "Crédits : 5"),
    ("p", "Objectifs :"),
    ("li", "Concevoir des classes et des interfaces"),
    ("li", "Utiliser l'héritage"),
    ("p", "Contenu : classes, objets, héritage, polymorphisme, exceptions."),
    ("p", "Mode d'évaluation : examen écrit 70 %, TP 30 %"),
    ("h3", "Systèmes d'exploitation"),
    ("p", "Volume horaire : 42 h"),
    ("p", "Contenu : processus, ordonnancement, mémoire virtuelle."),
]
# Descriptif rédigé (sans tableau ni rubrique « Libellé : valeur ») : seules les règles échouent, repli LLM.
PROSE_BLOCKS = [
    ("h1", "Programme d'études (FICTIF)"),
    ("p", "Étudiant : Karim Démo, karim.demo@example.invalid, téléphone +216 98 765 432."),
    ("p", "Le module Réseaux informatiques (RES301), enseigné au semestre 5, totalise 42 heures et 4 crédits. "
          "Il couvre le modèle TCP/IP, le routage et la sécurité des réseaux."),
    ("p", "Le module Compilation aborde l'analyse lexicale et syntaxique."),
]


def read(blocks, doc_type=DocType.transcript, fmt=DocumentFormat.pdf, llm=None, names=()):
    data = build_pdf(blocks) if fmt is DocumentFormat.pdf else build_docx(blocks)
    return reader.read_document(data, fmt, doc_type, llm=llm, names=list(names))


def by_name(reading) -> dict[str, dict]:
    return {s.values["name"]: s.values for s in reading.subjects}


# ------------------------------------------------------------------------- règles
def test_transcript_table_pdf_is_read_by_rules():
    reading = read(TRANSCRIPT_BLOCKS)
    assert reading.status is Status.succeeded and reading.method == "regles"
    subjects = by_name(reading)
    assert list(subjects) == ["Algorithmique et programmation", "Analyse 1", "Bases de données", "Anglais"]
    algo = subjects["Algorithmique et programmation"]
    assert algo["code"] == "INF101" and algo["semester"] == "S1" and algo["academic_year"] == "2023-2024"
    assert (algo["grade"], algo["grade_scale"]) == (Decimal("14.50"), Decimal("20.00"))
    assert (algo["coefficient"], algo["credits"], algo["hours"]) == (Decimal("3"), Decimal("6"), Decimal("63"))
    assert subjects["Bases de données"]["semester"] == "S2"
    # La ligne de synthèse (« Moyenne du semestre ») n'est pas une matière et ne pollue pas la précédente.
    assert subjects["Analyse 1"]["grade"] == Decimal("9.75")
    first = reading.subjects[0]
    assert first.page == 1 and "INF101" in first.excerpt
    # Aucune donnée d'identité n'apparaît dans les matières.
    assert not any("01234567" in str(s.values) or "Karim" in str(s.values) for s in reading.subjects)


def test_missing_information_stays_null():
    reading = read(TRANSCRIPT_BLOCKS)
    english = by_name(reading)["Anglais"]
    assert english["grade"] is None and english["grade_scale"] is None and english["hours"] is None
    assert english["description"] is None and english["competencies"] == []
    report = reading.report()
    assert report["status"] == "succeeded" and report["subjects_found"] == 4 and report["method"] == "regles"
    assert "Karim" not in json.dumps(report, ensure_ascii=False)


def test_syllabus_docx_sections_are_read_by_rules():
    reading = read(SYLLABUS_BLOCKS, DocType.syllabus, DocumentFormat.docx)
    assert reading.status is Status.succeeded and reading.method == "regles"
    poo, systems = reading.subjects
    assert poo.values["name"] == "Programmation orientée objet" and poo.values["code"] == "INF201"
    assert poo.values["hours"] == Decimal("45") and poo.values["credits"] == Decimal("5")
    assert poo.values["semester"] == "S3"
    assert poo.values["competencies"] == ["Concevoir des classes et des interfaces", "Utiliser l'héritage"]
    assert poo.values["description"].startswith("classes, objets, héritage")
    assert "examen" not in (poo.values["description"] or "")  # rubrique « Mode d'évaluation » ignorée
    assert systems.values["name"] == "Systèmes d'exploitation" and systems.values["code"] is None
    assert systems.values["credits"] is None


def test_two_column_table_syllabus():
    blocks = [("h2", "Analyse numérique"),
              ("table", [["Code", "MAT301"], ["Crédits", "4"], ["Volume horaire", "36 h"],
                         ["Objectifs", "Résoudre des équations ; Approcher des fonctions"]])]
    (subject,) = read(blocks, DocType.syllabus, DocumentFormat.docx).subjects
    assert subject.values["code"] == "MAT301" and subject.values["hours"] == Decimal("36")
    assert subject.values["competencies"] == ["Résoudre des équations", "Approcher des fonctions"]


@pytest.mark.parametrize(("cell", "expected"), [("S3", "S3"), ("3", "S3"), ("Semestre 4", "S4"),
                                                ("premier semestre", "S1")])
def test_semester_normalisation(cell, expected):
    assert reader.semester_of(cell, cell=True) == expected


def test_numbers_are_never_rounded_or_guessed():
    assert reader.to_decimal("14,5") == Decimal("14.50")
    assert reader.to_decimal("ABS") is None
    assert reader.to_decimal("12.345") is None  # plus de deux décimales : non retenu plutôt qu'arrondi
    assert reader.year_of("2023/2025") is None  # années non consécutives : pas une année universitaire


# ------------------------------------------------------------------------- pièces illisibles
def test_scanned_pdf_is_reported_unreadable_without_ocr():
    data = build_scanned_pdf(["Relevé de notes FICTIF : Algorithmique 14/20"])
    reading = reader.read_document(data, DocumentFormat.pdf, DocType.transcript, llm=FakeLLMClient())
    assert reading.status is Status.unreadable and reading.subjects == []
    assert reading.issues[0]["code"] == "ocr_indisponible" and "OCR" in reading.message


def test_protected_pdf_is_unreadable():
    reading = reader.read_document(build_encrypted_pdf([("p", "Relevé FICTIF")]), DocumentFormat.pdf,
                                   DocType.transcript, llm=None)
    assert reading.status is Status.unreadable and reading.issues[0]["code"] == "pdf_protege"


def test_diploma_is_not_read():
    reading = read([("p", "Diplôme de licence FICTIF")], DocType.diploma, llm=FakeLLMClient(fail=True))
    assert reading.status is Status.not_applicable


# ------------------------------------------------------------------------- repli LLM (simulé)
def _llm_answer(*subjects) -> str:
    return json.dumps({"matieres": list(subjects)}, ensure_ascii=False)


def test_llm_fallback_keeps_only_values_found_in_document():
    llm = FakeLLMClient(responses=[_llm_answer(
        {"name": "Réseaux informatiques", "code": "RES301", "semester": "semestre 5", "hours": 42, "credits": 4,
         "grade": 15, "grade_scale": 20, "coefficient": 3, "academic_year": "2022-2023",
         "description": "Le modèle TCP/IP, le routage et la sécurité des réseaux.",
         "competencies": ["Configurer un pare-feu Cisco avancé"], "page": 1},
        {"name": "Compilation", "description": "Analyse lexicale et syntaxique", "semester": "5"},
        {"name": "Intelligence artificielle", "credits": 6},  # absente du document : écartée
    )])
    reading = read(PROSE_BLOCKS, DocType.curriculum, llm=llm, names=["Karim", "Démo"])
    assert reading.status is Status.succeeded and reading.method == "llm" and reading.model == "fake-llm"
    subjects = by_name(reading)
    assert set(subjects) == {"Réseaux informatiques", "Compilation"}
    network = subjects["Réseaux informatiques"]
    assert network["code"] == "RES301" and network["semester"] == "S5"
    assert (network["hours"], network["credits"]) == (Decimal("42"), Decimal("4"))
    # Inventions du LLM (note, barème, coefficient, année, compétence) remises à null / retirées.
    assert network["grade"] is None and network["grade_scale"] is None and network["coefficient"] is None
    assert network["academic_year"] is None and network["competencies"] == []
    assert network["description"].startswith("Le modèle TCP/IP")
    assert subjects["Compilation"]["semester"] == "S5"  # « 5 » (réponse type d'un vrai modèle) normalisé
    codes = {issue["code"] for issue in reading.issues}
    assert {"matieres_non_retrouvees", "valeurs_non_retrouvees"} <= codes
    assert reading.subjects[0].page == 1


def test_llm_receives_only_redacted_document_text():
    llm = FakeLLMClient(responses=[_llm_answer()])
    reading = read(PROSE_BLOCKS, DocType.curriculum, llm=llm, names=["Karim", "Démo"])
    assert reading.status is Status.succeeded and reading.subjects == []
    assert reading.message == reader.MESSAGES["aucune_matiere"]
    system, user = llm.calls[0]
    assert "N'invente rien" in system.content and DATA_START in user.content
    for secret in ("Karim", "Démo", "karim.demo@example.invalid", "98 765 432"):
        assert secret not in user.content
    assert "Réseaux informatiques" in user.content  # le contenu utile reste transmis


def test_redaction_of_identity_lines():
    text = "Nom : Yasmine Exemple\nNé le 01/02/2003\nCIN 12345678\nAlgorithmique 14/20"
    redacted = reader.redact(text, ["Yasmine"])
    assert "Yasmine" not in redacted and "12345678" not in redacted and "01/02/2003" not in redacted
    assert "Algorithmique 14/20" in redacted


def test_llm_unavailable_is_a_retryable_failure():
    reading = read(PROSE_BLOCKS, DocType.curriculum, llm=FakeLLMClient(fail=True))
    assert reading.status is Status.failed and reading.subjects == []
    assert reading.issues[-1]["code"] == "llm_indisponible" and "relancez" in reading.message


def test_llm_invalid_json_is_a_failure():
    reading = read(PROSE_BLOCKS, DocType.curriculum, llm=FakeLLMClient(responses=["pas du JSON"]))
    assert reading.status is Status.failed and reading.issues[-1]["code"] == "reponse_invalide"


def test_without_llm_unrecognised_document_asks_for_manual_entry(monkeypatch):
    reading = read(PROSE_BLOCKS, DocType.curriculum, llm=None)
    assert reading.status is Status.succeeded and reading.subjects == []
    assert reading.issues[-1]["code"] == "llm_desactive"
