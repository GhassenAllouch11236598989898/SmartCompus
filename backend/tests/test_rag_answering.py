"""SA-54 — Prompt RAG : question + contexte de la conversation + passages, réponse uniquement vérifiée."""

from app.llm.client import ChatMessage, FakeLLMClient
from app.models.applications import MessageLanguage
from app.rag.answering import NO_ANSWER, build_rag_messages, cited_numbers, format_passage, generate_answer
from app.rag.vector_store import ChunkHit


def _hit(n: int, content: str, **kw) -> ChunkHit:
    data = dict(chunk_id=n, document_id=100 + n, document_title=f"Guide {n}", document_version="2026-2027",
                doc_type="procedure", institution_code="IIT", program_id=None, section_title="Frais",
                page_number=2, content=content, score=0.8, metadata=None)
    return ChunkHit(**(data | kw))


PASSAGES = [_hit(1, "Les frais de licence sont de 3000 dinars par an."),
            _hit(2, "Le dossier doit être déposé avant le 15 juillet.", section_title=None, page_number=None)]


def test_prompt_contains_rules_context_and_numbered_passages():
    messages = build_rag_messages("Combien coûte la licence ?", PASSAGES, language=MessageLanguage.fr,
                                  memory_prompt="MÉMOIRE : bac informatique, intéressé par la licence.")
    system = messages[0]
    assert system.role == "system"
    assert "UNIQUEMENT" in system.content and NO_ANSWER in system.content
    assert "MÉMOIRE : bac informatique" in system.content          # contexte de la conversation
    assert "[1] (Guide 1 — version 2026-2027 — IIT — section « Frais » — page 2)" in system.content
    assert "[2] (Guide 2 — version 2026-2027 — IIT)" in system.content
    assert "3000 dinars" in system.content and "15 juillet" in system.content
    assert "français" in system.content
    assert messages[-1] == ChatMessage("user", "Combien coûte la licence ?")


def test_recent_history_is_placed_before_the_question():
    history = [ChatMessage("user", "Je veux faire une licence."), ChatMessage("assistant", "Très bien !")]
    messages = build_rag_messages("Et les frais ?", PASSAGES, history=history)
    assert [m.role for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[-1].content == "Et les frais ?"


def test_language_instruction_follows_the_candidate():
    messages = build_rag_messages("9addech el inscription ?", PASSAGES, language=MessageLanguage.arabizi)
    assert "Arabizi" in messages[0].content


def test_long_passages_are_truncated():
    text = format_passage(1, _hit(1, "mot " * 2000))
    assert len(text) < 1700 and text.endswith("[…]")


def test_cited_numbers():
    assert cited_numbers("Les frais sont de 3000 dinars [1]. Dépôt avant le 15 juillet [2][1].", 2) == [1, 2]
    assert cited_numbers("Voir [7] et [0].", 2) == []  # numéros inexistants ignorés


def test_generate_answer_with_sources():
    llm = FakeLLMClient(responses=["Les frais de licence sont de 3000 dinars par an [1]."])
    answer = generate_answer(llm, build_rag_messages("Combien ?", PASSAGES), len(PASSAGES))
    assert answer.found and answer.cited == [1]
    assert "3000 dinars" in answer.text
    assert llm.calls[0][0].role == "system"  # le LLM a bien reçu les passages


def test_generate_answer_no_answer_marker():
    llm = FakeLLMClient(responses=[NO_ANSWER])
    answer = generate_answer(llm, build_rag_messages("Y a-t-il une piscine ?", PASSAGES), len(PASSAGES))
    assert not answer.found and answer.text == "" and answer.cited == []