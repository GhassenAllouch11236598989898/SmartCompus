"""SA-61 — Agent Information (RAG + catalogue officiel).

* Catalogue : détails, frais, conditions d'admission et comparaison d'une formation, via ``services.formations``
  (mêmes règles de visibilité que l'API : un brouillon n'est jamais révélé à un visiteur).
* Documents officiels (RAG) : recherche limitée aux documents **publiés et publics** (``retrieve`` avec
  l'audience publique, quel que soit l'utilisateur), réponse rédigée à partir des passages avec leurs sources,
  « information non trouvée » sinon. Si le LLM est indisponible, les passages trouvés sont renvoyés tels quels.
"""

from decimal import Decimal
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.messages import text
from app.agents.nodes import Handler, StepOutput, execute_steps
from app.agents.programs import visible_programs
from app.agents.state import AgentContext, AgentState
from app.core.errors import ServiceUnavailableError
from app.llm.client import LLMError
from app.llm.language import detect_language
from app.rag.answering import build_rag_messages, generate_answer
from app.rag.retrieval import retrieve
from app.schemas.common import SourceRef
from app.schemas.formations import FormationRef
from app.services import formations as catalogue
from app.services import rag as rag_service

FEE_LABELS = {"registration": "inscription", "tuition": "scolarité", "exam": "examens", "other": "autres frais"}
CONDITION_LABELS = {"dossier_review": "étude du dossier", "minimum_average": "moyenne minimale",
                    "entrance_exam": "concours", "qcm": "QCM", "interview": "entretien",
                    "equivalence": "équivalence", "other": "autre"}
STUDY_MODES = {"on_site": "présentiel", "hybrid": "hybride", "online": "à distance", "work_study": "alternance"}


def money(amount: Decimal, currency: str = "TND") -> str:
    value = f"{amount:,.3f}".rstrip("0").rstrip(".").replace(",", " ")
    return f"{value} {currency}"


def catalogue_source(formation: FormationRef, document: SourceRef | None = None) -> dict[str, Any]:
    source: dict[str, Any] = {"kind": "catalogue", "formation_id": formation.id, "code": formation.code,
                              "title": formation.title}
    if document is not None:
        source |= {"document_id": document.id, "document_title": document.title,
                   "document_version": document.version}
    return source


def _join(items: list[str], limit: int = 5) -> str:
    return ", ".join(items[:limit]) + (" …" if len(items) > limit else "")


# ------------------------------------------------------------------ catalogue
def get_formation_details(ctx: AgentContext, formation_id: int) -> StepOutput:
    f = catalogue.formation_detail(ctx.db, ctx.user, formation_id)
    years = f.duration_semesters / 2
    parts = [f"{f.title} [{f.code}] — {f.institution.code}, {f.program_type.label}, "
             f"{f.duration_semesters} semestres ({years:g} ans), {STUDY_MODES.get(f.study_mode.value, f.study_mode.value)}"]
    if f.diploma_awarded:
        parts.append(f"diplôme : {f.diploma_awarded}")
    if f.summary:
        parts.append(f.summary)
    if f.career_outcomes:
        parts.append("débouchés : " + _join([o.title for o in f.career_outcomes]))
    if f.prerequisites:
        parts.append("prérequis : " + _join([p.label for p in f.prerequisites]))
    if f.pathways:
        parts.append("poursuites possibles : " + _join([w.to_formation.title for w in f.pathways]))
    ref = FormationRef(id=f.id, code=f.code, title=f.title)
    return StepOutput(facts=[" ; ".join(parts) + "."], sources=[catalogue_source(ref, f.source)],
                      data={"formation_id": f.id})


def get_tuition_fees(ctx: AgentContext, formation_id: int) -> StepOutput:
    fees = catalogue.formation_fees(ctx.db, ctx.user, formation_id, None)
    if not fees.totals:
        return StepOutput(status="not_found", facts=[f"Aucun frais publié pour {fees.formation.title}."])
    year = fees.totals[0].academic_year  # année la plus récente
    items = [i for i in fees.items if i.academic_year == year]
    detail = ", ".join(f"{FEE_LABELS.get(i.fee_type.value, i.fee_type.value)} {money(i.amount, i.currency)}"
                       for i in items)
    total = fees.totals[0]
    fact = f"Frais {year} de {fees.formation.title} : {detail} ; total {money(total.total, total.currency)} par an"
    terms = {i.payment_terms for i in items if i.payment_terms}
    if terms:
        fact += f" ; modalités : {' '.join(sorted(terms))}"
    document = items[0].source if items else None
    return StepOutput(facts=[fact + "."], sources=[catalogue_source(fees.formation, document)],
                      data={"formation_id": fees.formation.id, "academic_year": year, "total": str(total.total)})


