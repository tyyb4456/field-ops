from __future__ import annotations

# The configured model and vector column are deliberately coupled. Changing
# either requires a new migration and re-embedding of every document.
EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMENSIONS = 768

__all__ = ["EMBEDDING_DIMENSIONS", "EMBEDDING_MODEL"]
