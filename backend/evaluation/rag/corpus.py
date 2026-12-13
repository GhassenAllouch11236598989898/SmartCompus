"""SA-57 — Corpus d'évaluation du RAG : 12 documents PDF / DOCX FICTIFS construits à partir du seed.

Règles :
- **aucune information officielle** de l'IIT ou de l'ISB : chaque fait (durée, conditions, frais, débouchés,
  passerelles, campagnes) vient des données de démonstration du seed (``seeds/seed.py``), recopiées dans
  ``SEED_FACTS`` ; le test ``tests/test_rag_dataset.py`` vérifie que ``SEED_FACTS`` est identique à la base ;
- tout le texte des documents est **généré** à partir de ``SEED_FACTS`` (aucun montant écrit à la main) ;
- chaque document porte la mention « FICTIF » dans son titre et dans son avertissement.

Le corpus contient 9 documents publics publiés et 3 documents « témoins » qui ne doivent JAMAIS être renvoyés à un
candidat : une version remplacée, un brouillon et une note interne aux équipes. Les sections (titres de niveau 2)
servent de références stables pour annoter les passages attendus (``expected_chunks``), quel que soit le découpage.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from app.models.catalog import DocumentVisibility, SourceDocumentType

CORPUS_VERSION = "rag-eval-corpus/1.0"
YEAR = "2026-2027"
PREV_YEAR = "2025-2026"
DISCLAIMER = ("Document FICTIF de démonstration (SmartCampus AI), rédigé uniquement à partir des données de "
              "démonstration du projet. Il ne contient aucune information officielle de l'IIT ou de l'ISB.")

Block = tuple[str, Any]


# ============================================================================ faits du seed
@dataclass(frozen=True)
class ConditionFact:
    kind: str
    description: str
    minimum_average: Decimal | None = None
    sections: tuple[str, ...] | None = None


@dataclass(frozen=True)
class PathwayFact:
    to_code: str
    entry_level: str
    conditions: str


@dataclass(frozen=True)
class ProgramFact:
    code: str
    institution: str
    title: str
    program_type: str
    status: str
    semesters: int
    study_mode: str
    teaching_language: str
    summary: str
    description: str
    diploma: str | None
    prerequisites: tuple[tuple[str, str | None], ...] = ()
    conditions: tuple[ConditionFact, ...] = ()
    outcomes: tuple[tuple[str, str], ...] = ()
    # année -> (frais d'inscription, frais de scolarité), en TND
    fees: tuple[tuple[str, Decimal, Decimal], ...] = ()
    registration_terms: str | None = None
    tuition_terms: str | None = None
    pathways: tuple[PathwayFact, ...] = ()


@dataclass(frozen=True)
class CampaignFact:
    institution: str
    name: str
    opens_on: date
    closes_on: date
    status: str


@dataclass(frozen=True)
class InstitutionFact:
    code: str
    name: str
    description: str


_REG_TERMS = "Payable à l'inscription (FICTIF)."
_TUITION_TERMS = "Paiement en 1 ou 3 tranches (FICTIF)."


def _fees(registration: str, tuition: str) -> tuple[tuple[str, Decimal, Decimal], ...]:
    """Frais de l'année en cours et de l'année précédente (scolarité × 0,95 dans le seed)."""
    current = Decimal(tuition)
    return ((YEAR, Decimal(registration), current),
            (PREV_YEAR, Decimal(registration), (current * Decimal("0.95")).quantize(Decimal("0.001"))))


SEED_FACTS: dict[str, Any] = {
    "institutions": {
        "IIT": InstitutionFact("IIT", "IIT — nom officiel à confirmer (DEMO)",
                               "Établissement IIT (UNAP). Description FICTIVE à remplacer par la présentation "
                               "officielle."),
        "ISB": InstitutionFact("ISB", "ISB — nom officiel à confirmer (DEMO)",
                               "Établissement ISB. Description FICTIVE à remplacer par la présentation officielle."),
    },
    "programs": {
        "IIT-LIC-INFO": ProgramFact(
            "IIT-LIC-INFO", "IIT", "Licence en Informatique (DEMO)", "LICENCE", "published", 6, "on_site", "fr",
            "Licence en 3 ans : programmation, bases de données, réseaux et développement web.",
            "Contenu FICTIF : algorithmique, programmation orientée objet, bases de données, réseaux, "
            "développement web et mobile, projet de fin d'études.",
            "Licence en Informatique (intitulé à confirmer)",
            prerequisites=(("Baccalauréat (toutes sections scientifiques)",
                            "Sections : Maths, Sciences exp., Informatique, Technique."),),
            conditions=(
                ConditionFact("dossier_review", "Étude du dossier scolaire (FICTIF).", Decimal("10.00"),
                              ("Mathématiques", "Sciences expérimentales", "Informatique", "Technique")),
                ConditionFact("qcm", "QCM de positionnement en ligne (FICTIF)."),
            ),
            outcomes=(("Développeur web et mobile", "Numérique"), ("Administrateur bases de données", "Numérique")),
            fees=_fees("300.000", "5900.000"), registration_terms=_REG_TERMS, tuition_terms=_TUITION_TERMS,
            pathways=(PathwayFact("IIT-ING-GI", "Entrée en 1ère année du cycle ingénieur",
                                  "Après L2/L3 avec étude du dossier et QCM (FICTIF)."),),
        ),
        "IIT-PREPA-MP": ProgramFact(
            "IIT-PREPA-MP", "IIT", "Cycle préparatoire intégré (DEMO)", "PREPA", "published", 4, "on_site", "fr",
            "Deux ans de mathématiques, physique et informatique pour préparer le cycle ingénieur.",
            "Contenu FICTIF : analyse, algèbre, physique, initiation à la programmation, langues.",
            None,
            prerequisites=(("Baccalauréat Mathématiques ou Sciences expérimentales", None),
                           ("Bon niveau en mathématiques", "Recommandé : moyenne en maths ≥ 12 (FICTIF).")),
            conditions=(
                ConditionFact("minimum_average", "Moyenne au baccalauréat ≥ 12/20 (FICTIF).", Decimal("12.00"),
                              ("Mathématiques", "Sciences expérimentales")),
                ConditionFact("interview", "Entretien de motivation (FICTIF)."),
            ),
            outcomes=(("Poursuite en cycle ingénieur", "Études"),),
            fees=_fees("300.000", "6200.000"), registration_terms=_REG_TERMS, tuition_terms=_TUITION_TERMS,
            pathways=(PathwayFact("IIT-ING-GI", "Entrée en 1ère année du cycle ingénieur",
                                  "Validation des deux années du cycle préparatoire (FICTIF)."),),
        ),
        "IIT-ING-GI": ProgramFact(
            "IIT-ING-GI", "IIT", "Cycle ingénieur Génie Informatique (DEMO)", "INGENIERIE", "published", 6,
            "on_site", "fr",
            "Trois ans de formation d'ingénieur : génie logiciel, IA, cloud et systèmes.",
            "Contenu FICTIF : génie logiciel, intelligence artificielle, data science, cloud, sécurité, "
            "stages en entreprise et projet de fin d'études.",
            "Diplôme national d'ingénieur (intitulé à confirmer)",
            prerequisites=(("Bac+2 scientifique validé", "Cycle préparatoire, licence (L2) ou équivalent."),
                           ("Bases de programmation", None)),
            conditions=(
                ConditionFact("dossier_review", "Étude du dossier Bac+2 (FICTIF).", Decimal("11.00")),
                ConditionFact("qcm", "QCM ciblé : algorithmique et mathématiques (FICTIF)."),
                ConditionFact("interview", "Entretien avec le responsable pédagogique (FICTIF)."),
                ConditionFact("equivalence", "Demande d'équivalence pour les candidats hors IIT (FICTIF)."),
            ),
            outcomes=(("Ingénieur logiciel", "Numérique"), ("Data scientist / ingénieur IA", "Numérique"),
                      ("Ingénieur cloud & DevOps", "Numérique")),
            fees=_fees("300.000", "7500.000"), registration_terms=_REG_TERMS, tuition_terms=_TUITION_TERMS,
        ),
        "IIT-ING-GC": ProgramFact(
            "IIT-ING-GC", "IIT", "Cycle ingénieur Génie Civil — brouillon (DEMO)", "INGENIERIE", "draft", 6,
            "on_site", "fr", "Formation en préparation (non publiée).", "Brouillon FICTIF non visible du public.",
            None,
        ),
        "ISB-LIC-GEST": ProgramFact(
            "ISB-LIC-GEST", "ISB", "Licence en Gestion (DEMO)", "LICENCE", "published", 6, "on_site", "fr",
            "Licence en 3 ans : comptabilité, finance, marketing et management.",
            "Contenu FICTIF : comptabilité, finance d'entreprise, marketing, management, droit des affaires.",
            "Licence en Gestion (intitulé à confirmer)",
            prerequisites=(("Baccalauréat (toutes sections)", None),),
            conditions=(ConditionFact("dossier_review", "Étude du dossier (FICTIF).", Decimal("10.00")),),
            outcomes=(("Assistant comptable", "Finance"), ("Chargé de clientèle", "Commerce")),
            fees=_fees("250.000", "5200.000"), registration_terms=_REG_TERMS, tuition_terms=_TUITION_TERMS,
            pathways=(PathwayFact("ISB-MAS-MKT", "Entrée en 1ère année de master", "Licence validée (FICTIF)."),),
        ),
        "ISB-MAS-MKT": ProgramFact(
            "ISB-MAS-MKT", "ISB", "Master Marketing digital (DEMO)", "MASTER", "published", 4, "hybrid", "fr",
            "Master en 2 ans : stratégie digitale, data marketing et e-commerce.",
            "Contenu FICTIF : marketing digital, analyse de données clients, e-commerce, communication.",
            "Master (intitulé à confirmer)",
            prerequisites=(("Licence (Bac+3) en gestion, commerce ou équivalent", None),),
            conditions=(ConditionFact("dossier_review", "Étude du dossier Bac+3 (FICTIF).", Decimal("11.00")),
                        ConditionFact("interview", "Entretien de motivation (FICTIF).")),
            outcomes=(("Responsable marketing digital", "Marketing"), ("Chef de projet e-commerce", "Commerce")),
            fees=_fees("250.000", "6800.000"), registration_terms=_REG_TERMS, tuition_terms=_TUITION_TERMS,
        ),
    },
    "campaigns": {
        "IIT": CampaignFact("IIT", "Admissions IIT 2026-2027 (DEMO)", date(2026, 6, 1), date(2026, 12, 31), "open"),
        "ISB": CampaignFact("ISB", "Admissions ISB 2026-2027 (DEMO)", date(2026, 6, 1), date(2026, 12, 31), "open"),
    },
    # Phrases des passages DEMO du seed (seed_documents) reprises telles quelles (sans la mention « (DEMO) »).
    "statements": {
        "rendez_vous": "Après la préinscription, un rendez-vous d'orientation est proposé.",
        "pieces_equivalence": ("relevés de notes", "diplôme ou attestation", "programme suivi"),
        "decision_humaine": "La demande est vérifiée par un responsable ; l'IA ne décide jamais.",
        "admission_ingenieur": "Admission sur dossier Bac+2, QCM ciblé et entretien.",
    },
}

PROGRAMS: dict[str, ProgramFact] = SEED_FACTS["programs"]
CAMPAIGNS: dict[str, CampaignFact] = SEED_FACTS["campaigns"]
INSTITUTIONS: dict[str, InstitutionFact] = SEED_FACTS["institutions"]
STATEMENTS: dict[str, Any] = SEED_FACTS["statements"]

_MODES = {"on_site": "présentiel", "hybrid": "hybride", "online": "en ligne"}
_MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
           "novembre", "décembre"]


# ============================================================================ mise en forme
def money(amount: Decimal) -> str:
    """5900.000 -> « 5 900 TND » ; 5605.000 -> « 5 605 TND »."""
    whole = f"{amount.normalize():,f}".replace(",", " ")
    return f"{whole} TND"


def average(value: Decimal) -> str:
    return f"{value.normalize():f}/20"


def duration(program: ProgramFact) -> str:
    years = program.semesters // 2
    return f"{years} ans ({program.semesters} semestres)"


def long_date(day: date) -> str:
    first = "1er" if day.day == 1 else str(day.day)
    return f"{first} {_MONTHS[day.month - 1]} {day.year}"


def short_title(program: ProgramFact) -> str:
    """Intitulé sans la mention « (DEMO) » du seed (remplacée par « FICTIF » dans les documents)."""
    return program.title.replace(" (DEMO)", "").replace(" — brouillon", "")


def fees_for(program: ProgramFact, year: str) -> tuple[Decimal, Decimal]:
    for fee_year, registration, tuition in program.fees:
        if fee_year == year:
            return registration, tuition
    raise KeyError(f"{program.code} : pas de frais pour {year}")


def _terms(text: str | None) -> str:
    """« Payable à l'inscription (FICTIF). » -> « payable à l'inscription (FICTIF) »."""
    text = (text or "").rstrip(".")
    return text[:1].lower() + text[1:]


def condition_text(condition: ConditionFact) -> str:
    text = condition.description.rstrip(".")
    details = []
    if condition.minimum_average is not None:
        details.append(f"moyenne minimale {average(condition.minimum_average)}")
    if condition.sections:
        details.append("sections du bac admises : " + ", ".join(condition.sections))
    return text + (" : " + " ; ".join(details) if details else "") + "."


def _presentation(program: ProgramFact) -> list[Block]:
    diploma = program.diploma or "non renseigné dans les données de démonstration"
    return [
        ("h2", "Présentation"),
        ("p", program.summary),
        ("p", f"Durée : {duration(program)}. Mode : {_MODES[program.study_mode]}. Langue d'enseignement : "
              f"{'français' if program.teaching_language == 'fr' else program.teaching_language}. "
              f"Diplôme délivré : {diploma}."),
    ]


def _program_sheet(program: ProgramFact, *, incoming: Sequence[tuple[ProgramFact, PathwayFact]] = ()) -> list[Block]:
    registration, tuition = fees_for(program, YEAR)
    blocks: list[Block] = [("h1", f"Fiche formation : {short_title(program)} (FICTIF)"), ("p", DISCLAIMER),
                           *_presentation(program),
                           ("h2", "Contenu de la formation"), ("p", program.description),
                           ("h2", "Prérequis")]
    blocks += [("li", label + (f" : {detail}" if detail else "")) for label, detail in program.prerequisites]
    blocks.append(("h2", f"Conditions d'admission {YEAR}"))
    blocks += [("li", condition_text(c)) for c in program.conditions]
    blocks += [
        ("h2", f"Frais de scolarité {YEAR}"),
        ("p", f"Frais d'inscription : {money(registration)}, {_terms(program.registration_terms)}. "
              f"Frais de scolarité : {money(tuition)} par an, {_terms(program.tuition_terms)}."),
        ("h2", "Débouchés"),
        ("p", "Métiers et poursuites visés : " + " ; ".join(f"{title} (secteur {sector.lower()})"
                                                          for title, sector in program.outcomes) + "."),
    ]
    if program.pathways:
        blocks.append(("h2", "Poursuite d'études"))
        blocks += [("li", f"Vers {short_title(PROGRAMS[p.to_code])} : {p.entry_level.lower()}. "
                          f"Condition : {p.conditions}") for p in program.pathways]
    if incoming:
        blocks.append(("h2", "Accès depuis d'autres formations"))
        blocks += [("li", f"Depuis {short_title(source)} : {p.entry_level.lower()}. Condition : {p.conditions}")
                   for source, p in incoming]
    return blocks


def _incoming(code: str) -> list[tuple[ProgramFact, PathwayFact]]:
    return [(source, p) for source in PROGRAMS.values() for p in source.pathways if p.to_code == code]


def _brochure(institution: str) -> list[Block]:
    inst, campaign = INSTITUTIONS[institution], CAMPAIGNS[institution]
    programs = [p for p in PROGRAMS.values() if p.institution == institution and p.status == "published"]
    blocks: list[Block] = [
        ("h1", f"Brochure {institution} {YEAR} (FICTIF)"), ("p", DISCLAIMER),
        ("h2", f"Présentation de l'{institution}"),
        ("p", f"{inst.description} Le nom officiel de l'établissement reste à confirmer."),
        ("h2", "Offre de formation"),
    ]
    blocks += [("li", f"{short_title(p)} : {duration(p)}, en {_MODES[p.study_mode]}.") for p in programs]
    blocks += [
        ("h2", f"Campagne d'admission {YEAR}"),
        ("p", f"La campagne « {campaign.name.replace(' (DEMO)', '')} » est ouverte du {long_date(campaign.opens_on)} "
              f"au {long_date(campaign.closes_on)} (FICTIF)."),
        ("h2", f"Frais {YEAR}"),
        ("table", [["Formation", "Frais d'inscription", "Frais de scolarité annuels"]]
         + [[short_title(p), money(fees_for(p, YEAR)[0]), money(fees_for(p, YEAR)[1])] for p in programs]),
        ("p", f"Modalités de paiement : frais d'inscription {_terms(_REG_TERMS)} ; frais de scolarité "
              f"{_terms(_TUITION_TERMS)}."),
    ]
    pathways = [(p, pw) for p in programs for pw in p.pathways]
    if pathways:
        blocks.append(("h2", "Passerelles"))
        blocks += [("li", f"{short_title(p)} vers {short_title(PROGRAMS[pw.to_code])} : {pw.entry_level.lower()}. "
                          f"Condition : {pw.conditions}") for p, pw in pathways]
    return blocks


def _iit_faq() -> list[Block]:
    campaign = CAMPAIGNS["IIT"]
    ing = PROGRAMS["IIT-ING-GI"]
    return [
        ("h1", "FAQ admissions IIT (FICTIF)"), ("p", DISCLAIMER),
        ("h2", "Quand puis-je déposer ma candidature ?"),
        ("p", f"Les candidatures à l'IIT pour {YEAR} sont ouvertes du {long_date(campaign.opens_on)} au "
              f"{long_date(campaign.closes_on)} (FICTIF)."),
        ("h2", "Comment se déroule l'admission ?"),
        ("p", "Selon la formation, l'admission combine l'étude du dossier, un QCM et un entretien (FICTIF). "
              f"Pour le {short_title(ing)} : {STATEMENTS['admission_ingenieur']}"),
        ("h2", "Puis-je payer en plusieurs fois ?"),
        ("p", f"Frais d'inscription : {_terms(_REG_TERMS)}. Frais de scolarité : {_terms(_TUITION_TERMS)}."),
        ("h2", "Que se passe-t-il après la préinscription ?"),
        ("p", f"{STATEMENTS['rendez_vous']} (FICTIF)"),
        ("h2", "Qui décide de mon admission ?"),
        ("p", f"{STATEMENTS['decision_humaine']} (FICTIF)"),
    ]


def _equivalence() -> list[Block]:
    ing = PROGRAMS["IIT-ING-GI"]
    return [
        ("h1", "Procédure de demande d'équivalence (FICTIF)"), ("p", DISCLAIMER),
        ("h2", "Candidats concernés"),
        ("p", f"{ing.conditions[3].description.rstrip('.')} : cette demande accompagne la candidature au "
              f"{short_title(ing)}."),
        ("h2", "Pièces à joindre"),
        *[("li", piece.capitalize()) for piece in STATEMENTS["pieces_equivalence"]],
        ("h2", "Traitement de la demande"),
        ("p", f"{STATEMENTS['decision_humaine']} (FICTIF)"),
    ]


def _superseded_licence() -> list[Block]:
    program = PROGRAMS["IIT-LIC-INFO"]
    registration, tuition = fees_for(program, PREV_YEAR)
    return [
        ("h1", f"Fiche formation : {short_title(program)} (FICTIF)"), ("p", DISCLAIMER),
        *_presentation(program),
        ("h2", f"Frais de scolarité {PREV_YEAR}"),
        ("p", f"Frais d'inscription : {money(registration)}, {_terms(program.registration_terms)}. "
              f"Frais de scolarité : {money(tuition)} par an, {_terms(program.tuition_terms)}."),
    ]


def _draft_civil() -> list[Block]:
    program = PROGRAMS["IIT-ING-GC"]
    return [
        ("h1", "Fiche formation : Cycle ingénieur Génie Civil (FICTIF, brouillon)"), ("p", DISCLAIMER),
        ("h2", "Présentation"),
        ("p", f"{program.summary} {program.description} Durée prévue : {duration(program)}."),
    ]


def _internal_note() -> list[Block]:
    return [
        ("h1", "Note interne : revue des dossiers par les responsables (FICTIF)"), ("p", DISCLAIMER),
        ("h2", "Revue des recommandations de l'agent IA"),
        ("p", "Usage interne aux équipes (FICTIF) : les recommandations de formation produites par l'agent IA sont "
              "relues par un responsable, qui les confirme ou les ajuste avant toute décision."),
        ("h2", "Organisation des entretiens"),
        ("p", "Usage interne (FICTIF) : les entretiens d'admission sont organisés par le responsable entretien. "
              "Ce document de contrôle ne doit jamais être renvoyé à un candidat."),
    ]


# ============================================================================ corpus
@dataclass(frozen=True)
class CorpusDocument:
    key: str
    title: str
    version: str
    doc_type: SourceDocumentType
    institution: str | None
    fmt: str  # "pdf" | "docx"
    blocks: list[Block]
    program_code: str | None = None
    visibility: DocumentVisibility = DocumentVisibility.public
    final: str = "published"            # published | superseded | draft
    previous_version_of: str | None = None
    allowed: bool = True                # peut-il être renvoyé à un candidat ?
    seed_sources: tuple[str, ...] = field(default=())

    @property
    def sections(self) -> list[str]:
        return [content for kind, content in self.blocks if kind == "h2"]

    def section_text(self, section: str) -> str:
        """Texte d'une section (tableaux compris), pour vérifier les annotations des questions."""
        out: list[str] = []
        inside = False
        for kind, content in self.blocks:
            if kind == "h2":
                inside = content == section
                continue
            if inside and kind != "h1":
                out.append(" ".join(" ".join(row) for row in content) if kind == "table" else str(content))
        if not out and section not in self.sections:
            raise KeyError(f"{self.key} : section inconnue « {section} »")
        return "\n".join(out)

    def text(self) -> str:
        return "\n".join(" ".join(" ".join(r) for r in c) if k == "table" else str(c) for k, c in self.blocks)


