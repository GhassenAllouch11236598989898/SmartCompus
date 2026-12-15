"""SA-42 — stockage des fichiers importés (documents officiels PDF / DOCX).

Les fichiers sont rangés hors de la base, par empreinte SHA-256 (stockage « adressé par contenu ») :

    <DOCUMENTS_STORAGE_DIR>/<2 premiers caractères du hash>/<hash>.<pdf|docx>

- le nom donné par l'utilisateur n'entre jamais dans le chemin (aucune traversée de répertoire possible) ;
- un même contenu n'est écrit qu'une fois ; l'écriture est atomique (fichier temporaire puis renommage) ;
- à la relecture, le SHA-256 est recalculé : un fichier modifié ou abîmé sur le disque est détecté.

PostgreSQL conserve les informations du fichier (table ``source_documents``) et le lien vers lui :
``uri = "storage://<clé>"`` et ``content_hash = SHA-256``.

SA-70 — les pièces des demandes d'équivalence (documents **privés** du candidat) utilisent la même classe, avec un
autre répertoire racine (``EQUIVALENCE_STORAGE_DIR``, jamais lu par l'indexation RAG) et un espace de noms par demande
(``<espace>/<2 caractères>/<hash>.<pdf|docx>``) : deux candidats qui déposent le même fichier ont chacun leur copie.
"""

import contextlib
import enum
import hashlib
import io
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.core.config import get_settings

URI_PREFIX = "storage://"
_KEY_PATTERN = re.compile(r"(?:[a-z0-9][a-z0-9_-]{0,63}/)?[0-9a-f]{2}/[0-9a-f]{64}\.(?:pdf|docx)")
_NAMESPACE_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class DocumentFormat(str, enum.Enum):
    pdf = "pdf"
    docx = "docx"


MIME_TYPES: dict[DocumentFormat, str] = {
    DocumentFormat.pdf: "application/pdf",
    DocumentFormat.docx: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class StorageError(Exception):
    """Erreur de stockage (clé invalide, fichier absent ou altéré)."""


class StoredFileMissingError(StorageError):
    pass


class StoredFileCorruptedError(StorageError):
    pass


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def detect_format(data: bytes) -> DocumentFormat | None:
    """Type réel du fichier d'après son contenu (signature), jamais d'après l'extension ou le type annoncé."""
    if b"%PDF-" in data[:1024]:  # la norme PDF tolère quelques octets avant l'en-tête
        return DocumentFormat.pdf
    if data[:4] == b"PK\x03\x04":  # DOCX = archive ZIP Office Open XML contenant word/document.xml
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = set(archive.namelist())
        except (zipfile.BadZipFile, ValueError):
            return None
        if {"[Content_Types].xml", "word/document.xml"} <= names:
            return DocumentFormat.docx
    return None


def key_from_uri(uri: str | None) -> str | None:
    """Clé de stockage d'un document, ou None s'il n'a pas de fichier importé (ex. documents DEMO du seed)."""
    if uri and uri.startswith(URI_PREFIX):
        return uri[len(URI_PREFIX):]
    return None


@dataclass(frozen=True)
class StoredFile:
    key: str
    uri: str
    sha256: str
    size_bytes: int


class LocalDocumentStorage:
    """Stockage sur disque local (volume Docker ``documents_data`` en conteneur)."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        if not _KEY_PATTERN.fullmatch(key or ""):
            raise StorageError("Clé de stockage invalide.")
        return self.root / key

    def save(self, data: bytes, fmt: DocumentFormat, *, namespace: str | None = None) -> StoredFile:
        digest = sha256_hex(data)
        key = f"{digest[:2]}/{digest}.{fmt.value}"
        if namespace is not None:
            if not _NAMESPACE_PATTERN.fullmatch(namespace):
                raise StorageError("Espace de noms de stockage invalide.")
            key = f"{namespace}/{key}"
        path = self._path(key)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".upload-", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, path)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp_name)
                raise
        return StoredFile(key=key, uri=URI_PREFIX + key, sha256=digest, size_bytes=len(data))

    def read(self, key: str, *, expected_sha256: str | None = None) -> bytes:
        path = self._path(key)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            raise StoredFileMissingError("Fichier introuvable dans le stockage.") from None
        if expected_sha256 is not None and sha256_hex(data) != expected_sha256:
            raise StoredFileCorruptedError("Le fichier stocké ne correspond plus à son empreinte SHA-256.")
        return data

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()


@lru_cache
def get_document_storage() -> LocalDocumentStorage:
    """Stockage partagé par l'application (dépendance FastAPI, remplaçable dans les tests)."""
    return LocalDocumentStorage(get_settings().documents_storage_dir)


@lru_cache
def get_equivalence_storage() -> LocalDocumentStorage:
    """SA-70 — stockage PRIVÉ des pièces d'équivalence des candidats (séparé des documents officiels / RAG)."""
    return LocalDocumentStorage(get_settings().equivalence_storage_dir)
