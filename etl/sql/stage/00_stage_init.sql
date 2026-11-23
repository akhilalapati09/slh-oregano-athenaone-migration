/* 00_stage_init - the staging database of the Oregon migration sync on the box (default name oregano_stage). The sync
   loader (oregon_sync/controller/box.py) lands each batch's PM / EHR files here; the ETL then runs against it with
   python etl/run_etl.py <client> --src-db oregano_stage.
   Idempotent, run once by the operator on the box against master (sa password fetched on the box, never typed):
     sqlcmd -S localhost -U sa -C -b -d master -v STAGE_DB="oregano_stage" -i 00_stage_init.sql
   Creates only the database, the schemas and the loader's bookkeeping tables: the PM tables (dbo.<Table>, same columns as
   the source) and the EHR segment tables (ehr.<segment file>) are created by the loader from the schema shipped with
   each run. land.* holds one batch's raw text while it loads. No PHI here. */
SET NOCOUNT ON;
IF DB_ID(N'$(STAGE_DB)') IS NULL
    CREATE DATABASE [$(STAGE_DB)];
GO
ALTER DATABASE [$(STAGE_DB)] SET RECOVERY SIMPLE;  -- rebuildable from S3: bulk loads need no log backups
GO
USE [$(STAGE_DB)];
GO
IF SCHEMA_ID(N'land') IS NULL EXEC (N'CREATE SCHEMA land');
IF SCHEMA_ID(N'ehr') IS NULL EXEC (N'CREATE SCHEMA ehr');
IF SCHEMA_ID(N'stage') IS NULL EXEC (N'CREATE SCHEMA stage');
GO

-- one row per (batch, table) per load: rows in the file, rows inserted, non-empty values that did not convert
IF OBJECT_ID(N'stage.batch_log', N'U') IS NULL
CREATE TABLE stage.batch_log (
    run_id varchar(64) NOT NULL,
    batch_id varchar(64) NOT NULL,
    table_name sysname NOT NULL,
    rows_landed bigint NOT NULL,
    rows_loaded bigint NOT NULL,
    conversion_nulls bigint NOT NULL,
    loaded_at datetime2(0) NOT NULL,
    CONSTRAINT pk_batch_log PRIMARY KEY (run_id, batch_id, table_name)
);

-- which batch last loaded each patient (a re-extracted patient moves to the newer batch)
IF OBJECT_ID(N'stage.patient_batch', N'U') IS NULL
CREATE TABLE stage.patient_batch (
    patient_profile_id bigint NOT NULL PRIMARY KEY,
    run_id varchar(64) NOT NULL,
    batch_id varchar(64) NOT NULL,
    loaded_at datetime2(0) NOT NULL
);

-- the source schema (INFORMATION_SCHEMA.COLUMNS of the PM tables) shipped with a run's first batch
IF OBJECT_ID(N'stage.source_columns', N'U') IS NULL
CREATE TABLE stage.source_columns (
    run_id varchar(64) NOT NULL,
    table_name sysname NOT NULL,
    column_name sysname NOT NULL,
    ordinal_position int NOT NULL,
    data_type sysname NOT NULL,
    character_maximum_length int NULL,
    numeric_precision int NULL,
    numeric_scale int NULL,
    datetime_precision int NULL,
    is_nullable varchar(3) NOT NULL,
    CONSTRAINT pk_source_columns PRIMARY KEY (run_id, table_name, column_name)
);

-- PM appointment -> EHR clinical record links (written by a later step)
IF OBJECT_ID(N'stage.appt_clinical_link', N'U') IS NULL
CREATE TABLE stage.appt_clinical_link (
    appointments_id bigint NOT NULL,
    segment varchar(4) NOT NULL,
    src_record_id varchar(64) NOT NULL,
    link_rule varchar(20) NOT NULL
);
GO
