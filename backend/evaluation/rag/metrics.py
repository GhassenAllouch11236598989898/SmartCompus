"""SA-58 — Métriques de la recherche documentaire (calculées par question, puis moyennées).

Un passage renvoyé est identifié par ``(document, section)`` : sa pertinence est celle annotée dans le jeu SA-57
(2 = la section répond, 1 = complément utile, 0 = hors sujet). Définitions (K = nombre de passages demandés) :

- **Precision@K** = passages pertinents (pertinence ≥ 1) parmi les K premiers / K ;
- **Recall@K** = sections essentielles (pertinence 2) retrouvées dans les K premiers / sections essentielles ;
- **Hit@K** = 1 si au moins une section essentielle figure dans les K premiers ;
- **MRR** = 1 / rang du premier passage pertinent (0 si aucun) ;
- **NDCG@K** = DCG / DCG idéal, gain ``2^pertinence - 1``, chaque section n'étant comptée qu'une fois.

Ces métriques ne concernent que les questions **avec réponse**. Pour les autres :

- **abstention correcte** = aucun passage au-dessus du seuil (la réponse sera « information non trouvée ») ;
- **fuite** = un passage d'un document témoin (remplacé, brouillon, interne) a été renvoyé — doit toujours valoir 0.
"""

import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

Passage = tuple[str | None, str | None]  # (clé du document du corpus ou None, dernière section)


@dataclass(frozen=True)
class QuestionScore:
    question_id: str
    language: str
    category: str
    answerable: bool
    retrieved: int
    precision: float | None = None
    recall: float | None = None
    hit: float | None = None
    mrr: float | None = None
    ndcg: float | None = None
    abstained: bool = False
    leaked: int = 0
    latency_ms: float = 0.0


def grades(passages: Sequence[Passage], relevance: dict[tuple[str, str], int]) -> list[int]:
    return [relevance.get(p, 0) if p[0] is not None else 0 for p in passages]  # type: ignore[arg-type]


def precision_at_k(passages: Sequence[Passage], relevance: dict[tuple[str, str], int], k: int) -> float:
    return sum(1 for g in grades(passages[:k], relevance) if g > 0) / k


def recall_at_k(passages: Sequence[Passage], relevance: dict[tuple[str, str], int], k: int) -> float:
    essential = {key for key, grade in relevance.items() if grade == 2}
    if not essential:
        return 0.0
    return len(essential & set(passages[:k])) / len(essential)


def hit_at_k(passages: Sequence[Passage], relevance: dict[tuple[str, str], int], k: int) -> float:
    essential = {key for key, grade in relevance.items() if grade == 2}
    return 1.0 if essential & set(passages[:k]) else 0.0


def reciprocal_rank(passages: Sequence[Passage], relevance: dict[tuple[str, str], int]) -> float:
    for rank, grade in enumerate(grades(passages, relevance), start=1):
        if grade > 0:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(passages: Sequence[Passage], relevance: dict[tuple[str, str], int], k: int) -> float:
    seen: set[Passage] = set()
    dcg = 0.0
    for rank, passage in enumerate(passages[:k], start=1):
        grade = relevance.get(passage, 0) if passage not in seen else 0  # type: ignore[arg-type]
        seen.add(passage)
        dcg += (2 ** grade - 1) / math.log2(rank + 1)
    ideal = sorted(relevance.values(), reverse=True)[:k]
    idcg = sum((2 ** g - 1) / math.log2(rank + 1) for rank, g in enumerate(ideal, start=1))
    return dcg / idcg if idcg else 0.0


def score_question(
    question_id: str, language: str, category: str, answerable: bool, passages: Sequence[Passage],
    relevance: dict[tuple[str, str], int], forbidden: Iterable[str], k: int, latency_ms: float,
) -> QuestionScore:
    forbidden = set(forbidden)
    leaked = sum(1 for doc, _ in passages if doc in forbidden)
    if not answerable:
        return QuestionScore(question_id, language, category, False, len(passages), abstained=not passages,
                             leaked=leaked, latency_ms=latency_ms)
    return QuestionScore(
        question_id, language, category, True, len(passages),
        precision=precision_at_k(passages, relevance, k), recall=recall_at_k(passages, relevance, k),
        hit=hit_at_k(passages, relevance, k), mrr=reciprocal_rank(passages[:k], relevance),
        ndcg=ndcg_at_k(passages, relevance, k), abstained=not passages, leaked=leaked, latency_ms=latency_ms,
    )


@dataclass
class Summary:
    questions: int
    answerable: int
    precision: float
    recall: float
    hit: float
    mrr: float
    ndcg: float
    false_abstention: float      # questions avec réponse pour lesquelles rien n'a été renvoyé
    correct_abstention: float    # questions sans réponse pour lesquelles rien n'a été renvoyé
    leaks: int
    latency_mean_ms: float
    latency_p95_ms: float
    extra: dict[str, float] = field(default_factory=dict)


def _mean(values: list[float]) -> float:
    return round(statistics.fmean(values), 4) if values else 0.0


def summarize(scores: Sequence[QuestionScore]) -> Summary:
    with_answer = [s for s in scores if s.answerable]
    without = [s for s in scores if not s.answerable]
    latencies = sorted(s.latency_ms for s in scores)
    p95 = latencies[min(len(latencies) - 1, math.ceil(0.95 * len(latencies)) - 1)] if latencies else 0.0
    return Summary(
        questions=len(scores), answerable=len(with_answer),
        precision=_mean([s.precision for s in with_answer]), recall=_mean([s.recall for s in with_answer]),
        hit=_mean([s.hit for s in with_answer]), mrr=_mean([s.mrr for s in with_answer]),
        ndcg=_mean([s.ndcg for s in with_answer]),
        false_abstention=_mean([1.0 if s.abstained else 0.0 for s in with_answer]),
        correct_abstention=_mean([1.0 if s.abstained else 0.0 for s in without]),
        leaks=sum(s.leaked for s in scores),
        latency_mean_ms=round(statistics.fmean(latencies), 2) if latencies else 0.0,
        latency_p95_ms=round(p95, 2),
    )


def summarize_by(scores: Sequence[QuestionScore], attribute: str) -> dict[str, Summary]:
    groups: dict[str, list[QuestionScore]] = {}
    for s in scores:
        groups.setdefault(getattr(s, attribute), []).append(s)
    return {key: summarize(group) for key, group in sorted(groups.items())}
