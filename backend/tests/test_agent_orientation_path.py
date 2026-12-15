"""SA-66 — Parcours d'orientation personnalisé : collecte progressive du profil, comparaison aux prérequis officiels,
classement explicable (compatible / potentiellement compatible / incompatible) et continuité de la conversation.

Base PostgreSQL réelle (seed DEMO, transaction annulée) ; LLM et embeddings factices (aucun réseau). Le LLM factice
recopie les faits vérifiés : la réponse ne contient que ce que le backend a calculé à partir du catalogue.
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.orientation import evaluate_programs, missing_fields, profile_ready, score_program
from app.agents.profiling import answer_updates, is_declined
from app.agents.service import AGENT_MEMORY_KEY, run_agent
from app.llm.client import FakeLLMClient
from app.llm.memory import domain_value, extract_profile, parse_diploma
from app.models import Program, Recommendation
from app.rag.embeddings import FakeEmbeddings
from app.services.sessions import create_guest_session


def echo_facts(messages) -> str:
    return "FAITS:" + messages[-1].content.split("FAITS VÉRIFIÉS :", 1)[-1]


@pytest.fixture
def conversation(db: Session):
    return create_guest_session(db)[1]


def ask(db, conversation, message):
    return run_agent(db, FakeLLMClient(responder=echo_facts), FakeEmbeddings(), conversation, message).state


def tools(state):
    return [c["tool"] for c in state["tool_calls"]]


def recs(state):
    return {r["code"]: r["status"] for r in state.get("recommendations") or []}


def profile(conversation):
    return conversation.memory["profil"]


def agent_memory(conversation):
    return conversation.memory[AGENT_MEMORY_KEY]


def saved(db, conversation):
    return db.scalars(select(Recommendation).where(Recommendation.conversation_id == conversation.id)).all()


# ------------------------------------------------------------------ extraction du profil
@pytest.mark.parametrize(("message", "expected"), [
    ("J'ai une licence en informatique", {"diplome": "licence en informatique"}),
    ("j'ai un bac maths", {"diplome": "baccalauréat en mathématiques", "niveau": "bachelier",
                           "section_bac": "mathématiques"}),
    ("3andi licence gestion", {"diplome": "licence en gestion"}),
    ("عندي باك رياضيات", {"section_bac": "mathématiques", "niveau": "bachelier"}),
])
def test_diploma_is_extracted_from_a_sentence(message, expected):
    assert expected.items() <= extract_profile(message).items()


def test_bare_answer_and_domain_values():
    assert parse_diploma("Une licence en informatique.", bare=True)["niveau"] == "bac+3"
    assert parse_diploma("Une licence en informatique.") == {}  # sans verbe : seulement en réponse à la question
    assert domain_value("L'intelligence artificielle.")["domaine"] == "intelligence artificielle"
    assert domain_value("الإعلامية")["domaine"] == "informatique"
    assert "interets" not in domain_value("j'ai eu 15 de moyenne")  # « j'ai » n'est pas « AI »
    assert extract_profile("je veux faire de l'informatique")["domaine"] == "informatique"
    assert extract_profile("Je souhaite poursuivre mes études à l'IIT.")["preferences"] == ["établissement : IIT"]


def test_answers_to_the_asked_question():
    assert answer_updates("domaine", "marketing")["domaine"] == "marketing"
    assert answer_updates("moyenne", "13,5") == {"moyenne": "13.5"}
    assert answer_updates("moyenne", "25") == {}  # hors barème : pas une moyenne
    assert answer_updates("objectif", "Devenir ingénieur en IA")["objectif"]
    assert answer_updates("domaine", "quels sont les frais de la licence ?") == {}  # une question, pas une réponse
    assert is_declined("je ne sais pas encore") and is_declined("ma na3rafch") and not is_declined("marketing")


def test_questions_follow_the_profile_and_are_never_repeated():
    assert missing_fields({}) == ["diplome", "domaine", "moyenne", "objectif"]
    assert missing_fields({"diplome": "licence en informatique", "niveau": "bac+3"})[0] == "domaine"
    assert missing_fields({"diplome": "licence (en cours)"})[0] == "niveau"  # en quelle année ?
    assert missing_fields({"niveau": "terminale"})[:2] == ["domaine", "section_bac"]
    assert "domaine" not in missing_fields({}, skipped=["domaine"])
    assert not profile_ready({"niveau": "bac+3"}) and profile_ready({"niveau": "bac+3"}, ["domaine"])
    assert profile_ready({"niveau": "bachelier", "domaine": "informatique"})


# ------------------------------------------------------------------ comparaison aux prérequis
def test_categories_distinguish_met_unknown_and_unmet_conditions(db, program_id):
    by_code = {m.code: m for m in evaluate_programs(db, {"niveau": "bachelier", "section_bac": "mathématiques",
                                                         "domaine": "informatique", "interets": ["informatique"]})}
    assert by_code["IIT-LIC-INFO"].status == "potentiel"  # moyenne inconnue : jamais réputée suffisante
    assert any("moyenne" in u for u in by_code["IIT-LIC-INFO"].unknown)
    assert by_code["IIT-ING-GI"].status == "incompatible"  # bac+2 requis
    assert by_code["IIT-ING-GI"].unmet and by_code["IIT-ING-GI"].score < by_code["IIT-LIC-INFO"].score
    assert "IIT-ING-GC" not in by_code  # brouillon jamais proposé
    full = {m.code: m for m in evaluate_programs(db, {"niveau": "bachelier", "section_bac": "mathématiques",
                                                      "moyenne": "15", "domaine": "informatique",
                                                      "interets": ["informatique"]})}
    assert full["IIT-LIC-INFO"].status == "compatible" and full["IIT-LIC-INFO"].satisfied
    assert full["IIT-LIC-INFO"].outcomes  # débouchés issus du catalogue officiel
    order = [m.code for m in evaluate_programs(db, {"niveau": "bachelier", "moyenne": "15",
                                                    "section_bac": "mathématiques", "interets": ["informatique"]})]
    assert order == [m.code for m in evaluate_programs(db, {"niveau": "bachelier", "moyenne": "15",
                                                            "section_bac": "mathématiques",
                                                            "interets": ["informatique"]})]  # reproductible


def test_missing_catalogue_conditions_are_never_assumed(db, program_id):
    model = db.get(Program, program_id("IIT-LIC-INFO"))
    program = Program(institution_id=model.institution_id, program_type_id=model.program_type_id,
                      code="IIT-LIC-ROBO", title="Licence en Robotique (TEST)", summary="Robotique.",
                      duration_semesters=6, status="published", published_at=datetime.now(UTC),
                      source_document_id=model.source_document_id, is_demo=True)
    db.add(program)
    db.flush()
    db.refresh(program)
    match = score_program(program, {"niveau": "bachelier", "moyenne": "15", "section_bac": "mathématiques"})
    assert match.status == "potentiel"
    assert any("non publiées" in u for u in match.unknown)


# ------------------------------------------------------------------ scénarios conversationnels
def test_complete_profile_in_the_first_message(db, conversation):
    state = ask(db, conversation, "J'ai un bac maths avec 15 de moyenne, je veux me spécialiser en informatique, "
                                  "quelle formation me convient ?")
    assert "recommend_formations" in tools(state)
    assert recs(state) == {"IIT-LIC-INFO": "compatible", "IIT-PREPA-MP": "compatible"}  # plusieurs compatibles
    answer = state["answer"]
    for part in ("pourquoi", "conditions remplies", "débouchés (catalogue officiel)", "ne garantissent pas"):
        assert part in answer
    assert all(r.review_status.value == "pending" for r in saved(db, conversation))  # validation humaine
    assert agent_memory(conversation)["asked_field"] == "objectif"  # seule information encore utile


def test_progressive_profile_from_the_ticket_example(db, conversation):
    first = ask(db, conversation, "Je souhaite poursuivre mes études à l'IIT.")
    assert "recommend_formations" not in tools(first) and "diplôme" in first["next_question"]
    second = ask(db, conversation, "Une licence en informatique.")
    assert profile(conversation)["diplome"] == "licence en informatique"
    assert "domaine" in second["next_question"] and "recommend_formations" not in tools(second)
    third = ask(db, conversation, "L'intelligence artificielle.")
    assert recs(third) == {"IIT-ING-GI": "potentiel"}  # moyenne non communiquée : à confirmer
    assert "à l'IIT, l'établissement souhaité" in third["answer"]
    assert "diplôme" not in third["next_question"]  # jamais redemandé
    fourth = ask(db, conversation, "13,5")
    assert recs(fourth) == {"IIT-ING-GI": "compatible"}
    fifth = ask(db, conversation, "Devenir ingénieur en IA")
    assert "recommend_formations" in tools(fifth) and profile(conversation)["objectif"]
    assert "débouchés en lien avec votre objectif" in fifth["answer"]


def test_changing_the_domain_updates_recommendations(db, conversation):
    ask(db, conversation, "J'ai un bac maths avec 15 de moyenne, je veux me spécialiser en informatique, "
                          "quelle formation me convient ?")
    state = ask(db, conversation, "Finalement je préfère la gestion")
    assert profile(conversation)["domaine"] == "gestion"
    assert profile(conversation)["interets"] == ["gestion"]  # l'ancien domaine ne pèse plus
    assert recs(state) == {"ISB-LIC-GEST": "compatible"}


def test_unmet_mandatory_conditions_give_no_recommendation(db, conversation):
    state = ask(db, conversation, "J'ai un bac maths avec 8 de moyenne et je veux me spécialiser en informatique, "
                                  "quelle formation me convient ?")
    call = next(c for c in state["tool_calls"] if c["tool"] == "recommend_formations")
    assert call["status"] == "not_found" and not recs(state)
    assert "conditions non remplies : moyenne minimale 10.00/20 (votre moyenne : 8/20)" in state["answer"]
    assert not saved(db, conversation)


def test_no_formation_in_the_requested_domain(db, conversation):
    state = ask(db, conversation, "J'ai un bac lettres, je veux me spécialiser en médecine, "
                                  "quelle formation me convient ?")
    assert "ne correspond directement au domaine souhaité (medecine)" in state["answer"]
    assert set(recs(state)) <= {"ISB-LIC-GEST"}  # seulement des formations réellement accessibles


def test_declined_question_is_skipped_and_flow_continues(db, conversation):
    ask(db, conversation, "Quelle formation me convient ?")
    ask(db, conversation, "Je suis en terminale")
    state = ask(db, conversation, "je ne sais pas encore")
    assert state["intent"] == "orientation"
    assert agent_memory(conversation)["skipped_fields"] == ["domaine"]
    assert "recommend_formations" in tools(state)  # niveau connu, domaine refusé : on propose quand même
    assert "section" in state["next_question"]
    state = ask(db, conversation, "mathématiques")
    assert profile(conversation)["section_bac"] == "mathématiques" and "domaine" not in state["missing_fields"]


def test_arabizi_path(db, conversation):
    first = ask(db, conversation, "nheb nkammel 9raya")
    assert first["intent"] == "orientation" and first["next_question"].startswith("Chnowa el diplôme")
    ask(db, conversation, "3andi licence gestion")
    state = ask(db, conversation, "marketing")
    assert recs(state) == {"ISB-MAS-MKT": "potentiel", "ISB-LIC-GEST": "potentiel"}
    assert list(recs(state))[0] == "ISB-MAS-MKT"  # niveau adapté avant la formation post-bac


def test_tunisian_arabic_path(db, conversation):
    first = ask(db, conversation, "نحب نكمل قرايتي")
    assert first["intent"] == "orientation" and "الديبلوم" in first["next_question"]
    ask(db, conversation, "عندي باك رياضيات")
    state = ask(db, conversation, "الإعلامية")
    assert profile(conversation)["domaine"] == "informatique"
    assert set(recs(state)) == {"IIT-LIC-INFO", "IIT-PREPA-MP"}
