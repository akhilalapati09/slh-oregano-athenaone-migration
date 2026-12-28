"""Encounter PDF without Word: where text lands on the page, and the file itself. Synthetic text only."""
import datetime as dt
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from oregon_sync.agent import note_pdf as np
from oregon_sync.agent.rtf_reader import read_rtf

HEAD = r"{\rtf1\ansi{\fonttbl{\f0 Arial;}{\f1 Courier New;}}{\colortbl;\red0\green0\blue255;}\f0\fs20 "
LONG = "word " * 60


def page(**over):
    base = dict(document_id="900", document_type="Office Visit", title="03/14/2025 - Office Visit: Follow up",
                provider="Pat Doe MD",
                location="Oregon Clinic", address="1 Main St", phone="(541) 555-0199", patient="Ann Q Sample", sex="Female",
                dob="01/02/1960", chart="12345", home_phone="Home: (541)555-0100", insurance="Ins: Medicare (10)", external=False,
                rtf_parts=(HEAD + r"Body text\par}",), text_parts=(), attachments=(), filed_missing=False,
                signatures=("Electronically Signed by Sam Signer MD on 03/14/2025 at 2:05 PM",))
    return SimpleNamespace(**base | over)


def laid(body):
    return np.lay_out(read_rtf(HEAD + body + "}"))


def lines(pages):
    """(page, baseline, x, text) per text line."""
    rows = {}
    for n, ops in enumerate(pages):
        for op in ops:
            if isinstance(op, np.Text):
                rows.setdefault((n, round(op.y, 2)), []).append((op.x, op.text))
    return [(n, y, min(x for x, _ in v), "".join(t for _x, t in sorted(v))) for (n, y), v in sorted(rows.items())]


def test_line_heights_are_the_ones_of_the_athenaflow_print():
    got = [y for _n, y, _x, _t in lines(laid(r"a\par b\par\b c\par d\par\b0\f1 e\par f\par"))]
    assert got[0] == pytest.approx(135.0, abs=0.1)
    steps = [round((b - a) / np.UNIT, 2) for a, b in zip(got, got[1:])]
    assert steps == [95, 98, 99, 85, 88]                       # printer units of 0.12 pt, as on the prints


def test_text_wraps_inside_the_margins_and_loses_no_word():
    got = lines(laid(LONG + r"\par"))
    assert len(got) == 4 and {x for _n, _y, x, _t in got} == {72}
    assert " ".join(t for *_, t in got).split() == LONG.split()


def test_word_longer_than_the_line_is_cut_not_lost():
    got = lines(laid("x" * 300 + r"\par"))
    assert len(got) > 2 and "".join(t for *_, t in got) == "x" * 300


def test_lines_past_the_bottom_go_to_the_next_page():
    pages = laid(r"line\par " * 60)
    got = lines(pages)
    assert len(pages) == 2 and len(got) == 60
    assert max(y for n, y, *_ in got if n == 0) <= np.BOTTOM and got[-1][0] == 1


def test_only_visible_letters_count_for_the_line_height():
    a, b, c = lines(laid(r"a\par{\b    }b\par c\par"))
    assert [round((y[1] - x[1]) / np.UNIT) for x, y in ((a, b), (b, c))] == [95, 95]


def test_empty_lines_keep_their_height():
    a, b = lines(laid(r"a\par\par b\par"))
    assert b[1] - a[1] == pytest.approx(22.8, abs=0.1)


@pytest.mark.parametrize("word, left, right", [("qr", None, np.RIGHT), ("ql", 72, None)])
def test_alignment(word, left, right):
    (op,) = [o for o in laid(rf"\pard\{word} text\par")[0] if isinstance(o, np.Text)]
    if left is not None:
        assert op.x == left
    if right is not None:
        assert op.x + np.text_width(op.text, op.font, op.size) == pytest.approx(right, abs=0.1)


def test_centred_text_is_in_the_middle():
    (op,) = [o for o in laid(r"\pard\qc text\par")[0] if isinstance(o, np.Text)]
    assert op.x + np.text_width(op.text, op.font, op.size) / 2 == pytest.approx((72 + np.RIGHT) / 2, abs=0.1)


def test_tabs_default_half_inch_and_own_stops():
    ops = [o for o in laid(r"a\tab b\par\pard\tx2000 a\tab b\par")[0] if isinstance(o, np.Text)]
    assert [round(o.x, 1) for o in ops if o.text == "b"] == [108, 172]


def test_hanging_indent():
    got = lines(laid(r"\pard\li720\fi-360 " + LONG + r"\par"))
    assert [x for _n, _y, x, _t in got][:2] == [90, 108]


def test_colour_bold_and_underline_reach_the_page():
    ops = laid(r"\b\ul\cf1 x\par")[0]
    (text,) = [o for o in ops if isinstance(o, np.Text)]
    assert (text.font, text.color) == ("Arial-B", (0, 0, 255)) and any(isinstance(o, np.Line) for o in ops)


def test_character_missing_in_the_font_comes_from_another_font():
    ops = [o for o in laid(r"\f1 a\u10003?\par")[0] if isinstance(o, np.Text)]
    assert "\u2713" in "".join(o.text for o in ops) and len({o.font for o in ops}) == 2


def test_character_in_no_font_is_shown_and_counted():
    doc = np.Layout()
    doc.add(read_rtf(HEAD + r"a\u-2048?b}"))                   # private use: in no font
    assert "a\u25a1b" in "".join(o.text for o in doc.pages[0] if isinstance(o, np.Text)) and doc.unknown == 1


