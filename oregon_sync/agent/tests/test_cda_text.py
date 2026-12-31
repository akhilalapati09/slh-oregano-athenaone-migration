"""Unit tests for oregon_sync/agent/cda_text.py: an HL7 CDA document (the XML notes held in ML.DOCDATA2) as RTF for the
encounter PDF - headings, paragraphs, lists and real tables. Read back with rtf_reader, the same reader the PDF uses.
Synthetic documents only (TESTPATIENT).
   py -m pytest oregon_sync/agent/tests/test_cda_text.py -q"""
from __future__ import annotations

import itertools

import pytest

from oregon_sync.agent.cda_text import CdaUnreadable, cda_rtf
from oregon_sync.agent.note_pdf import _font, text_width
from oregon_sync.agent.rtf_reader import Paragraph, TableRow, read_rtf


def cda(body: str, title: str = "Lab Report", time: str = "20240502103000-0700", author: str = "") -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?><ClinicalDocument xmlns="urn:hl7-org:v3">'
            f'<title>{title}</title><effectiveTime value="{time}"/>'
            f'<recordTarget><patientRole><patient><name><given>TEST</given><family>TESTPATIENT</family></name>'
            f'</patient></patientRole></recordTarget>{author}'
            f'<component><structuredBody>{body}</structuredBody></component></ClinicalDocument>').encode()


def section(title: str, text: str) -> str:
    return f"<component><section><title>{title}</title><text>{text}</text></section></component>"


def blocks(data: bytes):
    return read_rtf(cda_rtf(data))


def lines(data: bytes) -> list[str]:
    return [b.text for b in blocks(data) if isinstance(b, Paragraph)]


def rows(data: bytes) -> list[TableRow]:
    return [b for b in blocks(data) if isinstance(b, TableRow)]


def cell_text(cell) -> str:
    return "\n".join(p.text for p in cell.paragraphs)


def bold(data: bytes, text: str) -> bool:
    return any(r.bold for b in blocks(data) if isinstance(b, Paragraph) for r in b.runs if text in r.text)


def test_it_is_rtf_the_pdf_reads():
    assert cda_rtf(cda(section("Results", "x"))).startswith("{\\rtf1")


def test_title_date_and_section_heading_come_first():
    data = cda(section("Results", "<paragraph>All normal.</paragraph>"))
    assert [t for t in lines(data) if t][:4] == ["Lab Report", "Date: 05/02/2024 10:30", "Results", "All normal."]


def test_title_and_section_headings_are_bold_and_the_text_is_not():
    data = cda(section("Results", "<paragraph>All normal.</paragraph>"))
    assert bold(data, "Lab Report") and bold(data, "Results") and not bold(data, "All normal.")


def test_the_patient_block_of_the_header_is_not_repeated():
    assert "TESTPATIENT" not in cda_rtf(cda(section("Results", "<paragraph>ok</paragraph>")))


def test_author_is_shown_when_present():
    author = ("<author><assignedAuthor><assignedPerson><name><given>Testa</given><family>Provider</family>"
              "<suffix>MD</suffix></name></assignedPerson></assignedAuthor></author>")
    assert "Author: Testa Provider MD" in lines(cda(section("A", "x"), author=author))


def test_line_breaks_and_inline_content_keep_their_lines():
    out = lines(cda(section("Impression", "Line one<br/>Line <content>two</content><br/>Line three")))
    assert out[-3:] == ["Line one", "Line two", "Line three"]


def test_bold_style_code_is_kept():
    data = cda(section("A", '<paragraph>plain <content styleCode="Bold">loud</content></paragraph>'))
    assert bold(data, "loud") and not bold(data, "plain")


def test_a_table_is_a_real_table_with_one_cell_per_column():
    table = ("<table><thead><tr><th>Test</th><th>Result</th></tr></thead>"
             "<tbody><tr><td>WBC</td><td>6.1</td></tr><tr><td>HGB</td><td><content>13.2</content></td></tr></tbody></table>")
    got = rows(cda(section("Results", table)))
    assert [[cell_text(c) for c in r.cells] for r in got] == [["Test", "Result"], ["WBC", "6.1"], ["HGB", "13.2"]]
    assert all(c.borders == frozenset("tblr") for r in got for c in r.cells)


