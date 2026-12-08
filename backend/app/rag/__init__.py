"""Alimentation de la base de connaissances RAG (epic SA-39).

- ``extraction`` (SA-44) : texte des PDF / DOCX, avec titres et sections, documents illisibles signalés ;
- ``chunking`` (SA-45) : découpage en passages cohérents avec les informations de source ;
- ``embeddings`` (SA-45) : représentations vectorielles (modèle multilingue adapté au français) ;
- ``vector_store`` (SA-46) : enregistrement dans pgvector et recherche filtrée (documents publiés et autorisés).
"""
