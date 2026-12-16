"""RTF note text -> paragraphs and table rows. Synthetic RTF only."""
import pytest

from oregon_sync.agent.rtf_reader import Paragraph, TableRow, read_rtf

HEAD = (r"{\rtf1\ansi\ansicpg1252\deff0{\fonttbl{\f0\fswiss Arial;}{\f1\fmodern Courier New;}{\f2\fnil\fcharset2 Symbol;}}"
        r"{\colortbl;\red0\green0\blue255;\red255\green0\blue0;}{\stylesheet{\s0 Normal;}}{\info{\author Nobody}}")


def read(body):
    return read_rtf(HEAD + body + "}")


def texts(body):
    return [p.text for p in read(body)]


def test_each_par_ends_a_paragraph_and_the_open_last_one_is_kept():
    assert texts(r"\pard one\par\par two") == ["one", "", "two"]


def test_text_that_ends_with_par_gives_no_extra_paragraph():
    assert texts(r"\pard one\par ") == ["one"]


def test_font_colour_style_and_info_tables_are_not_text():
    assert texts("note") == ["note"]


def test_character_format_follows_groups_and_plain():
    (p,) = read(r"\f0\fs20 a{\b\i\ul\cf1\f1\fs24 b}c\b d\plain e")
    got = [(r.text, r.font, r.size, r.bold, r.italic, r.underline, r.color) for r in p.runs]
    assert got == [("a", "Arial", 10, False, False, False, (0, 0, 0)), ("b", "Courier New", 12, True, True, True, (0, 0, 255)),
                   ("c", "Arial", 10, False, False, False, (0, 0, 0)), ("d", "Arial", 10, True, False, False, (0, 0, 0)),
                   ("e", "Arial", 12, False, False, False, (0, 0, 0))]


def test_zero_switches_a_format_off():
    (p,) = read(r"\b a\b0 b\ul c\ulnone d")
    assert [(r.bold, r.underline) for r in p.runs] == [(True, False), (False, False), (False, True), (False, False)]


@pytest.mark.parametrize("body, text", [
    (r"it\'92s", "it\u2019s"), (r"\u8217?s", "\u2019s"), (r"\uc2\u8217 ??s", "\u2019s"), (r"a\~b", "a\u00a0b"),
    (r"\{x\}\\", "{x}\\"), (r"a\tab b\line c", "a\tb\nc"), ("a\r\nb", "ab"), (r"a\endash b\bullet", "a\u2013b\u2022"),
    ("caf\u00e9", "caf\u00e9"), (r"\u-10179?\u-8704?", "\U0001f600"), (r"{\f2 \'b7}", "\u2022"), (r"{\f2 \u-3913?}", "\u2022")])
def test_special_characters(body, text):
    assert texts(body) == [text]


def test_field_shows_its_result_not_its_code():
    assert texts(r"see {\field{\*\fldinst HYPERLINK x}{\fldrslt here}}") == ["see here"]


def test_hidden_text_pictures_and_unknown_destinations_are_left_out():
    assert texts(r"a{\v hidden}{\pict 0a0b}{\*\doccomm x}b") == ["ab"]


def test_paragraph_format_and_its_reset():
    a, b = read(r"\pard\qc\li720\fi-360\ri144\sb120\sa200\sl276\slmult1\tx720\tqr\tx5040 a\par\pard b\par")
    assert (a.align, a.left, a.first, a.right, a.before, a.after, a.line) == ("c", 36, -18, 7.2, 6, 10, (276 / 240, True))
    assert a.tabs == ((36, "l"), (252, "r"))
    assert (b.align, b.left, b.tabs, b.line) == ("l", 0, (), None)


def test_table_row_has_its_cells_edges_and_borders():
    head, (row,), tail = (lambda b: (b[0], b[1:-1], b[-1]))(read(
        r"before\par\trowd\trgaph108\trleft-108\trrh300\clbrdrt\brdrs\brdrw10\clbrdrl\brdrs\cellx2970\clcbpat2\cellx5000"
        r"\pard\intbl one\par two\cell three\cell\row\pard after"))
    assert isinstance(head, Paragraph) and isinstance(row, TableRow) and tail.text == "after"
    assert (row.left, row.gap, row.height) == (-5.4, 5.4, 15)
    assert [[p.text for p in c.paragraphs] for c in row.cells] == [["one", "two"], ["three"]]
    assert [(c.right, c.borders, c.fill) for c in row.cells] == [(148.5, frozenset("tl"), None), (250, frozenset(), (255, 0, 0))]


def test_row_definition_is_reused_by_the_next_row_without_trowd():
    rows = read(r"\trowd\cellx1000\cellx2000\intbl a\cell b\cell\row\intbl c\cell d\cell\row")
    assert [[c.paragraphs[0].text for c in r.cells] for r in rows] == [["a", "b"], ["c", "d"]]


def test_vertically_merged_cells_are_marked():
    (row,) = read(r"\trowd\clvmgf\cellx1000\clvmrg\cellx2000\intbl a\cell\cell\row")
    assert [c.merge for c in row.cells] == ["first", "next"]


def test_more_cells_than_edges_lose_no_text():
    (row,) = read(r"\trowd\cellx1000\intbl a\cell b\cell\row")
    assert "b" in " ".join(p.text for c in row.cells for p in c.paragraphs)


def test_cut_off_rtf_keeps_its_text():
    assert [p.text for p in read_rtf(HEAD + r"{\b cut off")] == ["cut off"]


def test_row_without_end_keeps_its_text():
    assert "lost" in " ".join(p.text for b in read(r"\trowd\cellx1000\intbl lost\cell") for c in b.cells for p in c.paragraphs)


def test_font_name_ignores_the_panose_group():
    (p,) = read_rtf(r"{\rtf1{\fonttbl{\f0\fswiss{\*\panose 020b0604}Verdana;}}\f0 a}")
    assert p.runs[0].font == "Verdana"
