"""Mini-RAG über die synthetischen Geschichten in data/ (Chroma, lokales Embedding)."""

from .common import RagError
from .search import handle_request, search, warm_up

__all__ = ["RagError", "handle_request", "search", "warm_up"]
