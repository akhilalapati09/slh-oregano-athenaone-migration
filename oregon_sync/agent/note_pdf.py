"""Encounter PDF in the layout of the athenaFlow print, made without Word so it can run unattended on the client machine.

    PdfRenderer(dt.date.today()).render(page, Path("x.pdf"))     # page: note_page.Page

rtf_reader reads the stored note, Layout places every line, reportlab writes the file. All positions, sizes and line heights
are measured on real athenaFlow prints (5 prints, 12/16): US Letter, 1 inch margins, Arial / Courier New 10 pt.
Uses the Windows fonts; Arial and Courier New must be there (check_fonts), another font that is missing prints as Arial.
Output is PHI; nothing is logged here."""
from __future__ import annotations

import datetime as dt
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import NamedTuple

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from oregon_sync.agent.note_page import Page
from oregon_sync.agent.rtf_reader import BLACK, Block, Cell, Color, Paragraph, Run, TableRow, ends_with_par, read_rtf

PRACTICE = "Oregon Neurology Associates"
WIDTH, HEIGHT = 612, 792
LEFT, RIGHT, TOP, BOTTOM = 72, 539.9, 125.64, 721.9
WRAP = 539                                            # the last point a word may reach (prints: 538.3 fits, 539.4 wraps)
CHART_X = 288
UNIT = 0.12                                           # the print puts every line on a whole number of these
TAB = 36                                              # default tab stops
THIN = 0.48
PRINTED_SIZE = {10: 9.94, 11: 11.02, 12: 11.98}       # what the print driver makes of the font size
RULE = "_" * 72
FONT_FOLDER = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
FAMILIES = {"Arial": ("arial", "arialbd", "ariali", "arialbi"), "Courier New": ("cour", "courbd", "couri", "courbi"),
            "Times New Roman": ("times", "timesbd", "timesi", "timesbi"),
            "Calibri": ("calibri", "calibrib", "calibrii", "calibriz"),
            "Verdana": ("verdana", "verdanab", "verdanai", "verdanaz"), "Tahoma": ("tahoma", "tahomabd", "tahoma", "tahomabd")}
REQUIRED = ("Arial", "Courier New")
SYMBOLS = "seguisym"                                  # Segoe UI Symbol: characters the text fonts do not have
STYLES = ("", "-B", "-I", "-BI")
# (above, below) the baseline in UNITs, as measured; and per point of size for everything else
MEASURED = {("Arial", 9.94): (78, 17), ("Arial-B", 9.94): (81, 18), ("Arial-B", 11.98): (97, 21), ("Courier New", 9.94): (67, 21)}
HEIGHTS = {"Arial": (0.9416, 0.2052), "Arial-B": (0.9688, 0.2173), "Courier New": (0.809, 0.2535),
           "Times New Roman": (0.933, 0.216), "Calibri": (0.952, 0.269), "Verdana": (1.005, 0.21), "Tahoma": (1.0, 0.207)}
REPLACED = {"\u2011": "-", "\u2002": " ", "\u2003": " "}
UNKNOWN = "\u25a1"


class FontsMissing(RuntimeError):
    """FONT_MISSING:<file>: a font every print needs is not on this machine."""


class Text(NamedTuple):
    x: float
    y: float                                          # baseline, from the top of the page
    text: str
    font: str
    size: float
    color: Color = BLACK
    space: float = 0                                  # added to every space (justified text)


class Line(NamedTuple):
    x1: float
    y1: float
    x2: float
    y2: float
    color: Color = BLACK


class Fill(NamedTuple):
    x: float
    y: float
    width: float
    height: float
    color: Color


Op = Text | Line | Fill


class _Char(NamedTuple):
    char: str
    font: str
    size: float
    run: Run


class _LaidLine(NamedTuple):
    """One line; its operations have y relative to the baseline."""
    above: float
    below: float
    ops: tuple[Op, ...]

    @property
    def height(self) -> float:
        return self.above + self.below


# ---------- fonts ----------

def check_fonts(folder: Path = FONT_FOLDER) -> None:
    for family in REQUIRED:
        for name in FAMILIES[family]:
            if not (folder / f"{name}.ttf").is_file():
                raise FontsMissing(f"FONT_MISSING:{name}.ttf")


