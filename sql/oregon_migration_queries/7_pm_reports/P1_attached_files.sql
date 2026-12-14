-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts and names only - no patient data. Each statement is one report: P1A, P1B, P1C (the file name prefix + A, B, C).
-- P1 (mapping sheet #8, ONA lead 11/29: "Yes, please move files currently held in the athenaPractice (PM) database").
-- Sizes the files stored in dbo.PatientProfileAttachment (140,369 rows in our 11/24 table count) before we design the
-- extract. The agent's PM session is READ COMMITTED with a 30 s lock timeout; none of these reads a file's content.
-- P1A: the table's columns (names and data types only) - which column holds the file, its name, patient and date.
SELECT c.column_id, c.name AS column_name, ty.name AS data_type, c.max_length, c.is_nullable
  FROM sys.columns c
  JOIN sys.types ty ON ty.user_type_id = c.user_type_id
 WHERE c.object_id = OBJECT_ID('dbo.PatientProfileAttachment')
 ORDER BY c.column_id;
-- P1B: rows and storage from the catalog (LOB pages = the stored file bytes). Needs VIEW DATABASE STATE; if the login
-- lacks it this report fails on its own and P1C still gives the row count.
SELECT SUM(CASE WHEN ps.index_id IN (0, 1) THEN ps.row_count ELSE 0 END) AS attachment_rows,
       CAST(SUM(ps.in_row_used_page_count) * 8 / 1048576.0 AS DECIMAL(12, 2)) AS in_row_gb,
       CAST(SUM(ps.lob_used_page_count) * 8 / 1048576.0 AS DECIMAL(12, 2)) AS lob_gb,
       CAST(SUM(ps.row_overflow_used_page_count) * 8 / 1048576.0 AS DECIMAL(12, 2)) AS row_overflow_gb,
       CAST(SUM(ps.used_page_count) * 8 / 1048576.0 AS DECIMAL(12, 2)) AS total_used_gb
  FROM sys.dm_db_partition_stats ps
 WHERE ps.object_id = OBJECT_ID('dbo.PatientProfileAttachment');
-- P1C: row count by counting rows (no column values read).
SELECT COUNT_BIG(*) AS attachment_rows FROM dbo.PatientProfileAttachment;
