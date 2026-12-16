"""Reads the RTF of a stored athenaFlow note into paragraphs and table rows (no Word, no other package).

    blocks = read_rtf(text)        # [Paragraph | TableRow, ...] in document order; lengths in points

Only what notes use is kept: fonts, sizes, bold, italic, underline, colours, alignment, indents, spacing, tabs, simple tables.
Pictures, hidden text and unknown destinations are left out. No text is dropped for a formatting fault: a file that is cut off
or has more cells than edges still gives all its text."""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

Color = tuple[int, int, int]
BLACK: Color = (0, 0, 0)
TWIPS = 20                                            # per point
TOKEN = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|([^\\{}\r\n]+)", re.DOTALL)
SKIPPED = frozenset(("stylesheet", "info", "pict", "object", "header", "headerl", "headerr", "headerf", "footer", "footerl",
                     "footerr", "footerf", "footnote", "fldinst", "listtable", "listoverridetable", "shp",
                     "nonshppict", "xe", "tc"))
CHARACTERS = {"tab": "\t", "line": "\n", "endash": "\u2013", "emdash": "\u2014", "bullet": "\u2022", "lquote": "\u2018",
              "rquote": "\u2019", "ldblquote": "\u201c", "rdblquote": "\u201d", "emspace": "\u2003", "enspace": "\u2002"}
SYMBOLS = {"~": "\u00a0", "_": "\u2011", "{": "{", "}": "}", "\\": "\\"}
SYMBOL_FONT = {0xB7: "\u2022", 0xA7: "\u25aa", 0xD8: "\u2192", 0xAE: "\u2192", 0xB3: "\u2265", 0xA3: "\u2264", 0xB1: "\u00b1",
               0xB0: "\u00b0", 0xFC: "\u2713", 0x6F: "\u25a1", 0xA8: "\u25a1"}
ALIGN = {"ql": "l", "qc": "c", "qr": "r", "qj": "j"}
LENGTHS = {"li": "left", "fi": "first", "ri": "right", "sb": "before", "sa": "after"}
BORDERS = {"clbrdrt": "t", "clbrdrl": "l", "clbrdrb": "b", "clbrdrr": "r"}


@dataclass(frozen=True)
class Run:
    text: str
    font: str = "Arial"
    size: float = 12
    bold: bool = False
    italic: bool = False
    underline: bool = False
    color: Color = BLACK


@dataclass(frozen=True)
class Paragraph:
    runs: tuple[Run, ...] = ()
    align: str = "l"
    left: float = 0
    first: float = 0
    right: float = 0
    before: float = 0
    after: float = 0
    line: tuple[float, bool] | None = None            # (value, is a multiple of single spacing); None = single
    tabs: tuple[tuple[float, str], ...] = ()
    mark: Run = Run("")                               # the format of the paragraph end: the height of an empty line

    @property
    def text(self) -> str:
        return "".join(r.text for r in self.runs)


@dataclass(frozen=True)
class Cell:
    right: float
    borders: frozenset[str] = frozenset()
    fill: Color | None = None
    merge: str = ""                                   # "first" / "next" of a vertical merge
    paragraphs: tuple[Paragraph, ...] = ()


@dataclass(frozen=True)
class TableRow:
    cells: tuple[Cell, ...]
    left: float = 0
    gap: float = 0
    height: float = 0                                 # at least; negative = exactly


Block = Paragraph | TableRow


@dataclass(frozen=True)
class _State:
    char: Run = Run("")
    symbol: bool = False
    hidden: bool = False
    skip: bool = False
    table: str = ""                                   # "fonttbl" / "colortbl" while inside one
    uc: int = 1


@dataclass
class _RowDef:
    left: float = 0
    gap: float = 0
    height: float = 0
    cells: list[Cell] = field(default_factory=list)
    next: Cell = Cell(0)


