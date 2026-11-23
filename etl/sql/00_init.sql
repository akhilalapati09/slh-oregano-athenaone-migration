/* 00_init - working database, schemas and run-metadata tables. Idempotent (creates only what is missing).
   sqlcmd variables: WORK_DB. Runs against master. The restored source database is never touched. */
IF DB_ID('$(WORK_DB)') IS NULL CREATE DATABASE [$(WORK_DB)];
GO
ALTER DATABASE [$(WORK_DB)] SET RECOVERY SIMPLE;
GO
USE [$(WORK_DB)];
GO
IF SCHEMA_ID('src')   IS NULL EXEC('CREATE SCHEMA src');     -- 1 . input: views over the restored source
IF SCHEMA_ID('ref')   IS NULL EXEC('CREATE SCHEMA ref');     -- crosswalks + valid values (loaded from CSV)
IF SCHEMA_ID('xform') IS NULL EXEC('CREATE SCHEMA xform');   -- 2 . processing: rules, source + output values, issues
IF SCHEMA_ID('out')   IS NULL EXEC('CREATE SCHEMA out');     -- 3 . output: athena files, column order only
IF SCHEMA_ID('etl')   IS NULL EXEC('CREATE SCHEMA etl');     -- run metadata (no PHI)
GO
IF OBJECT_ID('etl.run') IS NULL
  CREATE TABLE etl.run (
    run_id      int IDENTITY(1, 1) PRIMARY KEY,
    client      varchar(20)   NOT NULL,
    started_at  datetime2(0)  NOT NULL DEFAULT SYSUTCDATETIME(),
    finished_at datetime2(0)  NULL,
    status      varchar(20)   NOT NULL DEFAULT 'running',     -- running | succeeded | failed
    note        varchar(400)  NULL);
IF OBJECT_ID('etl.step') IS NULL
  CREATE TABLE etl.step (
    run_id      int           NOT NULL,
    step        varchar(40)   NOT NULL,
    started_at  datetime2(0)  NOT NULL DEFAULT SYSUTCDATETIME(),
    finished_at datetime2(0)  NULL,
    rows_out    bigint        NULL,
    status      varchar(20)   NOT NULL DEFAULT 'running',
    message     varchar(2000) NULL,
    CONSTRAINT pk_etl_step PRIMARY KEY (run_id, step));
IF OBJECT_ID('etl.rule_stat') IS NULL
  CREATE TABLE etl.rule_stat (
    run_id int NOT NULL, entity varchar(30) NOT NULL, field varchar(80) NOT NULL, rule_id varchar(40) NOT NULL,
    outcome varchar(200) NOT NULL, records bigint NOT NULL);
IF OBJECT_ID('etl.dq_result') IS NULL
  CREATE TABLE etl.dq_result (
    run_id int NOT NULL, check_id varchar(40) NOT NULL, description varchar(300) NOT NULL,
    actual bigint NOT NULL, threshold bigint NOT NULL, blocking bit NOT NULL, passed bit NOT NULL);
IF OBJECT_ID('etl.recon') IS NULL
  CREATE TABLE etl.recon (
    run_id int NOT NULL, entity varchar(30) NOT NULL, source_rows bigint NOT NULL, included_rows bigint NOT NULL,
    excluded_rows bigint NOT NULL, output_rows bigint NOT NULL, balanced bit NOT NULL);
GO