def test_table_cells_stand_side_by_side_with_borders():
    ops = laid(r"\trowd\trgaph100\clbrdrt\brdrs\cellx2000\cellx4000\intbl a\cell b\cell\row\pard after\par")[0]
    a, b, after = [o for o in ops if isinstance(o, np.Text)]
    assert (round(a.x), round(b.x), a.y == b.y) == (77, 177, True) and after.y > a.y
    assert sum(isinstance(o, np.Line) for o in ops) == 1


def test_row_that_does_not_fit_moves_to_the_next_page_whole():
    pages = laid(r"x\par " * 50 + r"\trowd\cellx4000\intbl a\par b\par c\cell\row")
    assert {n for n, _y, _x, t in lines(pages) if t in "abc"} == {1}


def test_row_longer_than_a_page_is_split_and_loses_nothing():
    pages = laid(r"\trowd\cellx4000\intbl " + r"cell\par " * 80 + r"end\cell\row")
    got = [t for *_, t in lines(pages)]
    assert len(pages) == 2 and got.count("cell") == 80 and got[-1] == "end"


def test_pdf_has_header_note_and_signature_on_letter_pages(tmp_path):
    out = tmp_path / "a.pdf"
    np.PdfRenderer(dt.date(2026, 12, 16)).render(page(rtf_parts=(HEAD + r"Body\par " * 70 + "}",)), out)
    got = PdfReader(out)
    texts = [p.extract_text() for p in got.pages]
    assert len(texts) == 2 and got.pages[0].mediabox[2:] == [612, 792]
    for n, text in enumerate(texts, 1):
        assert all(x in text for x in (np.PRACTICE, "December 16, 2026", f"Page {n}", "Ann Q Sample", "DOB: 01/02/1960", "12345"))
    assert "Provider: Pat Doe MD" in texts[0] and "Electronically Signed by Sam Signer MD" in texts[1]


def test_same_input_gives_the_same_file(tmp_path):
    for name in ("a", "b"):
        np.PdfRenderer(dt.date(2026, 12, 16)).render(page(), tmp_path / name)
    assert (tmp_path / "a").read_bytes() == (tmp_path / "b").read_bytes()


def test_attachment_block_filed_line_and_addendum_are_printed(tmp_path):
    out = tmp_path / "a.pdf"
    np.PdfRenderer(dt.date(2026, 12, 16)).render(page(external=True, text_parts=("Addendum text",),
                                                      attachments=(("External Attachment:\n  Type: Image", "Filed automatically X"),)), out)
    text = PdfReader(out).pages[0].extract_text()
    order = [text.index(x) for x in ("external references", "Body text", "External Attachment:", "Filed automatically X",
                                     "Addendum text", "Electronically Signed")]
    assert order == sorted(order)


def gap(**over):
    """Blank lines between the note text and the line that follows it."""
    got = lines(np.lay_out(np.page_blocks(page(**over))))
    at = next(i for i, (*_, t) in enumerate(got) if t in ("Body text", "  Comment: scan"))
    return round((got[at + 1][1] - got[at][1]) / 11) - 1


NOTE, OPEN_NOTE = HEAD + r"Body text\par}", HEAD + "Body text}"


def test_signature_follows_the_note_after_two_line_breaks():
    assert gap(rtf_parts=(NOTE,)) == 2 and gap(rtf_parts=(OPEN_NOTE,)) == 1


def test_attachment_block_follows_the_note_after_one_line_break():
    block = (("____\n\nExternal Attachment:", ""),)
    assert gap(rtf_parts=(NOTE,), attachments=block) == 1 and gap(rtf_parts=(OPEN_NOTE,), attachments=block) == 0


def test_filed_line_follows_the_block_as_stored():
    for stored, blanks in (("  Comment: scan", 1), ("  Comment: scan\n", 2)):
        assert gap(rtf_parts=(HEAD + r"Letter\par}",), attachments=((stored, "Filed X"),)) == blanks


def test_failed_render_leaves_no_file(tmp_path):
    with pytest.raises(TypeError):
        np.PdfRenderer(dt.date(2026, 12, 16)).render(page(rtf_parts=(None,)), tmp_path / "a.pdf")
    assert not list(tmp_path.iterdir())


def test_missing_arial_or_courier_is_a_clear_fault(tmp_path):
    with pytest.raises(np.FontsMissing, match="FONT_MISSING:arial.ttf"):
        np.check_fonts(tmp_path)


def _texts(blocks):
    return [b.text for b in blocks if hasattr(b, "text")]


def test_a_literal_backslash_r_backslash_n_stored_in_an_rtf_note_becomes_a_line_break():
    # some interface-written notes (e.g. appointment messages) store the characters \r\n as text (RTF-escaped \\r\\n)
    body = "\n".join(_texts(np.page_blocks(page(rtf_parts=(HEAD + r"Reason: Seizures\\r\\n11/10 LM offering\par}",)))))
    assert "\\r" not in body and "Reason: Seizures\n11/10 LM offering" in body


def test_a_literal_backslash_r_backslash_n_in_a_plain_text_note_becomes_a_line_break():
    got = _texts(np.page_blocks(page(rtf_parts=(), text_parts=("Reason: Seizures\\r\\n11/10 LM offering",))))
    assert "Reason: Seizures" in got and "11/10 LM offering" in got and not any("\\r" in t for t in got)


def test_a_backslash_n_alone_is_kept_as_written():
    # share paths such as \\NSCIMS01\scans hold \N and \s: only the pair \r\n is a line break
    got = _texts(np.page_blocks(page(rtf_parts=(), text_parts=("File: \\\\nscims01\\notes\\x.pdf",))))
    assert "File: \\\\nscims01\\notes\\x.pdf" in got
