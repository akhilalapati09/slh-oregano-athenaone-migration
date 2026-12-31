"""An HL7 CDA document (the 6,267 XML notes held in ML.DOCDATA2 - results, reports, outside records) as RTF, so the agent
builds its encounter PDF through the same RTF reader and layout as a typed note (athena takes no XML, 12/30).

    rtf = cda_rtf(xml_bytes)        # CdaUnreadable(reason): XML_UNREADABLE | NON_XML_BODY | XML_TEXT_INCOMPLETE

What it prints, the way a CDA viewer shows it: the title (bold), 'Date: MM/DD/YYYY HH:MM', 'Author: ...', then per section
(nested sections too) its title (bold) and narrative block - paragraphs and line breaks as lines, list items as bullets,
Bold / Italics / Underline style codes kept, and tables as real bordered tables (header row bold and shaded, columns sized
to their text across the 6.5 inch page width, text wrapping inside each cell). Section-level participants (author, subject,
informant) follow their section's text. Then 'Document Details': every CDA header block in document order - the patient
as the document sent it, author, custodian, recipients, participants, service event and performers, the encounter,
authenticators - each as 'Field: value' lines (names, addresses, phones, times, coded values' display names, any other
text). Coded entries (<entry>) are not printed: they are the machine-coded copy of the narrative, as in any CDA viewer.

Completeness (user 12/31: not a single character may be lost): after building, every text node of the document outside
the coded entries is looked up, in order, in the text rtf_reader reads back from the RTF; one missing -> CdaUnreadable
XML_TEXT_INCOMPLETE and no PDF is made. Standard library only (no new package on the client machine);
a DOCTYPE / ENTITY declaration is refused before parsing, so entity expansion can never run. Pure: no logging - the text is
patient data."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from oregon_sync.agent.rtf_reader import Paragraph, read_rtf

NS = "{urn:hl7-org:v3}"
PAGE_TWIPS = 9360                                     # 6.5 inch between the 1 inch margins of the print
EM_TWIPS, CELL_PAD_TWIPS = 180, 216            # Arial 9 pt (table text); the cell gap both sides + a bold header's room
MAX_WORD_TWIPS, MAX_TEXT_TWIPS = 2880, 4320    # a longer word (a URL) wraps inside 2 inches; text weighs at most 3 inches
HEAD = "{\\rtf1\\ansi\\deff0{\\fonttbl{\\f0\\fswiss Arial;}}{\\colortbl;\\red221\\green221\\blue221;}\\uc1\n"
TITLE, HEADING = "\\pard\\sa80\\f0\\fs24\\b ", "\\pard\\sb200\\sa60\\f0\\fs22\\b "
TEXT, BULLET, CELL = "\\pard\\f0\\fs20 ", "\\pard\\li360\\fi-200\\f0\\fs20 ", "\\pard\\intbl\\f0\\fs18 "
CELL_BORDERS = "\\clbrdrt\\brdrs\\brdrw10\\clbrdrl\\brdrs\\brdrw10\\clbrdrb\\brdrs\\brdrw10\\clbrdrr\\brdrs\\brdrw10"
STYLES = {"bold": "\\b", "italics": "\\i", "underline": "\\ul"}
BLOCK, SUB_BLOCK, FIELD = "\\pard\\sb120\\f0\\fs20\\b ", "\\pard\\li180\\sb40\\f0\\fs20\\i ", "\\pard\\li360\\f0\\fs20 "
# root elements that only carry codes / ids in attributes, or are printed elsewhere (title, body)
HEADER_SKIP = frozenset({"realmCode", "typeId", "templateId", "id", "code", "title", "effectiveTime", "confidentialityCode",
                         "languageCode", "setId", "versionNumber", "component"})
SECTION_SKIP = frozenset({"templateId", "id", "code", "title", "text", "confidentialityCode", "languageCode", "entry",
                          "component"})
BLOCK_LABELS = {"recordTarget": "Patient (as sent in the document)", "author": "Author", "dataEnterer": "Data Enterer",
                "informant": "Informant", "custodian": "Custodian", "informationRecipient": "Information Recipient",
                "legalAuthenticator": "Legal Authenticator", "authenticator": "Authenticator", "participant": "Participant",
                "inFulfillmentOf": "In Fulfillment Of", "documentationOf": "Documentation Of",
                "relatedDocument": "Related Document", "authorization": "Authorization", "componentOf": "Encounter",
                "subject": "Subject"}
SUB_BLOCKS = {"performer": "Performer", "encounterParticipant": "Encounter Participant", "responsibleParty": "Responsible Party",
              "guardian": "Guardian", "languageCommunication": "Language", "providerOrganization": "Provider Organization",
              "birthplace": "Birthplace", "serviceEvent": "Service Event", "order": "Order", "parentDocument": "Parent Document",
              "consent": "Consent"}
ORGANIZATIONS = frozenset({"representedOrganization", "scopingOrganization", "receivedOrganization", "wholeOrganization",
                           "serviceProviderOrganization", "providerOrganization", "representedCustodianOrganization"})
CODE_LABELS = {"code": "Type", "functionCode": "Role", "administrativeGenderCode": "Gender", "raceCode": "Race",
               "ethnicGroupCode": "Ethnicity", "languageCode": "Language", "maritalStatusCode": "Marital Status",
               "religiousAffiliationCode": "Religion", "priorityCode": "Priority", "modeCode": "Mode"}
TIMES = {"time": "Time", "effectiveTime": "Time", "birthTime": "Date of Birth"}
TELECOM = {"tel": "Phone", "fax": "Fax", "mailto": "Email", "http": "Web", "https": "Web"}
_SPACE = re.compile(r"\s+")


class CdaUnreadable(ValueError):
    """Not a readable CDA document; str(exc) is the stable reason code."""


def _local(element: ET.Element) -> str:
    return element.tag.replace(NS, "") if isinstance(element.tag, str) else ""


def _line(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def _escape(text: str) -> str:
    out = []
    for char in text:
        if char in "\\{}":
            out.append("\\" + char)
        elif ord(char) < 128:
            out.append(char)
        else:
            units = char.encode("utf-16-le")
            for n in range(0, len(units), 2):
                code = int.from_bytes(units[n:n + 2], "little")
                out.append(f"\\u{code - 65536 if code > 32767 else code}?")
    return "".join(out)


class _Writer:
    """RTF of a narrative block. In a table cell (cell=True) a break is a line break inside the cell and a nested table is
    flattened to 'cell | cell' lines."""

    def __init__(self, pard: str = TEXT, cell: bool = False) -> None:
        self.out: list[str] = []
        self.pard, self.cell = pard, cell
        self._open = False                            # the paragraph has text
        self._space = False

    def text(self, text: str | None) -> None:
        text = _SPACE.sub(" ", text or "")
        if not text:
            return
        core = text.strip()
        if text[0] == " " and self._open:
            self._space = True
        if core:
            if not self._open and not (self.cell and self.out):     # a cell is one paragraph: its lines are line breaks
                self.out.append(self.pard)
            self.out.append((" " if self._space else "") + _escape(core))
            self._open, self._space = True, False
        if text[-1] == " " and self._open:
            self._space = True

    def end(self) -> None:
        if self._open:
            self.out.append("\\line " if self.cell else "\\par\n")
        self._open = self._space = False

    def walk(self, element: ET.Element) -> None:
        self.text(element.text)
        for child in element:
            name = _local(child)
            if name == "br":
                self.end()
            elif name in ("paragraph", "footnote", "caption"):
                self.end()
                self._styled(child, "\\b" if name == "caption" else "")
                self.end()
            elif name == "list":
                self.end()
                self._list(child)
            elif name == "table":
                self.end()
                self._flat_table(child) if self.cell else self.out.append(_table(child))
            else:                                     # content, sub, sup, linkHtml ...: inline
                codes = "".join(STYLES.get(s.strip().lower(), "") for s in child.get("styleCode", "").split())
                self._styled(child, codes)
            self.text(child.tail)

    def _styled(self, element: ET.Element, codes: str) -> None:
        if not codes:
            self.walk(element)
            return
        self.out.append("{" + codes + " ")
        self.walk(element)
        self.out.append("}")

    def _list(self, element: ET.Element) -> None:
        pard = self.pard
        if not self.cell:
            self.pard = BULLET
        for item in element.findall(f"{NS}item"):
            self.text("\u2022 ")
            self.walk(item)
            self.end()
        self.pard = pard

    def _flat_table(self, element: ET.Element) -> None:
        for row in element.iter(f"{NS}tr"):
            cells = [_line("".join(c.itertext())) for c in row if _local(c) in ("th", "td")]
            if any(cells):
                self.text(" | ".join(cells))
                self.end()

    def rtf(self) -> str:
        return "".join(self.out)


def _cell_rtf(cell: ET.Element, head: bool) -> str:
    writer = _Writer(CELL, cell=True)
    writer.walk(cell)
    body = writer.rtf()
    while body.endswith("\\line "):
        body = body[: -len("\\line ")]
    body = body or CELL
    return ("{\\b " + body + "}" if head else body) + "\\cell "


def _text_twips(text: str) -> int:
    """About how wide Arial 9 pt prints the text (Arial's average widths per kind of character)."""
    em = sum(0.72 if c.isupper() else 0.56 if c.isdigit() else 0.5 if c.isalpha() else 0.28 for c in text)
    return round(em * EM_TWIPS)


def _span(cell: ET.Element) -> int:
    value = cell.get("colspan", "1")
    return max(1, int(value)) if value.isdigit() else 1


def _widths(grid: list[list[ET.Element]]) -> list[int]:
    """Twips per column: never narrower than its longest word (so a date or a code does not break), the rest of the page
    width shared by how long each column's text is."""
    columns = max(sum(_span(c) for c in row) for row in grid)
    longest, floor = [0] * columns, [CELL_PAD_TWIPS] * columns
    for row in grid:
        at = 0
        for cell in row:
            if _span(cell) == 1 and at < columns:
                text = _line("".join(cell.itertext()))
                longest[at] = max(longest[at], min(_text_twips(text), MAX_TEXT_TWIPS))
                widest_word = max((_text_twips(w) for w in text.split()), default=0)
                floor[at] = max(floor[at], min(widest_word, MAX_WORD_TWIPS) + CELL_PAD_TWIPS)
            at += _span(cell)
    if sum(floor) >= PAGE_TWIPS:
        widths = [PAGE_TWIPS * f // sum(floor) for f in floor]
    else:
        weights = [n + 2 * CELL_PAD_TWIPS for n in longest]
        fixed: set[int] = set()
        while True:                                   # share the room; a column held at its floor drops out of the share
            free = [n for n in range(columns) if n not in fixed]
            room = PAGE_TWIPS - sum(floor[n] for n in fixed)
            share = {n: room * weights[n] // sum(weights[k] for k in free) for n in free}
            short = [n for n in free if share[n] < floor[n]]
            if not short:
                widths = [share.get(n, floor[n]) for n in range(columns)]
                break
            fixed.update(short)
    widths[widths.index(max(widths))] += PAGE_TWIPS - sum(widths)
    return widths


def _table(element: ET.Element) -> str:
    out = []
    caption = element.find(f"{NS}caption")
    if caption is not None and _line("".join(caption.itertext())):
        out.append(TEXT + "\\b " + _escape(_line("".join(caption.itertext()))) + "\\b0\\par\n")
    head_rows = {id(r) for part in element.findall(f"{NS}thead") for r in part.iter(f"{NS}tr")}
    grid = [[c for c in row if _local(c) in ("th", "td")] for row in element.iter(f"{NS}tr")]
    rows = [(row, cells) for row, cells in zip(element.iter(f"{NS}tr"), grid, strict=True) if cells]
    if not rows:
        return "".join(out)
    widths = _widths([cells for _row, cells in rows])
    edges = [sum(widths[: n + 1]) for n in range(len(widths))]
    for row, cells in rows:
        head = id(row) in head_rows or all(_local(c) == "th" for c in cells)
        defs, at = [], 0
        for n, cell in enumerate(cells):
            at = len(edges) if n == len(cells) - 1 else min(at + _span(cell), len(edges))
            defs.append(CELL_BORDERS + ("\\clcbpat1" if head else "") + f"\\cellx{edges[at - 1]}")
        out.append("\\trowd\\trgaph72\\trleft0" + "".join(defs) + "\n")
        out.append("".join(_cell_rtf(c, head) for c in cells) + "\\row\n")
    out.append("\\pard\n")
    return "".join(out)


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
    parts = [p.text or "" for tag in ("prefix", "given", "family", "suffix") for p in name.findall(f"{NS}{tag}")]
    return _line(" ".join(parts)) or _line("".join(name.itertext()))


def _heading(element: ET.Element | None, pard: str) -> str:
    text = _line("".join(element.itertext())) if element is not None else ""
    return pard + _escape(text) + "\\b0\\par\n" if text else ""


def _label(tag: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", " ", tag).capitalize()


def _field(label: str, value: str) -> str:
    return FIELD + "{\\b " + _escape(label) + ":} " + _escape(value) + "\\par\n" if _line(value) else ""


def _time(element: ET.Element) -> str:
    value = element.get("value", "")
    return _when(value) or value


def _telecom(element: ET.Element) -> str:
    value = element.get("value", "")
    scheme, _, rest = value.partition(":")
    return _field(TELECOM.get(scheme.lower(), "Contact"), rest if scheme.lower() in TELECOM else value)


class _Details:
    """'Field: value' lines of a header block, in document order; every text node of the block is printed."""

    def __init__(self) -> None:
        self.out: list[str] = []

    def block(self, element: ET.Element, label: str) -> None:
        self.out.append(BLOCK + _escape(label) + "\\b0\\par\n")
        self._own(element)
        self.walk(element)

    def _own(self, element: ET.Element, label: str = "Text") -> None:
        if element.text and _line(element.text):
            self.out.append(_field(label, element.text))

    def walk(self, element: ET.Element) -> None:
        parent = _local(element)
        for child in element:
            tag = _local(child)
            if tag == "name":
                label = "Organization" if parent in ORGANIZATIONS else "Location" if parent == "location" else "Name"
                self.out.append(_field(label, " ".join(child.itertext())))
            elif tag == "addr":
                self.out.append(_field("Address", " ".join(child.itertext())))
            elif tag == "telecom":
                self.out.append(_telecom(child))
                self._own(child)
            elif tag in TIMES:
                low, high = child.find(f"{NS}low"), child.find(f"{NS}high")
                if low is not None or high is not None:
                    span = " - ".join(_time(t) for t in (low, high) if t is not None and _time(t))
                    self.out.append(_field("Period", span))
                else:
                    self.out.append(_field(TIMES[tag], _time(child)))
                self._own(child)
                self.walk(child)
            elif tag in SUB_BLOCKS:
                self.out.append(SUB_BLOCK + _escape(SUB_BLOCKS[tag]) + "\\i0\\par\n")
                self._own(child)
                self.walk(child)
            else:
                if child.get("displayName"):
                    self.out.append(_field(CODE_LABELS.get(tag, _label(tag)), child.get("displayName", "")))
                self._own(child, _label(tag))
                self.walk(child)
            if child.tail and _line(child.tail):
                self.out.append(_field("Text", child.tail))

    def rtf(self) -> str:
        return "".join(self.out)


def _has_content(element: ET.Element) -> bool:
    return bool(_line("".join(element.itertext()))) or any(
        e.get("displayName") or (_local(e) in ("telecom", *TIMES, "low", "high") and e.get("value")) for e in element.iter())


def _document_details(root: ET.Element) -> str:
    blocks = [e for e in root if _local(e) not in HEADER_SKIP and _has_content(e)]
    if not blocks:
        return ""
    details = _Details()
    for element in blocks:
        details.block(element, BLOCK_LABELS.get(_local(element), _label(_local(element))))
    return HEADING + "Document Details\\b0\\par\n" + details.rtf()


def _text_nodes(element: ET.Element) -> list[str]:
    """Every non-blank text node of the element, document order, whitespace removed; coded entries left out."""
    out = ["".join(element.text.split())] if element.text and element.text.strip() else []
    for child in element:
        if _local(child) != "entry":
            out += _text_nodes(child)
        if child.tail and child.tail.strip():
            out.append("".join(child.tail.split()))
    return out


def _expected(root: ET.Element) -> list[str]:
    """The document's readable text in the order the RTF prints it: title, the body sections, then the header blocks."""
    title = root.find(f"{NS}title")
    out = _text_nodes(title) if title is not None else []
    body = root.find(f"{NS}component/{NS}structuredBody")
    if body is not None:
        out += _text_nodes(body)
    for element in root:
        if _local(element) not in ("title", "component"):
            out += _text_nodes(element)
    return out


def _printed(rtf: str) -> str:
    texts = []
    for block in read_rtf(rtf):
        paragraphs = [block] if isinstance(block, Paragraph) else [p for c in block.cells for p in c.paragraphs]
        texts += [p.text for p in paragraphs]
    return "".join("".join(texts).split())


def _check_complete(root: ET.Element, rtf: str) -> None:
    printed, at = _printed(rtf), 0
    for node in _expected(root):
        found = printed.find(node, at)
        if found < 0:
            raise CdaUnreadable("XML_TEXT_INCOMPLETE")
        at = found + len(node)


def _section(section: ET.Element, out: list[str]) -> None:
    out.append(_heading(section.find(f"{NS}title"), HEADING))
    text = section.find(f"{NS}text")
    if text is not None:
        writer = _Writer()
        writer.walk(text)
        writer.end()
        out.append(writer.rtf())
    extra = [e for e in section if _local(e) not in SECTION_SKIP and _has_content(e)]
    if extra:
        found = _Details()
        for element in extra:
            found.block(element, BLOCK_LABELS.get(_local(element), _label(_local(element))))
        out.append(found.rtf())
    for inner in section.findall(f"{NS}component/{NS}section"):
        _section(inner, out)


def cda_rtf(data: bytes) -> str:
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
    out = [HEAD, _heading(root.find(f"{NS}title"), TITLE)]
    time = root.find(f"{NS}effectiveTime")
    if time is not None and _when(time.get("value", "")):
        out.append(TEXT + _escape(f"Date: {_when(time.get('value', ''))}") + "\\par\n")
    if author := _author(root):
        out.append(TEXT + _escape(f"Author: {author}") + "\\par\n")
    for section in root.findall(f"{NS}component/{NS}structuredBody/{NS}component/{NS}section"):
        _section(section, out)
    out.append(_document_details(root))
    rtf = "".join(out) + "}"
    _check_complete(root, rtf)
    return rtf
