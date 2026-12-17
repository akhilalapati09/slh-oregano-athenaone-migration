"""What the athenaFlow print of one visit note shows, taken from the stored note and the print fields of the EHR.

    page = page_of(row, ["{\\rtf1 ...}", "addendum"], names, locations)     # None: the note only points to an attached file

Pure rules, shared by the agent (extract_note_text with pdf=true) and the operator's encounter_pdf tool; note_pdf draws the page.
All of it comes from the EHR, never from PM, because the two differ. row: the S09 columns + print_home_phone, print_provider,
print_signatures, print_header = {middle, work_phone, insurance: {name, plan, group}}, print_filed = [{time, note}]."""
from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from oregon_sync.agent.note_text import RTF_START, rtf_end
from oregon_sync.agent.rtf_reader import ends_with_par, paragraphs, read_rtf
from oregon_sync.common.encounter_notes import ATTACHMENT_LINE, note_kind, split_sections

ATTACHMENT = "External Attachment"
BLOCK_START = re.compile(r"\r?\n(?=_{20,}[ \t]*\r?\n\s*External Attachment:)")
BLOCK_COMMENT = re.compile(r"^\s*Comment:[ \t]*(.*?)\s*$", re.MULTILINE)
INSURANCE_LETTERS = 8                  # athenaFlow prints only the first letters of the insurance name


class Location(NamedTuple):
    address: str
    phone: str


@dataclass(frozen=True)
class Page:
    """Everything printed for one note."""
    document_id: str
    document_type: str
    title: str
    provider: str
    location: str
    address: str
    phone: str
    patient: str
    sex: str
    dob: str
    chart: str
    home_phone: str
    insurance: str
    external: bool                     # an attachment block is stored: "This document contains external references"
    rtf_parts: tuple[str, ...]         # the note, then the addenda stored as RTF
    text_parts: tuple[str, ...]        # text stored outside RTF: plain-text notes and addenda
    attachments: tuple[tuple[str, str], ...]     # (attachment block as stored, its "Filed automatically" line or "")
    filed_missing: bool                # the stored import times do not fit the attachment blocks
    signatures: tuple[str, ...]

    @property
    def missing(self) -> tuple[str, ...]:
        """The details the print would show and the EHR did not give."""
        empty = [k for k in ("signatures", "home_phone", "address", "insurance") if not getattr(self, k)]
        return (*empty, *(["filed"] if self.filed_missing else []))


# ---------- text rules ----------

def plain_text(rtf: str) -> str:
    return "\n".join(p.text for p in paragraphs(read_rtf(rtf))) + ("\n" if ends_with_par(rtf) else "")


def _whole_text(raw: str) -> str:
    """The text of a stored note: RTF bodies as text, the plain text around them as it is."""
    out, pos = [], 0
    while (start := raw.find(RTF_START, pos)) >= 0:
        end = rtf_end(raw, start)
        out += [raw[pos:start], "\n", plain_text(raw[start:end])]
        pos = end
    return "".join(out) + raw[pos:]


def _is_attachment_block(text: str) -> bool:
    return ATTACHMENT in text and all(ATTACHMENT_LINE.match(line) for line in text.splitlines() if line.strip())


def split_note(raw: str) -> tuple[list[str], str]:
    """(the RTF bodies, the plain text around them, as stored). athenaFlow may store an attachment block as an RTF of its
    own before the letter; it prints it after the letter as plain text, so it is returned as text (EHR prints of 12/16)."""
    bodies, plain, pos = [], [], 0
    while (start := raw.find(RTF_START, pos)) >= 0:
        end = rtf_end(raw, start)
        plain.append(raw[pos:start])
        text = plain_text(raw[start:end])
        if _is_attachment_block(text):
            plain.append(text)
        else:
            bodies.append(raw[start:end])
        pos = end
    text = "".join([*plain, raw[pos:]])
    return bodies, text if text.strip() else ""


def phone_text(value: str) -> str:
    digits = re.sub(r"\D", "", value or "")
    return f"({digits[:3]}){digits[3:6]}-{digits[6:]}" if len(digits) == 10 else (value or "").strip()


def note_title(description: str, doc_type: str) -> str:
    """The description repeats '<type> <date> - ' or '<type> - ' before the title; athenaFlow prints only the title."""
    return re.sub(rf"^\s*{re.escape(doc_type)}(?:\s+\d{{2}}/\d{{2}}/\d{{4}})?\s*-\s*", "", description).strip() or doc_type


def when_text(value: str) -> str:
    when = dt.datetime.strptime(value, "%m/%d/%Y %H:%M:%S")
    return f"{when:%m/%d/%Y} at {when.strftime('%I:%M %p').lstrip('0')}"


def signature_line(sig: Mapping[str, str]) -> str:
    """athenaFlow prints the name stored at signing ("user"); a later change of the user record does not touch it."""
    return f"Electronically Signed by {sig.get('user') or full_name(sig)} on {when_text(sig['time'])}"


