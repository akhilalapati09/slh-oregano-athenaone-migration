"""The staging database oregano_stage vs the ETL: every table 10_src_views.sql reads from $(SRC_DB) is shipped by the agent and
loaded by the sync loader, and etl/sql/stage/00_stage_init.sql creates the bookkeeping tables the loader writes. Text only:
no SQL Server, no AWS. (Columns are not checked here: the staging columns come from the live source schema shipped with
each run, _columns.csv.gz, which is not in the repo.)   python -m pytest etl/tests/test_stage_schema.py -q"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from oregon_sync.agent.sources import pm
from oregon_sync.controller import stage_schema

ETL = Path(__file__).resolve().parent.parent
INIT = ETL / "sql" / "stage" / "00_stage_init.sql"


def src_tables() -> set[str]:
    sql = (ETL / "sql" / "10_src_views.sql").read_text(encoding="utf-8")
    return set(re.findall(r"\$\(SRC_DB\)\.dbo\.\[?([A-Za-z_][A-Za-z0-9_]*)\]?", sql))


def init_sql() -> str:
    return INIT.read_text(encoding="utf-8")


def table_columns(sql: str, table: str) -> list[str]:
    body = re.search(rf"CREATE TABLE {re.escape(table)} \((.*?)\);", sql, re.S).group(1)
    return [line.split()[0] for line in body.split(",\n") if line.split() and not line.split()[0].startswith("CONSTRAINT")]


def test_stage_schema_has_every_table_10_src_views_reads():
    tables = src_tables()
    assert len(tables) == 16, sorted(tables)
    shipped = set(pm.PM_TABLES) | set(pm.PM_REFERENCE)
    assert tables <= shipped, sorted(tables - shipped)
    assert tables <= {s.table for s in stage_schema.TABLES}, sorted(tables - {s.table for s in stage_schema.TABLES})


def test_stage_init_is_idempotent_and_named_by_variable():
    sql = init_sql()
    assert "IF DB_ID(N'$(STAGE_DB)') IS NULL\n    CREATE DATABASE [$(STAGE_DB)];" in sql
    assert "USE [$(STAGE_DB)];" in sql and "oregano_stage" not in sql.split("*/", 1)[1]
    for schema in ("land", "ehr", "stage"):
        assert f"IF SCHEMA_ID(N'{schema}') IS NULL EXEC (N'CREATE SCHEMA {schema}');" in sql
    creates = re.findall(r"CREATE TABLE (\S+) \(", sql)
    assert creates == ["stage.batch_log", "stage.patient_batch", "stage.source_columns", "stage.appt_clinical_link"]
    for table in creates:
        assert f"IF OBJECT_ID(N'{table}', N'U') IS NULL\nCREATE TABLE {table} (" in sql, table


def test_stage_init_creates_no_data_tables_and_no_row_hash_table():
    sql = init_sql()
    assert "out_row_hash" not in sql
    for table in (*pm.PM_TABLES, *pm.PM_REFERENCE):
        assert not re.search(rf"\b{table}\b", sql), table
    assert not re.search(r"(?i)\b(DROP|TRUNCATE|DELETE)\b", sql)


def test_stage_init_bookkeeping_columns_are_the_ones_the_loader_writes():
    sql = init_sql()
    assert table_columns(sql, "stage.batch_log") == [
        "run_id", "batch_id", "table_name", "rows_landed", "rows_loaded", "conversion_nulls", "loaded_at"]
    assert "PRIMARY KEY (run_id, batch_id, table_name)" in sql
    assert table_columns(sql, "stage.patient_batch") == ["patient_profile_id", "run_id", "batch_id", "loaded_at"]
    assert "patient_profile_id bigint NOT NULL PRIMARY KEY" in sql
    assert table_columns(sql, "stage.appt_clinical_link") == ["appointments_id", "segment", "src_record_id", "link_rule"]
    assert table_columns(sql, "stage.source_columns") == [
        "run_id", "table_name", "column_name", "ordinal_position", "data_type", "character_maximum_length",
        "numeric_precision", "numeric_scale", "datetime_precision", "is_nullable"]
    loader = stage_schema.source_columns_sql("r1", "/data/sync/r1/_columns.csv", 1)
    assert ", ".join(table_columns(sql, "stage.source_columns")) in " ".join(loader.split())


def test_stage_init_run_command_fetches_the_password_on_the_box_and_has_no_other_sqlcmd_variable():
    """The header gives the exact command (SA_ENV convention: password from Secrets Manager into SQLCMDPASSWORD, never
    typed). sqlcmd substitutes $(...) even inside comments, so the command uses backticks and the file has no $( but
    $(STAGE_DB)."""
    sql = init_sql()
    header = sql.split("*/", 1)[0]
    assert "SEC=`grep SA_SECRET_ARN /etc/slh-migration/restore.env | cut -d\"'\" -f2`" in header
    assert ("SQLCMDPASSWORD=`aws secretsmanager get-secret-value --region us-east-1 --secret-id \"$SEC\" --query SecretString "
            "--output text`") in " ".join(line.strip().rstrip("\\").strip() for line in header.splitlines())
    assert "export SQLCMDPASSWORD" in header and "unset SQLCMDPASSWORD" in header
    assert '/opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -b -d master -v STAGE_DB="oregano_stage" -i 00_stage_init.sql' \
           in header
    assert set(re.findall(r"\$\([^)]*\)", sql)) == {"$(STAGE_DB)"}


def test_stage_init_lines_fit():
    assert max(len(line) for line in init_sql().splitlines()) <= 130


# ---------- run_etl.py --src-db ----------

def _run_etl(monkeypatch):
    monkeypatch.syspath_prepend(str(ETL.parent / "aws" / "monitor"))
    monkeypatch.syspath_prepend(str(ETL))
    import run_etl
    return run_etl


def test_src_db_override_passed_to_every_step(monkeypatch):
    run_etl = _run_etl(monkeypatch)
    cfg = run_etl.CLIENTS["oregano"]
    variables = run_etl.step_vars(cfg, "oregano_stage", "1900-01-01", False, "2026-11-23")
    assert variables == {"WORK_DB": cfg["work_db"], "SRC_DB": "oregano_stage", "RUN_ID": "0",
                         "RECORD_CATEGORY": cfg["record_category"], "FROM_DATE": "1900-01-01",
                         "EHR_RECORD_CATEGORY": cfg["ehr_record_category"], "XW_BLOCKING": "0", "TODAY": "2026-11-23"}
    assert run_etl.step_vars(cfg, None, "1900-01-01", True, "2026-11-23")["SRC_DB"] == cfg["src_db"] == "athenapm_oregano"

    class FakeAws:  # every step's SQL goes through Runner.sql, which hands all variables to sqlcmd
        scripts: list[str] = []

        def run(self, iid, script, wait_s, comment):
            self.scripts.append(script)
            return "@@RC=0\n", ""

    runner = object.__new__(run_etl.Runner)
    runner.cfg, runner.client, runner.iid, runner.aws, runner.vars = cfg, "oregano", "i-0", FakeAws(), variables
    for _num, name, file, db in run_etl.STEPS:
        if file:
            assert runner.sql(runner.step_sql(name), db=db) == (0, "")
    assert len(FakeAws.scripts) == sum(1 for step in run_etl.STEPS if step[2])
    assert all('-v WORK_DB="oregano_migration" -v SRC_DB="oregano_stage" ' in s for s in FakeAws.scripts)


@pytest.mark.parametrize("value", ["oregano_stage", "athenapm_oregano", "_x1"])
def test_src_db_name_accepts_plain_database_names(monkeypatch, value):
    assert _run_etl(monkeypatch).src_db_name(value) == value


@pytest.mark.parametrize("value", ["", "1db", "db name", "db;DROP", 'db"', "$(x)", "db]"])
def test_src_db_name_refuses_anything_else(monkeypatch, value):
    with pytest.raises(argparse.ArgumentTypeError):
        _run_etl(monkeypatch).src_db_name(value)