@cache
def _registered(name: str, file: str) -> bool:
    path = FONT_FOLDER / f"{file}.ttf"
    if not path.is_file():
        return False
    pdfmetrics.registerFont(TTFont(name, str(path)))
    return True


@cache
def _font(family: str, bold: bool, italic: bool) -> str:
    family = family if family in FAMILIES else "Arial"
    style = bold + 2 * italic
    name = family + STYLES[style]
    if _registered(name, FAMILIES[family][style]):
        return name
    if family in REQUIRED:
        raise FontsMissing(f"FONT_MISSING:{FAMILIES[family][style]}.ttf")
    return _font("Arial", bold, italic)


@cache
def _char_width(char: str, font: str) -> float | None:
    """Width at size 1; None when the font does not have the character."""
    face = pdfmetrics.getFont(font).face
    return face.getCharWidth(ord(char)) / 1000 if ord(char) in face.charToGlyph else None


def text_width(text: str, font: str, size: float) -> float:
    return sum(_char_width(c, font) or 0 for c in text) * size


@cache
def _height(font: str, size: float) -> tuple[float, float]:
    """(above, below) the baseline in points."""
    family = font.split("-")[0]
    name = f"{family}-B" if "-B" in font and f"{family}-B" in HEIGHTS else family
    above, below = MEASURED.get((name, size)) or (round(part * size / UNIT) for part in HEIGHTS[name])
    return above * UNIT, below * UNIT


# ---------- layout ----------

class Layout:
    """Places blocks one after the other on as many pages as they need."""

    def __init__(self) -> None:
        self.pages: list[list[Op]] = [[]]
        self.y = TOP
        self.unknown = 0                              # characters no font has, shown as an empty box

    def add(self, blocks: Iterable[Block]) -> None:
        for block in blocks:
            if isinstance(block, TableRow):
                self._row(block)
            else:
                self._space(block.before)
                for line in self._lines(block, LEFT, WRAP, RIGHT):
                    self._place(line)
                self._space(block.after)

    def _space(self, height: float) -> None:
        self.y += height if self.y > TOP else 0

    def _new_page(self) -> None:
        self.pages.append([])
        self.y = TOP

    def _place(self, line: _LaidLine) -> None:
        if self.y + line.height > BOTTOM and self.y > TOP:
            self._new_page()
        self._draw(line, self.y)
        self.y += line.height

    def _draw(self, line: _LaidLine, top: float) -> None:
        self.pages[-1] += [_moved(op, top + line.above) for op in line.ops]

    # ---------- lines ----------

    def _chars(self, paragraph: Paragraph) -> list[_Char]:
        out = []
        for run in paragraph.runs:
            font, size = _font(run.font, run.bold, run.italic), PRINTED_SIZE.get(run.size, run.size)
            for char in run.text:
                if char in "\t\n":
                    out.append(_Char(char, font, size, run))
                elif char >= " " and char not in "\u00ad\u200b\ufeff\x7f":
                    out.append(_Char(*self._glyph(char, font, run), size, run))
        return out

    def _glyph(self, char: str, font: str, run: Run) -> tuple[str, str]:
        """(character, font that has it)."""
        for c in (char, REPLACED.get(char, "")):
            for name in (font, _font("Arial", run.bold, run.italic)):
                if c and _char_width(c, name) is not None:
                    return c, name
        if _registered(SYMBOLS, SYMBOLS) and _char_width(char, SYMBOLS) is not None:
            return char, SYMBOLS
        self.unknown += 1
        return UNKNOWN, _font("Arial", run.bold, run.italic)

    def _lines(self, p: Paragraph, left: float, wrap: float, right: float) -> list[_LaidLine]:
        """left: start of the text area; wrap: the last point a word may reach; right: where right-aligned text ends."""
        chars, start, out = self._chars(p), 0, []
        wrap, right = wrap - p.right, right - p.right
        while True:
            origin = left + p.left + (0 if out else p.first)
            end, places = _break(chars, start, origin, left, wrap, p)
            last = end >= len(chars) or chars[end - 1].char == "\n"
            out.append(_line(p, chars[start:end], places, origin, right, last))
            if end >= len(chars):
                return out
            start = end

    # ---------- tables ----------

    def _row(self, row: TableRow) -> None:
        left, edges = LEFT + row.left, []
        for cell in row.cells:
            edges.append((left, LEFT + cell.right))
            left = LEFT + cell.right
        columns = [self._cell_lines(c, a + row.gap, b - row.gap) for c, (a, b) in zip(row.cells, edges)]
        height = max((sum(x.height for x in c) for c in columns), default=0)
        height = -row.height if row.height < 0 else max(height, row.height)
        if self.y + height > BOTTOM and height <= BOTTOM - TOP:
            self._new_page()
        while True:
            room = BOTTOM - self.y
            parts = [_fitting(c, room) for c in columns] if height > room else columns
            part_height = max((sum(x.height for x in c) for c in parts), default=0) if height > room else height
            self._frame(row.cells, edges, part_height)
            for lines in parts:
                y = self.y
                for line in lines:
                    self._draw(line, y)
                    y += line.height
            self.y += part_height
            if height <= room:
                return
            columns = [c[len(p):] for c, p in zip(columns, parts)]
            height = max((sum(x.height for x in c) for c in columns), default=0)
            if not any(columns):
                return
            self._new_page()

    def _cell_lines(self, cell: Cell, left: float, right: float) -> list[_LaidLine]:
        return [line for p in cell.paragraphs for line in self._lines(p, left, max(right, left + 1), right)]

    def _frame(self, cells: tuple[Cell, ...], edges: list[tuple[float, float]], height: float) -> None:
        top, bottom = self.y, self.y + height
        for cell, (a, b) in zip(cells, edges):
            if cell.fill:
                self.pages[-1].insert(0, Fill(a, top, b - a, height, cell.fill))
            sides = {"t": (a, top, b, top), "b": (a, bottom, b, bottom), "l": (a, top, a, bottom), "r": (b, top, b, bottom)}
            self.pages[-1] += [Line(*sides[s]) for s in "tblr" if s in cell.borders]