def get_admission_conditions(ctx: AgentContext, formation_id: int) -> StepOutput:
    res = catalogue.formation_admission_conditions(ctx.db, ctx.user, formation_id, None)
    lines = []
    for c in res.conditions:
        line = f"{CONDITION_LABELS.get(c.kind.value, c.kind.value)} : {c.description}"
        if c.minimum_average is not None:
            line += f" (moyenne minimale {c.minimum_average:g}/20)"
        if c.eligible_bac_sections:
            line += f" (bacs acceptés : {', '.join(c.eligible_bac_sections)})"
        lines.append(line)
    if res.prerequisites:
        lines.append("prérequis : " + _join([p.label for p in res.prerequisites]))
    if not lines:
        return StepOutput(status="not_found", facts=[f"Aucune condition publiée pour {res.formation.title}."])
    document = res.conditions[0].source if res.conditions else None
    return StepOutput(facts=[f"Conditions d'admission de {res.formation.title} : " + " ; ".join(lines) + "."],
                      sources=[catalogue_source(res.formation, document)], data={"formation_id": res.formation.id})


def compare_formations(ctx: AgentContext, formation_ids: list[int]) -> StepOutput:
    cmp = catalogue.compare_formations(ctx.db, ctx.user, formation_ids, None)
    facts, sources = [], []
    for item in cmp.formations:
        f = item.formation
        parts = [f"{f.title} ({f.institution.code}) : {f.duration_semesters} semestres"]
        if item.fees_total is not None:
            parts.append(f"frais {cmp.academic_year} {money(item.fees_total, item.currency or 'TND')}/an")
        averages = [c.minimum_average for c in item.admission_conditions if c.minimum_average is not None]
        if averages:
            parts.append(f"moyenne minimale {min(averages):g}/20")
        sections = sorted({s for c in item.admission_conditions for s in (c.eligible_bac_sections or [])})
        if sections:
            parts.append("bacs : " + ", ".join(sections))
        if item.career_outcomes:
            parts.append("débouchés : " + _join([o.title for o in item.career_outcomes], 3))
        facts.append(" ; ".join(parts) + ".")
        sources.append(catalogue_source(FormationRef(id=f.id, code=f.code, title=f.title), f.source))
    return StepOutput(facts=facts, sources=sources, data={"formation_ids": formation_ids,
                                                          "academic_year": cmp.academic_year})


def list_formations(ctx: AgentContext, institution: str | None = None) -> StepOutput:
    programs = [p for p in visible_programs(ctx.db, ctx.user) if not institution or p.institution == institution]
    options = [f"{p.title} [{p.code}] — {p.institution}" for p in programs]
    return StepOutput(options=options, data={"formation_ids": [p.id for p in programs]})


# ------------------------------------------------------------------ documents officiels (RAG)
def search_official_documents(ctx: AgentContext, question: str, formation_id: int | None = None) -> StepOutput:
    language = detect_language(question).language
    try:
        retrieval = retrieve(ctx.db, question, embedder=ctx.embedder, program_id=formation_id)
    except ServiceUnavailableError:
        return StepOutput(status="unavailable", notices=[text("documents_unavailable", language)])
    if not retrieval.passages:
        return StepOutput(status="not_found", notices=[rag_service.not_found_message(language)])
    context = rag_service.conversation_context(ctx.db, ctx.conversation)
    messages = build_rag_messages(retrieval.question, retrieval.passages, language=language,
                                  memory_prompt=context.memory_prompt, history=context.history)
    passages = list(enumerate(retrieval.passages, start=1))
    try:
        generated = generate_answer(ctx.llm, messages, len(retrieval.passages))
    except LLMError:  # passages renvoyés tels quels, sans réponse rédigée
        sources = [_doc_source(n, hit, cited=False) for n, hit in passages]
        return StepOutput(notices=[text("passages_intro", language),
                                   *[f"[{s['number']}] {s['document_title']} — {s['excerpt']}" for s in sources]],
                          sources=sources, data={"passages": len(passages), "generated": False})
    if not generated.found:
        return StepOutput(status="not_found", notices=[rag_service.not_found_message(language)],
                          model=generated.model)
    cited = set(generated.cited)
    sources = [_doc_source(n, hit, cited=n in cited) for n, hit in passages if not cited or n in cited]
    return StepOutput(rag_answer=generated.text, sources=sources, model=generated.model,
                      data={"passages": len(passages), "generated": True})


def _doc_source(number: int, hit: Any, *, cited: bool) -> dict[str, Any]:
    return {"kind": "document", **rag_service.source_out(number, hit, cited).model_dump()}


HANDLERS: dict[str, Handler] = {
    "search_official_documents": search_official_documents,
    "list_formations": list_formations,
    "get_formation_details": get_formation_details,
    "get_admission_conditions": get_admission_conditions,
    "get_tuition_fees": get_tuition_fees,
    "compare_formations": compare_formations,
}


def information_agent(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    return execute_steps("information", state, config, HANDLERS)

