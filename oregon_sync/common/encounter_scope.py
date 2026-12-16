"""Which documents are visit notes to pull: every signed ONA visit note of every year (the 5-year window belongs to the athena
update flow, not to the pull). Used by the agent's encounter job and by encounter_plan."""
from __future__ import annotations

from collections.abc import Mapping

VISIT_TYPES = frozenset({"Office Visit", "Telehealth", "Office Procedure", "Consult", "Clinic Consult", "Virtual Check In"})
NOT_PULLED = {"Research Visit": "ASK_ONA",               # a visit or a document? - ONA decides
              "Progress Note - Exp": "SUMMARY_EXPORT"}   # 'Transition of Care' XML export, no note text (12/15)
ONA_OWNED = frozenset({"OWNER", "SIGNER", "BOTH"})
PULL = "PULL"


def decision(row: Mapping[str, str]) -> str:
    """PULL, or the reason this document is not pulled as a visit note."""
    if row["practice_owned"] == "UNCONFIRMED":
        raise ValueError("USER_LIST_MISSING")
    if row["src_doc_type"] in NOT_PULLED:
        return NOT_PULLED[row["src_doc_type"]]
    if row["src_doc_type"] not in VISIT_TYPES:
        return "NOT_A_VISIT"
    if row["src_status"] != "S":
        return "NOT_SIGNED"
    if row["practice_owned"] not in ONA_OWNED:
        return "NOT_ONA"
    return PULL if row["Client Record Number 1"].strip() else "NO_PM_ID"
