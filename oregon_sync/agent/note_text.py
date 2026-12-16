"""The readable text of a stored athenaFlow note, for the encounter JSON (agent and operator tools use this one copy)."""
from __future__ import annotations

from striprtf.striprtf import rtf_to_text

RTF_START = "{\\rtf"


def rtf_end(raw: str, start: int) -> int:
    """Index just past the brace that closes the RTF group opened at start (end of text when it never closes)."""
    depth, i = 0, start
    while i < len(raw):
        ch = raw[i]
        if ch == "\\":
            i += 2                      # escaped character (\{ \} \\) or the first letter of a control word
            continue
        depth += (ch == "{") - (ch == "}")
        i += 1
        if depth == 0:
            return i
    return len(raw)


def note_text(raw: str) -> str:
    """The readable text of a stored note: every RTF group converted by striprtf (a note may start with a plain header
    line before its RTF body - 12/08), the plain text around them kept as it is."""
    out, pos = [], 0
    while (start := raw.find(RTF_START, pos)) >= 0:
        end = rtf_end(raw, start)
        before = raw[pos:start]
        if before.strip() and not before.endswith("\n"):
            before += "\n"                # an RTF body starts a new line; without it two words (or a heading) are glued
        out += [before, rtf_to_text(raw[start:end], errors="ignore")]
        pos = end
    return "".join(out) + raw[pos:]