class _Reader:
    def __init__(self, rtf: str) -> None:
        self.rtf = rtf
        self.state, self.stack = _State(), []
        self.fonts: dict[int, tuple[str, bool]] = {}
        self.colors: list[Color | None] = []
        self.default_font, self.codepage = 0, "cp1252"
        self.font_number, self.font_name, self.rgb = 0, "", [None, None, None]
        self.blocks: list[Block] = []
        self.runs: list[Run] = []
        self.para, self.tab_kind = Paragraph(), "l"
        self.in_table, self.border = False, ""
        self.row, self.cells, self.cell = _RowDef(), [], []
        self.unicode_skip, self.surrogate = 0, 0
        self.open_end = False                         # the last paragraph had no \\par

    def read(self) -> list[Block]:
        for m in TOKEN.finditer(self.rtf):
            word, number, code, symbol, brace, text = m.groups()
            if brace == "{":
                self.stack.append(self.state)
                self.unicode_skip = 0
            elif brace == "}":
                self.state = self.stack.pop() if self.stack else self.state
                self.unicode_skip = 0
            elif word:
                self._word(word, int(number) if number else None)
            elif code:
                self._code(int(code, 16))
            elif symbol:
                self._symbol(symbol)
            elif text:
                self._text(text)
        if self.in_table or self.cells or self.cell:
            if self.runs:
                self._end_cell()
            self._end_row()
        if self.runs:
            self.open_end = True
            self._end_paragraph()
        return self.blocks

    # ---------- text ----------

    def _code(self, code: int) -> None:
        if self.unicode_skip:
            self.unicode_skip -= 1
        elif self.state.symbol:
            self._emit(SYMBOL_FONT.get(code, chr(code)))
        else:
            self._emit(bytes([code]).decode(self.codepage, errors="replace"))

    def _symbol(self, symbol: str) -> None:
        if symbol == "*":
            self.state = replace(self.state, skip=True)
        elif symbol in "\r\n":
            self._word("par", None)
        elif symbol in SYMBOLS:
            self._text(SYMBOLS[symbol])

    def _text(self, text: str) -> None:
        if self.unicode_skip:
            n = min(self.unicode_skip, len(text))
            self.unicode_skip -= n
            text = text[n:]
        if self.state.skip:
            return
        if self.state.table:
            self._table_text(text)
        elif text:
            self._emit("".join(SYMBOL_FONT.get(ord(c), c) for c in text) if self.state.symbol else text)

    def _unicode(self, number: int) -> None:
        unit = number & 0xFFFF
        self.unicode_skip = self.state.uc
        if 0xD800 <= unit < 0xDC00:
            self.surrogate = unit
        elif 0xDC00 <= unit < 0xE000:
            if self.surrogate:
                self._emit(chr(0x10000 + ((self.surrogate - 0xD800) << 10) + unit - 0xDC00))
            self.surrogate = 0
        elif 0xF000 <= unit <= 0xF0FF:                # private range of the symbol fonts
            self._emit(SYMBOL_FONT.get(unit - 0xF000, chr(unit - 0xF000)))
        else:
            self._emit(chr(unit))

    def _emit(self, text: str) -> None:
        s = self.state
        if s.skip or s.hidden or s.table or not text:
            return
        if self.runs and replace(self.runs[-1], text="") == s.char:
            self.runs[-1] = replace(s.char, text=self.runs[-1].text + text)
        else:
            self.runs.append(replace(s.char, text=text))

    def _table_text(self, text: str) -> None:
        if self.state.table == "fonttbl":
            self.font_name += text
            if ";" in text:
                self.fonts[self.font_number] = (self.font_name.split(";")[0].strip(), self.state.symbol)
                self.font_name = ""
        elif ";" in text:
            self.colors.append(None if None in self.rgb else tuple(self.rgb))
            self.rgb = [None, None, None]

    # ---------- control words ----------

    def _word(self, word: str, number: int | None) -> None:
        if self.unicode_skip and word != "u":
            self.unicode_skip = 0
        if word in SKIPPED:
            self.state = replace(self.state, skip=True)
        elif word in ("fonttbl", "colortbl"):
            self.state = replace(self.state, table=word)
        elif word == "fldrslt":
            self.state = replace(self.state, skip=False)
        elif self.state.skip:
            return
        elif self.state.table:
            self._table_word(word, number)
        elif word in CHARACTERS:
            self._emit(CHARACTERS[word])
        elif word == "u" and number is not None:
            self._unicode(number)
        elif not (self._char_word(word, number) or self._para_word(word, number) or self._row_word(word, number)):
            if word == "ansicpg" and number:
                self.codepage = f"cp{number}" if number in range(1250, 1259) else "cp1252"
            elif word == "deff":
                self.default_font = number or 0

    def _table_word(self, word: str, number: int | None) -> None:
        if word == "f":
            self.font_number, self.font_name = number or 0, ""
            self.state = replace(self.state, symbol=False)
        elif word == "fcharset":
            self.state = replace(self.state, symbol=number == 2)
        elif word in ("red", "green", "blue"):
            self.rgb[("red", "green", "blue").index(word)] = number or 0

    def _set_font(self, number: int) -> None:
        name, symbol = self.fonts.get(number, ("Arial", False))
        symbol = symbol or name in ("Symbol", "Wingdings")
        self.state = replace(self.state, symbol=symbol, char=replace(self.state.char, font="Arial" if symbol else name))

    def _char_word(self, word: str, number: int | None) -> bool:
        on, char = number != 0, self.state.char
        if word == "plain":
            self.state = replace(self.state, hidden=False, char=Run(""))
            self._set_font(self.default_font)
        elif word == "f":
            self._set_font(number or 0)
        elif word == "fs":
            self.state = replace(self.state, char=replace(char, size=(number or 24) / 2))
        elif word == "cf":
            known = self.colors[number] if number and number < len(self.colors) else None
            self.state = replace(self.state, char=replace(char, color=known or BLACK))
        elif word in ("b", "i"):
            self.state = replace(self.state, char=replace(char, **{"bold" if word == "b" else "italic": on}))
        elif word in ("ul", "uld", "uldb", "ulw", "ulnone"):
            self.state = replace(self.state, char=replace(char, underline=on and word != "ulnone"))
        elif word == "v":
            self.state = replace(self.state, hidden=on)
        elif word == "uc":
            self.state = replace(self.state, uc=number or 0)
        else:
            return False
        return True

    def _para_word(self, word: str, number: int | None) -> bool:
        value = (number or 0) / TWIPS
        if word in ("par", "sect"):
            self._end_paragraph()
        elif word == "pard":
            self.para, self.tab_kind, self.in_table = Paragraph(), "l", False
        elif word in ALIGN:
            self.para = replace(self.para, align=ALIGN[word])
        elif word in LENGTHS:
            self.para = replace(self.para, **{LENGTHS[word]: value})
        elif word == "sl":
            self.para = replace(self.para, line=(value, False) if number else None)
        elif word == "slmult":
            if number and self.para.line and not self.para.line[1]:
                self.para = replace(self.para, line=(round(self.para.line[0] / 12, 4), True))
        elif word in ("tqr", "tqc"):
            self.tab_kind = word[-1]
        elif word == "tx":
            self.para = replace(self.para, tabs=tuple(sorted((*self.para.tabs, (value, self.tab_kind)))))
            self.tab_kind = "l"
        else:
            return False
        return True

    def _row_word(self, word: str, number: int | None) -> bool:
        row, value = self.row, (number or 0) / TWIPS
        if word == "trowd":
            self.row, self.border = _RowDef(), ""
        elif word == "intbl":
            self.in_table = True
        elif word == "cell":
            self.in_table = True
            self._end_cell()
        elif word == "row":
            self._end_row()
        elif word == "trleft":
            row.left = value
        elif word == "trgaph":
            row.gap = value
        elif word == "trrh":
            row.height = value
        elif word in BORDERS:
            self.border = BORDERS[word]
        elif word in ("brdrs", "brdrth", "brdrdb", "brdrdot", "brdrdash", "brdrhair"):
            if self.border:
                row.next = replace(row.next, borders=row.next.borders | {self.border})
        elif word in ("clvmgf", "clvmrg"):
            row.next = replace(row.next, merge="first" if word == "clvmgf" else "next")
        elif word == "clcbpat":
            row.next = replace(row.next, fill=self.colors[number] if number and number < len(self.colors) else None)
        elif word == "cellx":
            row.cells.append(replace(row.next, right=value))
            row.next, self.border = Cell(0), ""
        else:
            return False
        return True

    # ---------- blocks ----------

    def _take_paragraph(self) -> Paragraph:
        done = replace(self.para, runs=tuple(self.runs), mark=self.state.char)
        self.runs = []
        return done

    def _end_paragraph(self) -> None:
        done = self._take_paragraph()
        if self.in_table:
            self.cell.append(done)
        else:
            self.blocks.append(done)

    def _end_cell(self) -> None:
        self.cells.append((*self.cell, self._take_paragraph()))
        self.cell = []

    def _end_row(self) -> None:
        if self.cell:                                 # text after the last \cell
            self._end_cell()
        edges = self.row.cells or [Cell(468)]
        cells = [replace(edge, paragraphs=text) for edge, text in zip(edges, self.cells)]
        for extra in self.cells[len(edges):]:
            cells[-1] = replace(cells[-1], paragraphs=(*cells[-1].paragraphs, *extra))
        cells += [replace(edge, paragraphs=(Paragraph(),)) for edge in edges[len(self.cells):]]
        if self.cells:
            self.blocks.append(TableRow(tuple(cells), self.row.left, self.row.gap, self.row.height))
        self.cells, self.in_table = [], False


def read_rtf(rtf: str) -> list[Block]:
    return _Reader(rtf).read()


def ends_with_par(rtf: str) -> bool:
    """Whether the text ends with a line break, so that what follows it starts on an empty line."""
    reader = _Reader(rtf)
    reader.read()
    return not reader.open_end


def paragraphs(blocks: list[Block]) -> Iterator[Paragraph]:
    for block in blocks:
        if isinstance(block, Paragraph):
            yield block
        else:
            for cell in block.cells:
                yield from cell.paragraphs
