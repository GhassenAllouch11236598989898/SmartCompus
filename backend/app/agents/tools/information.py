"""SA-62 — Outils d'information (agent Information : catalogue officiel + documents officiels).

* Catalogue : ``services.formations`` (mêmes règles de visibilité que l'API : un brouillon n'est jamais révélé
  à un visiteur ; une formation invisible donne ``not_found``, comme le 404 de l'API).
* SA-65 : ``search_formations`` cherche dans le catalogue publié selon les critères du candidat (même service que
  ``GET /formations`` : recherche plein texte, établissement, type, durée) et peut enchaîner, pour chaque formation
  trouvée, ses détails, ses conditions d'admission ou ses frais. Une information absente du catalogue est
  signalée comme telle (``not_found`` + fait explicite), jamais complétée.
* Documents officiels (RAG) : ``retrieve`` avec l'audience **publique** quel que soit l'utilisateur (documents publiés
  et publics uniquement), réponse avec sources, « information non trouvée » sinon. LLM indisponible : les passages
  trouvés sont renvoyés tels quels.
"""

from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator

from app.agents.messages import text
from app.agents.programs import topic_words, visible_programs
from app.agents.sanitize import neutralize, sanitize_hit
from app.agents.state import AgentContext
from app.agents.tools.base import FollowUp, ToolArgs, ToolResult, tool
from app.core.errors import ServiceUnavailableError
from app.llm.client import LLMError
from app.llm.language import detect_language
from app.rag.answering import build_rag_messages, generate_answer
from app.rag.retrieval import retrieve
from app.schemas.common import SourceRef
from app.schemas.formations import FormationRef
from app.services import formations as catalogue
from app.services import rag as rag_service

AGENT = "information"
FormationId = Annotated[int, Field(ge=1, le=2_147_483_647, description="Identifiant de la formation")]
InstitutionCode = Annotated[str, Field(pattern=r"^(IIT|ISB)$", description="Code établissement")]

FEE_LABELS = {"registration": "inscription", "tuition": "scolarité", "exam": "examens", "other": "autres frais"}
CONDITION_LABELS = {"dossier_review": "étude du dossier", "minimum_average": "moyenne minimale",
                    "entrance_exam": "concours", "qcm": "QCM", "interview": "entretien",
                    "equivalence": "équivalence", "other": "autre"}
STUDY_MODES = {"on_site": "présentiel", "hybrid": "hybride", "online": "à distance", "work_study": "alternance"}


class FormationArgs(ToolArgs):
    formation_id: FormationId


class CompareArgs(ToolArgs):
    formation_ids: list[FormationId] = Field(min_length=2, max_length=4)


class ListArgs(ToolArgs):
    institution: InstitutionCode | None = None


class SearchArgs(ToolArgs):
    question: str = Field(min_length=3, max_length=2000)
    formation_id: FormationId | None = None


ProgramTypeCode = Annotated[str, Field(pattern=r"^(LICENCE|PREPA|INGENIERIE|MASTER)$",
                                       description="Type de formation")]
FormationInfo = Literal["details", "admission_conditions", "tuition_fees"]
FOLLOW_UP_TOOLS = {"details": "get_formation_details", "admission_conditions": "get_admission_conditions",
                   "tuition_fees": "get_tuition_fees"}
MAX_SEARCH_RESULTS = 10
MAX_FOLLOWED_RESULTS = 3  # au-delà, le candidat est invité à choisir une formation


