"""render_note_samples: stored note text (RTF / plain) -> review PDF with the banner. Synthetic text only.
   py -m pytest oregon_sync/tools/tests/test_render_note_samples.py -q"""
from __future__ import annotations

from pypdf import PdfReader

from oregon_sync.tools import render_note_samples as rn

RTF = "{\\rtf1\\ansi\\deff0 {\\fonttbl{\\f0 Arial;}}\\f0 Synthetic note line one\\par Line two <b> & more\\par}"


def _text(pdf) -> str:
    return " ".join(page.extract_text() for page in PdfReader(str(pdf)).pages)


def test_rtf_becomes_plain_text():
    assert "Synthetic note line one" in rn.note_text(RTF) and "\\par" not in rn.note_text(RTF)
    assert rn.note_text("plain text") == "plain text"


def test_render_writes_banner_header_and_text(tmp_path):
    src = tmp_path / "301_note.rtf"
    src.write_text(RTF, encoding="utf-8")
    dst = tmp_path / "301_note.pdf"
    assert rn.render(src, dst, {"Document type": "Diagnostic Report Other", "Date": "05/06/2021"}) >= 2
    text = _text(dst)
    assert "Sample for review" in text and "Diagnostic Report Other" in text
    assert "Synthetic note line one" in text and "Line two <b> & more" in text


def test_cli_renders_every_note_file_with_index_headers(tmp_path, capsys):
    notes = tmp_path / "in"
    notes.mkdir()
    (notes / "1_note.txt").write_text("alpha", encoding="utf-8")
    (notes / "2_note.rtf").write_text(RTF, encoding="utf-8")
    (notes / "skip.pdf").write_bytes(b"%PDF")
    index = tmp_path / "index.csv"
    index.write_text("file,Document type\n1_note.txt,Counseling\n", encoding="utf-8")
    assert rn.main(["--in", str(notes), "--out", str(tmp_path / "out"), "--index", str(index)]) == 0
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["1_note.pdf", "2_note.pdf"]
    assert "Counseling" in _text(tmp_path / "out" / "1_note.pdf")
    assert "rendered 2" in capsys.readouterr().out


def test_rtf_block_after_a_plain_text_header_is_converted_too():
    # 12/08: 14 of 76 sample notes start with a plain separator line, then the RTF body
    raw = "______ Addendum header (plain)\n" + RTF + "\ntrailing plain line"
    text = rn.note_text(raw)
    assert text.startswith("______ Addendum header (plain)")
    assert "Synthetic note line one" in text and "trailing plain line" in text
    assert r"\par" not in text and r"\rtf1" not in text and "fonttbl" not in text


def test_two_rtf_blocks_and_an_unclosed_block_are_all_converted():
    raw = RTF + "\n---\n" + RTF + "\n" + RTF[:-1]          # last block lost its closing brace
    text = rn.note_text(raw)
    assert text.count("Synthetic note line one") == 3 and r"\par" not in text


def test_text_stored_right_before_the_rtf_is_not_glued_to_its_first_line():
    lines = rn.note_text("  Comment:  EMG{\\rtf1\\ansi Visit Type: new}").splitlines()
    assert [line.strip() for line in lines] == ["Comment:  EMG", "Visit Type: new"]
