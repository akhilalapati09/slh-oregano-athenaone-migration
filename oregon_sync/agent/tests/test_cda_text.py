"""Unit tests for oregon_sync/agent/cda_text.py: an HL7 CDA document (the XML notes held in ML.DOCDATA2) as readable text
for the encounter PDF. Synthetic documents only (TESTPATIENT).
   py -m pytest oregon_sync/agent/tests/test_cda_text.py -q"""
from __future__ import annotations

import pytest

from oregon_sync.agent.cda_text import CdaUnreadable, cda_text


def cda(body: str, title: str = "Lab Report", time: str = "20240502103000-0700", author: str = "") -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?><ClinicalDocument xmlns="urn:hl7-org:v3">'
            f'<title>{title}</title><effectiveTime value="{time}"/>'
            f'<recordTarget><patientRole><patient><name><given>TEST</given><family>TESTPATIENT</family></name>'
            f'</patient></patientRole></recordTarget>{author}'
            f'<component><structuredBody>{body}</structuredBody></component></ClinicalDocument>').encode()


def section(title: str, text: str) -> str:
    return f"<component><section><title>{title}</title><text>{text}</text></section></component>"


def test_title_date_and_section_heading_come_first():
    out = cda_text(cda(section("Results", "<paragraph>All normal.</paragraph>")))
    assert out.splitlines()[:5] == ["Lab Report", "Date: 05/02/2024 10:30", "", "Results", "All normal."]


def test_the_patient_block_of_the_header_is_not_repeated():
    assert "TESTPATIENT" not in cda_text(cda(section("Results", "<paragraph>ok</paragraph>")))


def test_author_is_shown_when_present():
    author = ("<author><assignedAuthor><assignedPerson><name><given>Testa</given><family>Provider</family>"
              "<suffix>MD</suffix></name></assignedPerson></assignedAuthor></author>")
    assert "Author: Testa Provider MD" in cda_text(cda(section("A", "x"), author=author)).splitlines()


def test_line_breaks_and_inline_content_keep_their_lines():
    out = cda_text(cda(section("Impression", "Line one<br/>Line <content>two</content><br/>Line three")))
    assert ["Line one", "Line two", "Line three"] == out.splitlines()[-3:]


def test_table_rows_are_one_line_each_with_the_header_row_first():
    table = ("<table><caption>CBC</caption><thead><tr><th>Test</th><th>Result</th></tr></thead>"
             "<tbody><tr><td>WBC</td><td>6.1</td></tr><tr><td>HGB</td><td><content>13.2</content></td></tr></tbody></table>")
    assert cda_text(cda(section("Results", table))).splitlines()[-4:] == ["CBC", "Test | Result", "WBC | 6.1", "HGB | 13.2"]


def test_list_items_are_bulleted():
    out = cda_text(cda(section("Plan", "<list><item>Rest</item><item>Fluids <content>daily</content></item></list>")))
    assert out.splitlines()[-2:] == ["- Rest", "- Fluids daily"]


def test_nested_sections_and_footnotes_are_kept():
    inner = "<component><section><title>Sub</title><text>inner text</text></section></component>"
    body = f"<component><section><title>Outer</title><text><footnote>see note</footnote></text>{inner}</section></component>"
    assert cda_text(cda(body)).splitlines()[-5:] == ["Outer", "see note", "", "Sub", "inner text"]


def test_whitespace_inside_a_paragraph_is_collapsed():
    assert cda_text(cda(section("A", "<paragraph>  a\n   b\t c  </paragraph>"))).splitlines()[-1] == "a b c"


def test_a_document_without_a_date_has_no_date_line():
    out = cda_text(cda(section("A", "x"), time=""))
    assert not any(line.startswith("Date:") for line in out.splitlines())


@pytest.mark.parametrize("data", [b"<not xml", b"<Report>plain</Report>", b""])
def test_text_that_is_not_a_cda_document_is_refused(data):
    with pytest.raises(CdaUnreadable):
        cda_text(data)


def test_a_non_xml_body_is_refused():
    data = (b'<ClinicalDocument xmlns="urn:hl7-org:v3"><title>Scan</title><component><nonXMLBody>'
            b'<text mediaType="application/pdf" representation="B64">JVBERi0=</text></nonXMLBody></component>'
            b'</ClinicalDocument>')
    with pytest.raises(CdaUnreadable, match="NON_XML_BODY"):
        cda_text(data)


def test_an_entity_declaration_is_refused():
    data = (b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x "boom">]>'
            b'<ClinicalDocument xmlns="urn:hl7-org:v3"><title>&x;</title></ClinicalDocument>')
    with pytest.raises(CdaUnreadable):
        cda_text(data)
