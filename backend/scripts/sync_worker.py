"""SA-49 — Worker de synchronisation automatique documents officiels -> base vectorielle.

Tourne en arrière-plan (service ``sync-worker`` de docker-compose) : toutes les ``SYNC_WORKER_INTERVAL_S``
secondes, il lit les changements de documents en attente (SA-48), crée les traitements correspondants et les
exécute (extraction, découpage, embeddings, mise à jour de pgvector). Chaque traitement est suivi dans
``sync_jobs`` (pending -> running -> succeeded / partial / failed) et consultable via
GET /api/v1/synchronisation/traitements.

Usage :
    python -m scripts.sync_worker            # boucle infinie (arrêt : Ctrl+C ou docker compose stop)
    python -m scripts.sync_worker --once     # un seul passage (démo, tâche planifiée)
"""

import argparse
import logging
import signal
import threading

from app.core.config import get_settings
from app.core.database import get_db
from app.core.storage import get_document_storage
from app.rag.embeddings import get_embedding_client
from app.services.synchronisation import run_pending

logger = logging.getLogger("smartcampus.sync_worker")
_stop = threading.Event()


def run_once() -> None:
    settings = get_settings()
    db = next(get_db())
    try:
        report = run_pending(db, storage=get_document_storage(), embedder=get_embedding_client(),
                             max_jobs=settings.sync_worker_batch_size)
    finally:
        db.close()
    if report.jobs_created or report.results:
        logger.info("Synchronisation : %d traitement(s) créé(s), %d terminé(s), %d échoué(s).",
                    report.jobs_created, report.succeeded, report.failed)
        for result in report.results:
            if result.status == "failed":
                logger.warning("Traitement %d (document %d) échoué : %s",
                               result.job_id, result.document_id, result.error)


def main() -> None:
    parser = argparse.ArgumentParser(description="Synchronisation automatique documents -> base vectorielle")
    parser.add_argument("--once", action="store_true", help="un seul passage puis arrêt")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s")

    if args.once:
        run_once()
        return

    interval = get_settings().sync_worker_interval_s
    signal.signal(signal.SIGTERM, lambda *_: _stop.set())
    logger.info("Worker de synchronisation démarré (intervalle : %d s).", interval)
    try:
        while not _stop.is_set():
            try:
                run_once()
            except Exception:  # base momentanément indisponible... : on journalise et on réessaie au prochain tour
                logger.exception("Passage de synchronisation interrompu, nouvelle tentative dans %d s.", interval)
            _stop.wait(interval)
    except KeyboardInterrupt:
        pass
    logger.info("Worker de synchronisation arrêté.")


if __name__ == "__main__":
    main()