def _moved(op: Op, y: float) -> Op:
    if isinstance(op, Line):
        return op._replace(y1=op.y1 + y, y2=op.y2 + y)
    return op._replace(y=op.y + y)


def _fitting(lines: list[_LaidLine], room: float) -> list[_LaidLine]:
    """The first lines that fit; at least one, so a line higher than the page cannot loop for ever."""
    used, n = 0.0, 0
    while n < len(lines) and (used + lines[n].height <= room or n == 0):
        used += lines[n].height
        n += 1
    return lines[:n]


def _advance(c: _Char) -> float:
    return (_char_width(c.char, c.font) or 0) * c.size


def _tab(chars: list[_Char], i: int, x: float, left: float, wrap: float, p: Paragraph) -> float:
    """Where the text after the tab at i starts."""
    stops = [(left + at, kind) for at, kind in p.tabs if left + at > x + 0.01]
    if p.first < 0 and left + p.left > x + 0.01:
        stops.append((left + p.left, "l"))
    stop, kind = min(stops, default=(left + (int((x - left + 0.01) // TAB) + 1) * TAB, "l"))
    if kind != "l":
        following = 0.0
        for c in chars[i + 1:]:
            if c.char in "\t\n":
                break
            following += _advance(c)
        stop = max(x, stop - following / (1 if kind == "r" else 2))
    return min(stop, max(x, wrap))


def _break(chars: list[_Char], start: int, x: float, left: float, wrap: float, p: Paragraph) -> tuple[int, list[float]]:
    """(index after the line's last character, x of each character from start). Breaks after a space, tab or hyphen; a word
    longer than the line is cut."""
    places, can_break = [], 0
    for i in range(start, len(chars)):
        c = chars[i]
        places.append(x)
        if c.char == "\n":
            return i + 1, places
        x = _tab(chars, i, x, left, wrap, p) if c.char == "\t" else x + _advance(c)
        if c.char != " " and x > wrap + 0.001 and i > start:
            if c.char == "\t":
                can_break = i + 1
            return can_break or i, places
        if c.char in " \t-":
            can_break = i + 1
    return len(chars), places


def _line(p: Paragraph, chars: list[_Char], places: list[float], origin: float, right: float, last: bool) -> _LaidLine:
    shown = list(zip(chars, places))
    while shown and shown[-1][0].char in " \n":
        shown.pop()
    end = shown[-1][1] + _advance(shown[-1][0]) if shown else origin
    free, shift, space = right - end, 0.0, 0.0
    if p.align in "cr":
        shift = free / (2 if p.align == "c" else 1)
    elif p.align == "j" and not last and not any(c.char == "\t" for c, _x in shown):
        space = free / max(1, sum(c.char == " " for c, _x in shown))
    ops: list[Op] = []
    for text in _pieces(shown, shift, space):
        ops.append(text[0])
        if text[1].underline:
            width = text_width(text[0].text, text[0].font, text[0].size) + space * text[0].text.count(" ")
            ops.append(Line(text[0].x, 1.2, text[0].x + width, 1.2, text[0].color))
    above, below = _line_height(p, chars)
    return _LaidLine(above, below, tuple(ops))


def _pieces(shown: list[tuple[_Char, float]], shift: float, space: float) -> Iterator[tuple[Text, Run]]:
    """Neighbours of one format become one text."""
    i, spaces = 0, 0
    while i < len(shown):
        first, x = shown[i]
        j = i
        while j < len(shown) and shown[j][0].char != "\t" and shown[j][0][1:] == first[1:]:
            j += 1
        if j == i:
            i += 1
            continue
        text = "".join(c.char for c, _x in shown[i:j])
        yield Text(x + shift + spaces * space, 0, text, first.font, first.size, first.run.color, space), first.run
        spaces += text.count(" ")
        i = j


def _line_height(p: Paragraph, chars: list[_Char]) -> tuple[float, float]:
    visible = [c for c in chars if c.char not in " \t\n"] or chars
    fonts = {(c.font, c.size) for c in visible if c.font != SYMBOLS}
    if not fonts:
        fonts = {(_font(p.mark.font, p.mark.bold, p.mark.italic), PRINTED_SIZE.get(p.mark.size, p.mark.size))}
    above, below = (max(part) for part in zip(*(_height(*f) for f in fonts)))
    if p.line:
        value, multiple = p.line
        height = (above + below) * value if multiple else -value if value < 0 else max(value, above + below)
        above = height - below
    return above, below


def lay_out(blocks: Iterable[Block]) -> list[list[Op]]:
    layout = Layout()
    layout.add(blocks)
    return layout.pages


# ---------- the page of a note ----------

PRINT_FORMAT, BLANK_FORMAT, TEXT_FORMAT = Run("", "Arial", 10, bold=True), Run("", "Arial", 10), Run("", "Courier New", 10)


def _paragraph(text: str, form: Run = PRINT_FORMAT) -> Paragraph:
    return Paragraph((replace(form, text=text),) if text else (), mark=form)


class _Flow:
    """The note as one running text, the way athenaFlow joins its pieces: text continues on the line the piece before it left
    open. So an RTF that ends with a line break gives one blank line more than one that does not."""

    def __init__(self) -> None:
        self.blocks: list[Block] = []
        self._empty_line = True                       # the open line has no text yet

    def rtf(self, rtf: str) -> None:
        rtf = RTF_LITERAL_CRLF.sub(r"\\line ", rtf)
        self.blocks += read_rtf(rtf)
        self._empty_line = ends_with_par(rtf)

    def text(self, text: str) -> None:
        first, *rest = text.replace(LITERAL_CRLF, "\n").replace("\r\n", "\n").split("\n")
        if first or self._empty_line:
            rest.insert(0, first)
        self._empty_line = bool(rest) and not rest[-1]
        if self._empty_line:
            rest.pop()
        self.blocks += [_paragraph(line.rstrip(), TEXT_FORMAT) for line in rest]

    def line(self, text: str, form: Run) -> None:
        self.blocks.append(_paragraph(text, form))
        self._empty_line = False


# Some interface-written notes (appointment messages) hold the characters \r\n as text - a line break that was escaped
# when stored (user 12/28: shown as \r\n on the PDF). Only the pair is a break: a lone \n is kept (share paths: \\nscims01).
LITERAL_CRLF = "\\r\\n"
RTF_LITERAL_CRLF = re.compile(r"\\\\r\\\\n")       # the same pair as RTF stores it: \\r\\n


def page_blocks(page: Page) -> list[Block]:
    """Everything below the page header, in the order of the athenaFlow print."""
    blocks: list[Block] = [_paragraph(page.title), _paragraph(f"Provider: {page.provider}"),
                           _paragraph(f"Location of Care: {page.location}")]
    if page.external:
        blocks.append(_paragraph("This document contains external references"))
    blocks.append(_paragraph(""))
    flow = _Flow()
    for rtf in page.rtf_parts:
        flow.rtf(rtf)
    for n, (block, filed) in enumerate(page.attachments):
        flow.text(("" if n and page.attachments[n - 1][1] else "\n") + block)
        if filed:
            flow.text("\n\n")
            flow.line(filed, PRINT_FORMAT)
    for text in page.text_parts:
        flow.text("\n" + text)
    if page.signatures:
        if page.attachments and page.attachments[-1][1] and not page.text_parts:
            flow.line(RULE, PRINT_FORMAT)
            flow.line("", BLANK_FORMAT)
        else:
            flow.text("\n\n")
        for line in (*page.signatures, RULE):
            flow.line(line, PRINT_FORMAT)
    return blocks + flow.blocks


def header_ops(page: Page, number: int, printed: dt.date) -> list[Op]:
    def right(y: float, text: str, font: str = "Arial") -> Text:
        return Text(RIGHT - text_width(text, font, 9.94), y, text, font, 9.94)

    for bold, italic in ((False, False), (True, False), (False, True)):
        _font("Arial", bold, italic)
    return [Text(LEFT, 38.5, PRACTICE, "Arial-B", 11.98), right(38.5, f"{printed:%B} {printed.day}, {printed.year}", "Arial-I"),
            Text(LEFT, 50.4, page.address, "Arial", 9.94), right(50.4, f"Page {number}"),
            Text(LEFT, 61.8, page.phone, "Arial", 9.94), right(61.8, page.document_type),
            Text(LEFT, 86.9, page.patient, "Arial-B", 11.98), right(86.9, page.home_phone),
            Text(LEFT, 98.8, f"{page.sex}  DOB: {page.dob}", "Arial", 9.94), Text(CHART_X, 98.8, page.chart, "Arial", 9.94),
            right(98.8, page.insurance)]


class PdfRenderer:
    """The same note and print date always give the same bytes."""

    def __init__(self, printed: dt.date) -> None:
        self._printed = printed

    def render(self, page: Page, out: Path) -> int:
        """Writes the PDF; returns how many characters no font could show (printed as an empty box)."""
        layout = Layout()
        layout.add(page_blocks(page))
        tmp = out.with_name(out.name + ".tmp")
        try:
            canvas = Canvas(str(tmp), pagesize=(WIDTH, HEIGHT), invariant=1)
            for number, ops in enumerate(layout.pages, 1):
                for op in (*header_ops(page, number, self._printed), *ops):
                    _draw(canvas, op)
                canvas.showPage()
            canvas.save()
            tmp.replace(out)
            return layout.unknown
        finally:
            tmp.unlink(missing_ok=True)


def _draw(canvas: Canvas, op: Op) -> None:
    color = [c / 255 for c in op.color]
    if isinstance(op, Text):
        canvas.setFillColorRGB(*color)
        x = op.x
        for word in op.text.split(" ") if op.space else [op.text]:       # word spacing does not work with TrueType subsets
            canvas.setFont(op.font, op.size)
            canvas.drawString(x, HEIGHT - op.y, word + (" " if op.space else ""))
            x += text_width(word + " ", op.font, op.size) + op.space
    elif isinstance(op, Line):
        canvas.setStrokeColorRGB(*color)
        canvas.setLineWidth(THIN)
        canvas.line(op.x1, HEIGHT - op.y1, op.x2, HEIGHT - op.y2)
    else:
        canvas.setFillColorRGB(*color)
        canvas.rect(op.x, HEIGHT - op.y - op.height, op.width, op.height, stroke=0, fill=1)
