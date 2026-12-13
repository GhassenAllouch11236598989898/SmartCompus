"""SA-58 — Enrichissement des questions en tunisien (graphie arabe), Arabizi ou mélange, avant la recherche.

Les documents officiels sont rédigés en français. Une question comme « 9adech flous el prépa ? » ou
« قداش تدوم البريبا ؟ » partage peu de mots avec eux : la recherche lexicale ne trouve rien et les embeddings
multilingues perdent en précision. On ajoute donc à la question les **mots-clés français équivalents** des mots
dialectaux reconnus (lexique fermé, relu à la main) :

    « 9adech flous el prépa ? »  ->  « 9adech flous el prépa ? combien frais prix cycle préparatoire »

La question d'origine est conservée telle quelle (rien n'est retiré, rien n'est traduit par un LLM : aucune
latence, résultat déterministe). Les questions en français ne sont modifiées que par les abréviations courantes
(« prépa », « info »). Activable par ``RAG_QUERY_EXPANSION`` ; l'effet est mesuré par le banc SA-58.
"""

import re

from app.llm.text import normalize

# (motifs sur le texte normalisé, mots-clés français ajoutés). Motifs latins : mots entiers ; motifs arabes :
# sous-chaînes (préfixes collés : ال، و، ب، ل).
_LATIN: list[tuple[tuple[str, ...], str]] = [
    (("9adech", "9adeh", "qadech", "9adach", "kadech"), "combien"),
    (("flous", "flousha", "flouss", "le7ia"), "frais prix"),
    (("yesta7a9", "nesta7a9", "yekhles", "nkhales", "tkhales", "nekhles", "khlas"), "payer frais"),
    (("arkhas", "rkhis"), "moins cher frais"),
    (("ghali", "aghla"), "plus cher frais"),
    (("3am", "3em", "snin", "sna"), "ans années durée"),
    (("tdoum", "ydoum", "tdom"), "durée"),
    (("nekhdem", "nkhdem", "khedma", "5edma", "nekhdmou"), "métier débouchés"),
    (("nod5ol", "nodkhol", "nedkhol", "nod5el", "ned5ol"), "admission conditions"),
    (("chourout", "chroot", "chorout"), "conditions"),
    (("ba3d", "ba3ed"), "après"),
    (("waktech", "wa9tech", "wa9t", "waqtech"), "quand dates"),
    (("netsajel", "nsajel", "tsajel", "tasjil"), "candidature inscription"),
    (("chkoun", "chkon"), "qui"),
    (("kifech", "kifach", "kif"), "comment"),
    (("chnowa", "chnoua", "chniya", "chnia", "chnouwa"), "quoi"),
    (("na9ra", "no9ra", "yo9ra", "nakra", "9raya"), "études contenu"),
    (("a7sen", "khir"), "meilleur comparer"),
    (("diplome", "diplom"), "diplôme"),
    (("fama", "famma"), "y a-t-il"),
    (("prepa", "prépa"), "cycle préparatoire"),
    (("info",), "informatique"),
    (("ing", "ingé", "inge"), "ingénieur"),
]
_ARABIC: list[tuple[tuple[str, ...], str]] = [
    (("قداش", "قداه"), "combien"),
    (("فلوس", "الفلوس", "ثمن"), "frais prix"),
    (("يخلص", "نخلص", "تخلص", "خلاص"), "payer frais"),
    (("عام", "سنين", "سنوات"), "ans années durée"),
    (("تدوم", "يدوم"), "durée"),
    (("خدمه", "نخدم", "خدمة"), "métier débouchés"),
    (("ندخل", "يدخل"), "admission conditions"),
    (("شروط",), "conditions"),
    (("معدل",), "moyenne"),
    (("بريبا",), "cycle préparatoire"),
    (("ليسانس",), "licence"),
    (("انفو",), "informatique"),
    (("تصرف",), "gestion"),
    (("هندسه", "انجينيور", "سيكل"), "cycle ingénieur"),
    (("ماستر",), "master"),
    (("ماركتينغ", "ماركتينج"), "marketing"),
    (("نسجل", "تسجيل"), "candidature inscription"),
    (("ديبلوم", "شهاده"), "diplôme"),
    (("نقراو", "نقرا", "قرايه"), "contenu matières"),
    (("نعدي",), "passerelle"),
    (("الفرق",), "différence comparer"),
    (("نقل",), "transport"),
]
_WORD = re.compile(r"[a-z0-9]+")


def expansion_terms(question: str) -> list[str]:
    """Mots-clés français correspondant aux mots dialectaux / abréviations reconnus dans la question."""
    text = normalize(question)
    words = set(_WORD.findall(text))
    found: list[str] = []
    for patterns, french in _LATIN:
        if any(normalize(p) in words for p in patterns) and french not in found:
            found.append(french)
    for patterns, french in _ARABIC:
        if any(normalize(p) in text for p in patterns) and french not in found:
            found.append(french)
    return found


def expand_query(question: str) -> str:
    """Question d'origine + mots-clés français ajoutés (inchangée si rien n'est reconnu)."""
    terms = expansion_terms(question)
    return f"{question} {' '.join(terms)}" if terms else question
