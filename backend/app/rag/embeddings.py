"""SA-45 — génération des embeddings (représentations vectorielles) des passages et des questions.

Modèle retenu : **BAAI bge-m3** — multilingue (très bon en français, gère aussi l'arabe utile aux questions en
dialecte), vecteurs de **1024 dimensions** (= ``EMBEDDING_DIM`` de la colonne pgvector), 8 192 tokens de contexte,
licence MIT, exécutable en local. Il est servi par Ollama (``ollama pull bge-m3``) via l'API compatible OpenAI
``POST /v1/embeddings`` ; tout serveur compatible (vLLM, Text Embeddings Inference, LM Studio, OpenAI) convient en
changeant ``EMBEDDING_BASE_URL`` / ``EMBEDDING_MODEL``. Comparaison des modèles : docs/rag_ingestion.md.

Les vecteurs sont normalisés (norme 1) : la distance cosinus de pgvector est alors directement comparable.
Le fournisseur ``fake`` (tests, démonstration hors ligne) produit des vecteurs déterministes par hachage des mots :
leur similarité reflète le vocabulaire commun, sans aucun serveur.
"""

import hashlib
import logging
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Protocol

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """Service d'embeddings indisponible, réponse invalide ou dimension inattendue."""


class EmbeddingClient(Protocol):
    model: str
    dimension: int

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def l2_normalize(vector: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0 or math.isnan(norm):
        raise EmbeddingError("Vecteur nul ou invalide renvoyé par le modèle d'embeddings.")
    return [v / norm for v in vector]


class OpenAICompatibleEmbeddings:
    """Client HTTP synchrone vers ``/embeddings`` (format OpenAI), par lots, avec nouvelle tentative."""

    def __init__(
        self,
        base_url: str,
        model: str,
        dimension: int,
        *,
        api_key: str | None = None,
        timeout_s: float = 120.0,
        batch_size: int = 16,
        document_prefix: str = "",
        query_prefix: str = "",
        max_retries: int = 1,
        transport: httpx.BaseTransport | None = None,
    ):
        self.model = model
        self.dimension = dimension
        self.batch_size = batch_size
        self.document_prefix = document_prefix
        self.query_prefix = query_prefix
        self.max_retries = max_retries
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout_s,
                                  transport=transport)

    def close(self) -> None:
        self._http.close()

    def _post(self, texts: list[str]) -> list[list[float]]:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._http.post("/embeddings", json={"model": self.model, "input": texts})
            except httpx.HTTPError as exc:
                last_error = exc
                logger.warning("Embeddings %s : serveur injoignable (%s, tentative %d)", self.model,
                               type(exc).__name__, attempt + 1)
                continue
            if resp.status_code >= 500 or resp.status_code == 429:
                last_error = EmbeddingError(f"HTTP {resp.status_code}")
                logger.warning("Embeddings %s : HTTP %d (tentative %d)", self.model, resp.status_code, attempt + 1)
                continue
            if resp.status_code >= 400:
                raise EmbeddingError(f"Requête d'embeddings refusée (HTTP {resp.status_code}) : modèle "
                                     f"« {self.model} » installé ? (ollama pull {self.model})")
            return self._parse(resp, len(texts))
        raise EmbeddingError("Le service d'embeddings est indisponible.") from last_error

    def _parse(self, resp: httpx.Response, expected: int) -> list[list[float]]:
        try:
            items = sorted(resp.json()["data"], key=lambda item: item.get("index", 0))
            vectors = [item["embedding"] for item in items]
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingError("Réponse d'embeddings illisible.") from exc
        if len(vectors) != expected:
            raise EmbeddingError(f"{len(vectors)} vecteur(s) reçu(s) pour {expected} texte(s).")
        for vector in vectors:
            if len(vector) != self.dimension:
                raise EmbeddingError(
                    f"Le modèle « {self.model} » produit des vecteurs de dimension {len(vector)}, la base attend "
                    f"{self.dimension} (EMBEDDING_DIM) : choisir un modèle de même dimension."
                )
        return [l2_normalize(v) for v in vectors]

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = [self.document_prefix + t for t in texts[start:start + self.batch_size]]
            vectors.extend(self._post(batch))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self._post([self.query_prefix + text])[0]


# Mots trop fréquents pour distinguer deux passages (fournisseur « fake » uniquement).
_STOPWORDS = frozenset(
    "a au aux avec ce ces dans de des du elle en est et il ils la le les leur leurs mais ne nous ou par pas "
    "pour qu que qui sa se ses son sont sur ta te tes ton tu un une vos votre vous y l d s n c j m t".split()
)
_WORD_RE = re.compile(r"[a-z0-9]+")


def _words(text: str) -> list[str]:
    ascii_text = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    words = []
    for word in _WORD_RE.findall(ascii_text):
        if word in _STOPWORDS:
            continue
        if len(word) > 4 and word[-1] in "sx":  # pluriels simples : « frais »/« frai », « tarifs »/« tarif »
            word = word[:-1]
        words.append(word)
    return words


@dataclass
class FakeEmbeddings:
    """Embeddings déterministes par hachage des mots (sans serveur) : tests et démonstration hors ligne."""

    dimension: int = 1024
    model: str = "fake-embeddings-v1"
    fail: bool = False
    calls: list[int] = field(default_factory=list)  # taille de chaque appel (vérifications des tests)

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        for word in _words(text):
            digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimension
            vector[index] += 1.0 if digest[4] & 1 else -1.0
        if not any(vector):
            vector[0] = 1.0
        return l2_normalize(vector)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(len(texts))
        if self.fail:
            raise EmbeddingError("Le service d'embeddings est indisponible.")
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


@lru_cache
def get_embedding_client() -> EmbeddingClient:
    """Client d'embeddings partagé par l'application (dépendance FastAPI, remplaçable dans les tests)."""
    settings = get_settings()
    if settings.embedding_provider == "fake":
        return FakeEmbeddings(dimension=settings.embedding_dim)
    return OpenAICompatibleEmbeddings(
        settings.embedding_base_url,
        settings.embedding_model,
        settings.embedding_dim,
        api_key=settings.embedding_api_key,
        timeout_s=settings.embedding_timeout_s,
        batch_size=settings.embedding_batch_size,
        document_prefix=settings.embedding_document_prefix,
        query_prefix=settings.embedding_query_prefix,
    )
