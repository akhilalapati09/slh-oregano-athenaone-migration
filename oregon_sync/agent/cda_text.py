"""An HL7 CDA document (the 6,267 XML notes held in ML.DOCDATA2 - results, reports, outside records) as readable text,
so the agent builds its encounter PDF the same way as for a typed note (athena takes no XML, 12/30).

    text = cda_text(xml_bytes)      # CdaUnreadable("XML_UNREADABLE" | "NON_XML_BODY") when it is not a readable CDA

Output: the title, 'Date: MM/DD/YYYY HH:MM', 'Author: ...', then per section (nested sections too) a blank line, the
section title and its narrative block: paragraphs and line breaks as lines, list items as '- item', table rows as
'cell | cell' (caption first, header row first). Whitespace inside a line is collapsed. The patient block of the CDA
header is left out: the PDF header already prints the patient from the EHR. Standard library only (no new package on the
client machine); a DOCTYPE / ENTITY declaration is refused before parsing, so entity expansion can never run. Pure: no
logging - the text is patient data."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

NS = "{urn:hl7-org:v3}"
BLOCKS = frozenset({"paragraph", "footnote", "caption"})
_SPACE = re.compile(r"\s+")


class CdaUnreadable(ValueError):
    """Not a readable CDA document; str(exc) is the stable reason code."""


def _local(element: ET.Element) -> str:
    return element.tag.replace(NS, "") if isinstance(element.tag, str) else ""


def _line(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


class _Narrative:
    """The lines of one section <text> block."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self._buffer: list[str] = []

    def flush(self) -> None:
        line = _line("".join(self._buffer))
        if line:
            self.lines.append(line)
        self._buffer = []

    def walk(self, element: ET.Element) -> None:
        self._buffer.append(element.text or "")
        for child in element:
            name = _local(child)
            if name == "br":
                self.flush()
            elif name in BLOCKS:
                self.flush()
                self.walk(child)
                self.flush()
            elif name == "list":
                self.flush()
                self._list(child)
            elif name == "table":
                self.flush()
                self._table(child)
            else:                                         # content, sub, sup, linkHtml ...: inline
                self.walk(child)
            self._buffer.append(child.tail or "")

    def _list(self, element: ET.Element) -> None:
        for item in element.findall(f"{NS}item"):
            inner = _Narrative()
            inner.walk(item)
            inner.flush()
            self.lines.extend(("- " if n == 0 else "  ") + line for n, line in enumerate(inner.lines))

    def _table(self, element: ET.Element) -> None:
        caption = element.find(f"{NS}caption")
        if caption is not None:
            self.lines.append(_line("".join(caption.itertext())))
        for row in element.iter(f"{NS}tr"):
            cells = [_line("".join(cell.itertext())) for cell in row if _local(cell) in ("th", "td")]
            if any(cells):
                self.lines.append(" | ".join(cells))


def _when(value: str) -> str:
    digits = value[:12]
    if len(digits) < 8 or not digits.isdigit():
        return ""
    date = f"{digits[4:6]}/{digits[6:8]}/{digits[:4]}"
    return f"{date} {digits[8:10]}:{digits[10:12]}" if len(digits) == 12 else date


def _author(root: ET.Element) -> str:
    name = root.find(f"{NS}author/{NS}assignedAuthor/{NS}assignedPerson/{NS}name")
    if name is None:
        return ""
    parts = [*(p.text or "" for p in name.findall(f"{NS}prefix")), *(p.text or "" for p in name.findall(f"{NS}given")),
             *(p.text or "" for p in name.findall(f"{NS}family")), *(p.text or "" for p in name.findall(f"{NS}suffix"))]
    return _line(" ".join(parts)) or _line("".join(name.itertext()))


def _section(section: ET.Element, out: list[str]) -> None:
    out.append("")
    title = section.find(f"{NS}title")
    if title is not None and _line("".join(title.itertext())):
        out.append(_line("".join(title.itertext())))
    text = section.find(f"{NS}text")
    if text is not None:
        narrative = _Narrative()
        narrative.walk(text)
        narrative.flush()
        out.extend(narrative.lines)
    for inner in section.findall(f"{NS}component/{NS}section"):
        _section(inner, out)


def cda_text(data: bytes) -> str:
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise CdaUnreadable("XML_UNREADABLE")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise CdaUnreadable("XML_UNREADABLE") from None
    if root.tag != f"{NS}ClinicalDocument":
        raise CdaUnreadable("XML_UNREADABLE")
    if root.find(f"{NS}component/{NS}nonXMLBody") is not None:
        raise CdaUnreadable("NON_XML_BODY")
    out: list[str] = []
    title = root.find(f"{NS}title")
    if title is not None and _line("".join(title.itertext())):
        out.append(_line("".join(title.itertext())))
    time = root.find(f"{NS}effectiveTime")
    if time is not None and _when(time.get("value", "")):
        out.append(f"Date: {_when(time.get('value', ''))}")
    if author := _author(root):
        out.append(f"Author: {author}")
    for section in root.findall(f"{NS}component/{NS}structuredBody/{NS}component/{NS}section"):
        _section(section, out)
    return "\n".join(out) + "\n"