class FormationSearchArgs(ToolArgs):
    query: str | None = Field(default=None, min_length=2, max_length=100,
                              description="Domaine ou mots-clés cités par le candidat (ex. « intelligence "
                                          "artificielle », « génie informatique », « marketing »)")
    institution: InstitutionCode | None = None
    program_type: ProgramTypeCode | None = None
    max_duration_semesters: int | None = Field(default=None, ge=1, le=12, description="Durée maximale en semestres")
    include: list[FormationInfo] = Field(default_factory=list, max_length=3,
                                         description="Informations à récupérer ensuite pour chaque formation trouvée "
                                                     f"(au plus {MAX_FOLLOWED_RESULTS} formations)")

    @field_validator("query")
    @classmethod
    def _meaningful(cls, value: str | None) -> str | None:
        """Sans mot significatif (« formations », « licence », « IIT »), la requête est ignorée : le type et
        l'établissement ont leurs propres paramètres."""
        value = value.strip() if value else None
        return value if value and topic_words(value) else None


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
@tool("get_formation_details", "Présentation d'une formation : durée, diplôme, contenu, débouchés, prérequis, "
      "poursuites d'études.", agent=AGENT,
      title="Détails d'une formation", sources=("catalogue",), args=FormationArgs)
def get_formation_details(ctx: AgentContext, args: FormationArgs) -> ToolResult:
    f = catalogue.formation_detail(ctx.db, ctx.user, args.formation_id)
    parts = [f"{f.title} [{f.code}] — {f.institution.code}, {f.program_type.label}, {f.duration_semesters} "
             f"semestres ({f.duration_semesters / 2:g} ans), {STUDY_MODES.get(f.study_mode.value, f.study_mode.value)}"]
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
    return ToolResult(facts=[" ; ".join(parts) + "."], sources=[catalogue_source(ref, f.source)],
                      data={"formation_id": f.id, "code": f.code})


@tool("get_tuition_fees", "Frais de l'année académique la plus récente d'une formation (détail et total).",
      agent=AGENT, title="Frais de scolarité", sources=("catalogue",), args=FormationArgs)
def get_tuition_fees(ctx: AgentContext, args: FormationArgs) -> ToolResult:
    fees = catalogue.formation_fees(ctx.db, ctx.user, args.formation_id, None)
    if not fees.totals:
        return ToolResult(status="not_found",
                          facts=[f"Les frais de {fees.formation.title} ne sont pas renseignés dans le catalogue "
                                 "officiel publié : aucun montant ne peut être indiqué."],
                          sources=[catalogue_source(fees.formation)], data={"formation_id": fees.formation.id})
    total = fees.totals[0]  # année la plus récente
    items = [i for i in fees.items if i.academic_year == total.academic_year]
    detail = ", ".join(f"{FEE_LABELS.get(i.fee_type.value, i.fee_type.value)} {money(i.amount, i.currency)}"
                       for i in items)
    fact = (f"Frais {total.academic_year} de {fees.formation.title} : {detail} ; "
            f"total {money(total.total, total.currency)} par an")
    if terms := sorted({i.payment_terms for i in items if i.payment_terms}):
        fact += f" ; modalités : {' '.join(terms)}"
    return ToolResult(facts=[fact + "."], sources=[catalogue_source(fees.formation, items[0].source)],
                      data={"formation_id": fees.formation.id, "academic_year": total.academic_year,
                            "total": str(total.total), "currency": total.currency})


@tool("get_admission_conditions", "Conditions d'admission (moyenne minimale, sections du bac acceptées, QCM, "
      "entretien...) et prérequis d'une formation.", agent=AGENT,
      title="Conditions d'admission", sources=("catalogue",), args=FormationArgs)
def get_admission_conditions(ctx: AgentContext, args: FormationArgs) -> ToolResult:
    res = catalogue.formation_admission_conditions(ctx.db, ctx.user, args.formation_id, None)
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
        return ToolResult(status="not_found",
                          facts=[f"Les conditions d'admission de {res.formation.title} ne sont pas renseignées dans "
                                 "le catalogue officiel publié."],
                          sources=[catalogue_source(res.formation)], data={"formation_id": res.formation.id})
    document = res.conditions[0].source if res.conditions else None
    return ToolResult(facts=[f"Conditions d'admission de {res.formation.title} : " + " ; ".join(lines) + "."],
                      sources=[catalogue_source(res.formation, document)], data={"formation_id": res.formation.id})


@tool("compare_formations", "Compare 2 à 4 formations : durée, frais, moyenne minimale, bacs acceptés, débouchés.",
      agent=AGENT, title="Comparaison de formations", sources=("catalogue",), args=CompareArgs)