def insurance_line(plan: Mapping[str, str]) -> str:
    """'Ins: Medicare (10) Grp: ...': first letters of the name and the plan code of the EHR's primary plan; "" without one."""
    if not plan.get("name") or not plan.get("plan"):
        return ""
    return f"Ins: {plan['name'][:INSURANCE_LETTERS]} ({plan['plan']})" + (f" Grp: {plan['group']}" if plan.get("group") else "")


def attachment_blocks(text: str, filed: list[Mapping[str, str]]) -> tuple[list[tuple[str, str]], str, bool]:
    """(attachment blocks with their "Filed automatically" lines, the text of a note without blocks, whether those lines are
    missing). Block n belongs to import n, which carries the same comment; when they do not fit, no time is guessed.
    A document that was imported as a whole ("Imported By:") has no such line."""
    before, *blocks = BLOCK_START.split("\n" + text)
    before = before.strip("\r\n")
    if not blocks:
        return [], before, bool(filed)
    comments = [m.group(1) if (m := BLOCK_COMMENT.search(b)) else "" for b in blocks]
    fits = [f"Attachment: {c}" for c in comments] == [f["note"].strip() for f in filed]
    lines = [f"Filed automatically (without signature) on {when_text(f['time'])}" for f in filed] if fits else [""] * len(blocks)
    if before.strip():
        blocks[0] = f"{before}\n{blocks[0]}"
    return [(b, line) for b, line in zip(blocks, lines, strict=True)], "", not fits and "Imported By:" not in before


# ---------- names ----------

def full_name(parts: Mapping[str, str]) -> str:
    """'First Middle Last Suffix' as the athenaFlow print shows a user; some last names already end in the suffix."""
    name = " ".join(v for k in ("first", "middle", "last") if (v := (parts.get(k) or "").strip()))
    suffix = (parts.get("suffix") or "").strip()
    return f"{name} {suffix}" if suffix and not name.upper().endswith(suffix.upper()) else name


def display_name(signed_by: str) -> str:
    """'Last Suffix, First' (signer name of the note list) -> 'First Last Suffix'."""
    last, _, first = signed_by.partition(",")
    return f"{first.strip()} {last.strip()}".strip()


def provider_name(row: Mapping[str, str], names: Mapping[str, str]) -> str:
    """The note owner, as printed by athenaFlow; the signer when the owner has no name."""
    printed = full_name(json.loads(row["print_provider"])) if row.get("print_provider") else ""
    return printed or display_name(names.get(row["src_owner_pvid"]) or row["src_signed_by"])


def clinic_location(row: Mapping[str, str]) -> Location:
    """The two clinic lines of the header from the EHR location table (LOCREG), as athenaFlow prints them. A location without
    a street and a city has no address; the phone is printed as it is stored."""
    street = " ".join(x for x in (row["line_1"].strip(), row["line_2"].strip()) if x)
    city = row["city"].strip()
    address = f"{street}  {city}, {row['state'].strip()} {row['zip'].strip()}".strip() if street and city else ""
    phone, fax = row["phone"].strip(), row["fax"].strip()
    return Location(address, f"{phone}  Fax: {fax}" if phone and fax else phone)


# ---------- one note -> one page ----------

def page_of(row: Mapping[str, str], raws: Sequence[str], names: Mapping[str, str],
            locations: Mapping[str, Location]) -> Page | None:
    """raws: the stored text of the note, then of its addenda. None when the note only points to an attached file."""
    text = _whole_text(raws[0])
    if note_kind(row["src_doc_type"], text, split_sections(text).sections) == "ATTACHMENT":
        return None
    split = [split_note(raw) for raw in raws]
    blocks, own_text, filed_missing = attachment_blocks(split[0][1], json.loads(row.get("print_filed") or "[]"))
    text_parts = tuple(t for t in (own_text, *(plain for _bodies, plain in split[1:])) if t)
    header = json.loads(row.get("print_header") or "{}")
    place = locations.get(row["src_location_id"], Location("", ""))
    sex = row["Legal Sex"].strip().upper()
    date = row["Document Date/Time"][:10]
    phones = (("Home", phone_text(row.get("print_home_phone") or "")), ("Work", phone_text(header.get("work_phone") or "")))
    return Page(
        document_id=row["src_document_id"], document_type=row["src_doc_type"],
        title=f"{date} - {row['src_doc_type']}: {note_title(row['Internal Notes/Description'], row['src_doc_type'])}",
        provider=provider_name(row, names), location=row["Department"], address=place.address, phone=place.phone,
        patient=" ".join(n for n in (row["First Name"].strip(), header.get("middle") or "", row["Last Name"].strip()) if n),
        sex="Male" if sex.startswith("M") else "Female" if sex.startswith("F") else "", dob=row["DOB"],
        chart=row["src_ehr_mrn"].strip(), home_phone=" ".join(f"{k}: {v}" for k, v in phones if v),
        insurance=insurance_line(header.get("insurance") or {}),
        external=bool(blocks) or any(ATTACHMENT in t for t in text_parts),
        rtf_parts=tuple(rtf for bodies, _plain in split for rtf in bodies), text_parts=text_parts,
        attachments=tuple(blocks), filed_missing=filed_missing,
        signatures=tuple(signature_line(s) for s in json.loads(row.get("print_signatures") or "[]")))