def _sheet_doc(key: str, code: str, fmt: str, **kwargs: Any) -> CorpusDocument:
    program = PROGRAMS[code]
    return CorpusDocument(
        key=key, title=f"Fiche formation : {short_title(program)} (FICTIF)", version=YEAR,
        doc_type=SourceDocumentType.programme, institution=program.institution, fmt=fmt,
        blocks=_program_sheet(program, incoming=_incoming(code)), program_code=code,
        seed_sources=(f"programs.{code}",), **kwargs,
    )


CORPUS: list[CorpusDocument] = [
    CorpusDocument("iit_brochure", f"Brochure IIT {YEAR} (FICTIF)", YEAR, SourceDocumentType.brochure, "IIT", "pdf",
                   _brochure("IIT"), seed_sources=("institutions.IIT", "campaigns.IIT", "programs.IIT-*")),
    # Ancienne version (2025-2026), remplacée par la fiche 2026-2027 : ne doit jamais ressortir.
    CorpusDocument("iit_lic_2025", "Fiche formation : Licence en Informatique (FICTIF)", PREV_YEAR,
                   SourceDocumentType.programme, "IIT", "pdf", _superseded_licence(), program_code="IIT-LIC-INFO",
                   final="superseded", allowed=False, seed_sources=("programs.IIT-LIC-INFO.fees.2025-2026",)),
    _sheet_doc("iit_lic", "IIT-LIC-INFO", "docx", previous_version_of="iit_lic_2025"),
    _sheet_doc("iit_prepa", "IIT-PREPA-MP", "pdf"),
    _sheet_doc("iit_ing", "IIT-ING-GI", "docx"),
    CorpusDocument("iit_faq", "FAQ admissions IIT (FICTIF)", YEAR, SourceDocumentType.faq, "IIT", "docx", _iit_faq(),
                   seed_sources=("campaigns.IIT", "documents.iit_faq", "documents.iit_ing")),
    CorpusDocument("equivalence", "Procédure de demande d'équivalence (FICTIF)", YEAR, SourceDocumentType.procedure,
                   None, "pdf", _equivalence(), seed_sources=("documents.equiv", "programs.IIT-ING-GI.conditions")),
    CorpusDocument("isb_brochure", f"Brochure ISB {YEAR} (FICTIF)", YEAR, SourceDocumentType.brochure, "ISB", "pdf",
                   _brochure("ISB"), seed_sources=("institutions.ISB", "campaigns.ISB", "programs.ISB-*")),
    _sheet_doc("isb_lic", "ISB-LIC-GEST", "docx"),
    _sheet_doc("isb_mas", "ISB-MAS-MKT", "pdf"),
    # Brouillon (formation non publiée) : ne doit jamais ressortir.
    CorpusDocument("iit_gc_draft", "Fiche formation : Cycle ingénieur Génie Civil (FICTIF, brouillon)", "brouillon",
                   SourceDocumentType.programme, "IIT", "docx", _draft_civil(), program_code="IIT-ING-GC",
                   final="draft", allowed=False, seed_sources=("programs.IIT-ING-GC",)),
    # Document interne aux équipes (publié) : jamais pour un candidat (audience « public »).
    CorpusDocument("internal_note", "Note interne : revue des dossiers par les responsables (FICTIF)", YEAR,
                   SourceDocumentType.procedure, "IIT", "pdf", _internal_note(),
                   visibility=DocumentVisibility.internal, allowed=False,
                   seed_sources=("recommendations.review_status", "roles.responsable_entretien")),
]

DOCUMENTS: dict[str, CorpusDocument] = {doc.key: doc for doc in CORPUS}
ALLOWED_KEYS = frozenset(doc.key for doc in CORPUS if doc.allowed)
FORBIDDEN_KEYS = frozenset(doc.key for doc in CORPUS if not doc.allowed)


def build_file(document: CorpusDocument) -> bytes:
    """Fichier PDF ou DOCX du document (contenu déterministe)."""
    from scripts.sample_documents import build_docx, build_pdf

    return build_pdf(document.blocks) if document.fmt == "pdf" else build_docx(document.blocks)
