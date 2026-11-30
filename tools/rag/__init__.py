"""Mini-RAG über die synthetischen Geschichten in data/ (Chroma, lokales Embedding)."""

from .common import RagError
from .search import search

__all__ = ["RagError", "search"]
