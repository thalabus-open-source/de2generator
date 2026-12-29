"""Mini RAG over the synthetic stories in data/ (Chroma, local embedding)."""

from .common import RagError
from .search import handle_request, search, warm_up

__all__ = ["RagError", "handle_request", "search", "warm_up"]
