"""The Phase 1 load builder: turns a finished migration run into athena import files under <client>/athena-loads/<load_id>/.

    load = build_full_load(ctx, run)      # run.load_id and run.etl_run set; Load(status="awaiting_approval")
"""
from __future__ import annotations

import re

LOADS_DIR = "athena-loads"
HASHES_DIR = "_hashes"                  # operator artefacts in the load folder: never copied to approved/
RECONCILIATION = "reconciliation.json"
EXPORT_CHECK_FILE = "demographicsmatch.csv"   # etl-done: proof that the ETL run's export reached S3
_LOAD_ID = re.compile(r"L[0-9]{3,}")


def export_prefix(client: str, etl_run: int) -> str:
    """Where etl/run_etl.py step 55_export puts ETL run N's athena files."""
    return f"{client}/extracts/run_{etl_run}/"


def load_prefix(client: str, load_id: str) -> str:
    if not _LOAD_ID.fullmatch(load_id):
        raise ValueError("invalid load id")
    return f"{client}/{LOADS_DIR}/{load_id}/"