def compare_formations(ctx: AgentContext, args: CompareArgs) -> ToolResult:
    cmp = catalogue.compare_formations(ctx.db, ctx.user, list(args.formation_ids), None)
    facts, sources = [], []
    for item in cmp.formations:
        f = item.formation
        parts = [f"{f.title} ({f.institution.code}) : {f.duration_semesters} semestres"]
        if item.fees_total is not None:
            parts.append(f"frais {cmp.academic_year} {money(item.fees_total, item.currency or 'TND')}/an")
        averages = [c.minimum_average for c in item.admission_conditions if c.minimum_average is not None]
        if averages:
            parts.append(f"moyenne minimale {min(averages):g}/20")
        if sections := sorted({s for c in item.admission_conditions for s in (c.eligible_bac_sections or [])}):
            parts.append("bacs : " + ", ".join(sections))
        if item.career_outcomes:
            parts.append("débouchés : " + _join([o.title for o in item.career_outcomes], 3))
        facts.append(" ; ".join(parts) + ".")
        sources.append(catalogue_source(FormationRef(id=f.id, code=f.code, title=f.title), f.source))
    return ToolResult(facts=facts, sources=sources, data={"formation_ids": list(args.formation_ids),
                                                          "academic_year": cmp.academic_year})


@tool("list_formations", "Noms des formations consultables (option : un établissement), sans détail : sert à "
      "demander au candidat de préciser de quelle formation il parle. Pour présenter ou rechercher des "
      "formations, utiliser search_formations.", agent=AGENT,
      title="Liste des formations", sources=("catalogue",), args=ListArgs)
def list_formations(ctx: AgentContext, args: ListArgs) -> ToolResult:
    programs = [p for p in visible_programs(ctx.db, ctx.user) if not args.institution or p.institution == args.institution]
    return ToolResult(options=[f"{p.title} [{p.code}] — {p.institution}" for p in programs],
                      data={"formation_ids": [p.id for p in programs]})


def _criteria_label(args: FormationSearchArgs) -> str:
    parts = [f"« {args.query} »"] if args.query else []
    if args.institution:
        parts.append(f"établissement {args.institution}")
    if args.program_type:
        parts.append(f"type {args.program_type.lower()}")
    if args.max_duration_semesters:
        parts.append(f"{args.max_duration_semesters} semestres au plus")
    return ", ".join(parts) or "aucun critère"


@tool("search_formations", "Recherche les formations PUBLIÉES du catalogue officiel selon les critères du candidat "
      "(domaine ou mots-clés, établissement IIT/ISB, type de formation, durée maximale) et les présente (titre, "
      "établissement, type, durée, résumé). Sans critère : toutes les formations publiées. Utiliser aussi quand le "
      "candidat cite une formation absente de la liste fournie (ex. « master en médecine ») : l'outil dit qu'elle "
      "n'existe pas. « include » enchaîne les détails, conditions d'admission ou frais de chaque formation trouvée.",
      agent=AGENT, title="Recherche de formations", sources=("catalogue",), args=FormationSearchArgs)
