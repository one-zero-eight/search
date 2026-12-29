"""Clean partial Markdown for streamed website answers."""

import re


REF_GROUP = re.compile(r"\[\s*m\d+(?:\s*[,;]\s*m\d+)*\s*\]")
PARTIAL_REF = re.compile(r"\[[m\d,;\s]*$")
PARTIAL_IMAGE = re.compile(r"!\[[^\]\n]*(?:\]\([^)\s]*)?$")
# an unfinished tag at the end of a streamed answer ("<call_api_t"), which may be tool call markup
PARTIAL_TAG = re.compile(r"<[^<>\s]*$")


def partial_text(text: str) -> str:
    """Hide unnumbered source refs, unfinished refs, an unfinished picture and an unfinished tag in streamed website answers."""
    return PARTIAL_TAG.sub("", PARTIAL_IMAGE.sub("", PARTIAL_REF.sub("", REF_GROUP.sub("", text)))).strip()
