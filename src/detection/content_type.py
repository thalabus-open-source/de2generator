"""Content type detection for checkpointing strategies."""

import re


# HTML semantic elements that trigger a checkpoint
HTML_CHECKPOINT_TAGS = {"p", "li", "tr", "div"}

# Regex for detecting closing tags
RE_CLOSING_TAG = re.compile(r'</[a-zA-Z][^>]*>')

# A tag that has started but not yet ended; the length cap keeps a stray "a<b" from blocking forever
_RE_OPEN_TAG_AT_END = re.compile(r'<[A-Za-z/][^<>]{0,1000}\Z')


def ends_inside_tag(text: str) -> bool:
    """True when text stops in the middle of an XML/HTML tag (no closing '>' yet)."""
    return _RE_OPEN_TAG_AT_END.search(text) is not None


def detect_content_type(text: str) -> str:
    """Infer the output format from the first non-whitespace characters.
    
    Returns one of: "json", "xml", "html", "text".
    
    HTML detection includes explicit DOCTYPE/html tags AND common HTML-only tags
    like <h1>, <h2>, <p>, <div class>, <body>, etc. (to catch HTML that starts
    with semantic tags instead of wrappers).
    
    Args:
        text: Text to analyze
    
    Returns:
        Content type string: "json", "xml", "html", or "text"
    """
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        return "json"
    lower_stripped = stripped.lower()
    if lower_stripped.startswith(("<!doctype html", "<html", "<body")):
        return "html"
    # Catch HTML-specific semantic tags (h1-h6, p, div class, section, article, etc.)
    if lower_stripped.startswith(("<h1", "<h2", "<h3", "<h4", "<h5", "<h6",
                                  "<p>", "<p ", "<div", "<section", "<article",
                                  "<main", "<header", "<footer", "<nav",
                                  "<ul", "<ol", "<table")):
        return "html"
    if stripped.startswith("<"):
        return "xml"
    return "text"