def test_the_header_row_is_bold_and_shaded():
    table = "<table><thead><tr><th>Test</th></tr></thead><tbody><tr><td>WBC</td></tr></tbody></table>"
    head, body = rows(cda(section("R", table)))
    assert head.cells[0].fill and not body.cells[0].fill
    assert all(r.bold for p in head.cells[0].paragraphs for r in p.runs)


def test_columns_fill_the_page_width_and_a_long_column_is_wider():
    table = "<table><tr><td>A</td><td>a much longer piece of text in this column</td></tr></table>"
    (row,) = rows(cda(section("R", table)))
    first, second = row.cells
    assert second.right == pytest.approx(468) and second.right - first.right > first.right


def test_a_line_break_inside_a_cell_stays_inside_the_cell():
    (row,) = rows(cda(section("R", "<table><tr><td>Doctor<br/>1 Main St</td></tr></table>")))
    assert cell_text(row.cells[0]) == "Doctor\n1 Main St"


def test_a_short_row_spans_to_the_last_column():
    table = "<table><tr><td>a</td><td>b</td><td>c</td></tr><tr><td>note across</td></tr></table>"
    full, short = rows(cda(section("R", table)))
    assert len(short.cells) == 1 and short.cells[0].right == pytest.approx(full.cells[-1].right)


def test_the_text_after_a_table_is_a_normal_paragraph_again():
    out = blocks(cda(section("R", "<table><tr><td>a</td></tr></table><paragraph>after</paragraph>")))
    assert isinstance(out[-1], Paragraph) and out[-1].text == "after"


def test_list_items_are_bulleted():
    out = lines(cda(section("Plan", "<list><item>Rest</item><item>Fluids <content>daily</content></item></list>")))
    assert out[-2:] == ["\u2022 Rest", "\u2022 Fluids daily"]


def test_nested_sections_and_footnotes_are_kept():
    inner = "<component><section><title>Sub</title><text>inner text</text></section></component>"
    body = f"<component><section><title>Outer</title><text><footnote>see note</footnote></text>{inner}</section></component>"
    assert [t for t in lines(cda(body)) if t][-4:] == ["Outer", "see note", "Sub", "inner text"]


def test_whitespace_inside_a_paragraph_is_collapsed():
    assert lines(cda(section("A", "<paragraph>  a\n   b\t c  </paragraph>")))[-1] == "a b c"


def test_rtf_special_and_non_ascii_characters_survive():
    assert lines(cda(section("A", "<paragraph>a {b} c\\d \u00b5g \u2265 5</paragraph>")))[-1] == "a {b} c\\d \u00b5g \u2265 5"


def test_a_document_without_a_date_has_no_date_line():
    assert not any(t.startswith("Date:") for t in lines(cda(section("A", "x"), time="")))


@pytest.mark.parametrize("data", [b"<not xml", b"<Report>plain</Report>", b""])
def test_text_that_is_not_a_cda_document_is_refused(data):
    with pytest.raises(CdaUnreadable):
        cda_rtf(data)


def test_a_non_xml_body_is_refused():
    data = (b'<ClinicalDocument xmlns="urn:hl7-org:v3"><title>Scan</title><component><nonXMLBody>'
            b'<text mediaType="application/pdf" representation="B64">JVBERi0=</text></nonXMLBody></component>'
            b'</ClinicalDocument>')
    with pytest.raises(CdaUnreadable, match="NON_XML_BODY"):
        cda_rtf(data)


def test_an_entity_declaration_is_refused():
    data = (b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x "boom">]>'
            b'<ClinicalDocument xmlns="urn:hl7-org:v3"><title>&x;</title></ClinicalDocument>')
    with pytest.raises(CdaUnreadable):
        cda_rtf(data)


def test_a_column_is_never_narrower_than_its_longest_word():
    long = "Testa N Provider MD, Test Clinic 1 Example Way Testville OR 97000 and more words to make it wide"
    table = f"<table><tr><td>CONDITION NAME</td><td>active</td><td>2026/12/10</td><td>{long}</td><td>{long}</td></tr></table>"
    (row,) = rows(cda(section("R", table)))
    edges = [0, *(c.right for c in row.cells)]
    widths = [b - a for a, b in itertools.pairwise(edges)]
    gaps = 2 * row.gap
    assert widths[2] >= text_width("2026/12/10", _font("Arial", False, False), 9) + gaps and widths[1] >= text_width("active", _font("Arial", False, False), 9) + gaps
    assert row.cells[-1].right == pytest.approx(468)