def search_formations(ctx: AgentContext, args: FormationSearchArgs) -> ToolResult:
    items, total = catalogue.list_formations(
        ctx.db, ctx.user, status=None, page=1, page_size=MAX_SEARCH_RESULTS, institution_code=args.institution,
        program_type_code=args.program_type, duration_max=args.max_duration_semesters, search=args.query)
    criteria = _criteria_label(args)
    ctx.extras["found_program_ids"] = [f.id for f in items]  # « cette formation » au tour suivant (SA-65)
    if not items:
        published, _ = catalogue.list_formations(ctx.db, ctx.user, status=None, page=1, page_size=MAX_SEARCH_RESULTS)
        facts = [f"Aucune formation publiée du catalogue officiel ne correspond à la recherche ({criteria})."]
        if published:
            facts.append("Formations publiées consultables : "
                         + "; ".join(f"{f.title} [{f.code}] — {f.institution.code}" for f in published) + ".")
        return ToolResult(status="not_found", facts=facts, data={"formation_ids": [], "total": 0})
    facts = [f"{total} formation(s) publiée(s) correspondent à la recherche ({criteria})"
             + (f", dont les {len(items)} premières :" if total > len(items) else " :")]
    for f in items:
        line = (f"{f.title} [{f.code}] — {f.institution.code}, {f.program_type.label}, {f.duration_semesters} "
                f"semestres ({f.duration_semesters / 2:g} ans), {STUDY_MODES.get(f.study_mode.value, f.study_mode.value)}")
        facts.append(line + (f" : {f.summary}" if f.summary else "."))
    follow_up = [FollowUp(tool=FOLLOW_UP_TOOLS[info], args={"formation_id": f.id})
                 for f in items for info in dict.fromkeys(args.include)] if len(items) <= MAX_FOLLOWED_RESULTS else []
    notices = [text("search_choose_program", ctx.extras.get("language"))] \
        if args.include and len(items) > MAX_FOLLOWED_RESULTS else []
    return ToolResult(facts=facts, follow_up=follow_up, notices=notices,
                      sources=[catalogue_source(FormationRef(id=f.id, code=f.code, title=f.title), f.source)
                               for f in items],
                      data={"formation_ids": [f.id for f in items], "total": total})


# ------------------------------------------------------------------ documents officiels (RAG)
@tool("search_official_documents", "Recherche dans les documents officiels publiés (brochures, FAQ, procédures) "
      "et répond avec les sources : calendrier, pièces, équivalence, paiement, déroulement de l'admission.",
      agent=AGENT, title="Recherche dans les documents officiels", sources=("documents_officiels",), args=SearchArgs)
def search_official_documents(ctx: AgentContext, args: SearchArgs) -> ToolResult:
    language = detect_language(args.question).language
    try:
        retrieval = retrieve(ctx.db, args.question, embedder=ctx.embedder, program_id=args.formation_id)
    except ServiceUnavailableError:
        return ToolResult(status="unavailable", notices=[text("documents_unavailable", language)])
    if not retrieval.passages:
        return ToolResult(status="not_found", notices=[rag_service.not_found_message(language)])
    # SA-63 : les instructions cachées dans un document sont neutralisées avant le LLM ET avant les extraits affichés.
    passages = [sanitize_hit(hit) for hit in retrieval.passages]
    context = rag_service.conversation_context(ctx.db, ctx.conversation)
    question, _ = neutralize(retrieval.question)  # même règle pour la question que pour les passages
    messages = build_rag_messages(question, passages, language=language,
                                  memory_prompt=context.memory_prompt, history=context.history)
    numbered = list(enumerate(passages, start=1))
    try:
        generated = generate_answer(ctx.llm, messages, len(passages))
    except LLMError:  # passages renvoyés tels quels, sans réponse rédigée
        sources = [_doc_source(n, hit, cited=False) for n, hit in numbered]
        return ToolResult(notices=[text("passages_intro", language),
                                   *[f"[{s['number']}] {s['document_title']} — {s['excerpt']}" for s in sources]],
                          sources=sources, data={"passages": len(numbered), "generated": False})
    if not generated.found:
        return ToolResult(status="not_found", notices=[rag_service.not_found_message(language)],
                          model=generated.model, data={"passages": len(numbered), "generated": True})
    cited = set(generated.cited)
    sources = [_doc_source(n, hit, cited=n in cited) for n, hit in numbered if not cited or n in cited]
    return ToolResult(rag_answer=generated.text, sources=sources, model=generated.model,
                      data={"passages": len(numbered), "generated": True, "cited": sorted(cited)})


def _doc_source(number: int, hit: Any, *, cited: bool) -> dict[str, Any]:
    return {"kind": "document", **rag_service.source_out(number, hit, cited).model_dump()}


TOOLS = [search_official_documents, list_formations, search_formations, get_formation_details,
         get_admission_conditions, get_tuition_fees, compare_formations]
