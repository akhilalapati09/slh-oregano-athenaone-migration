-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts and names only - no patient data. Each statement is one report: P3A, P3B, P3C (the file name prefix + A, B, C).
-- P3 (ONA lead 12/11, GChat): athena's patient notes should come from the "Patient Alert Notes" box on PM's Additional tab,
-- not the "Patient Notes" box. Our PM_E01 fills Notes from PatientProfile.ProfileNotes. Find the alert-notes column.
-- P3A: every column in the PM database whose name mentions alert (table, column, type) - names only.
SELECT s.name AS schema_name, t.name AS table_name, c.name AS column_name, ty.name AS data_type, c.max_length
  FROM sys.columns c
  JOIN sys.tables t ON t.object_id = c.object_id
  JOIN sys.schemas s ON s.schema_id = t.schema_id
  JOIN sys.types ty ON ty.user_type_id = c.user_type_id
 WHERE c.name LIKE '%alert%'
 ORDER BY s.name, t.name, c.column_id;
-- P3B: every column of the patient tables whose name mentions note / memo / comment / message - names only.
SELECT t.name AS table_name, c.name AS column_name, ty.name AS data_type, c.max_length
  FROM sys.columns c
  JOIN sys.tables t ON t.object_id = c.object_id
  JOIN sys.types ty ON ty.user_type_id = c.user_type_id
 WHERE t.name LIKE 'Patient%'
   AND (c.name LIKE '%note%' OR c.name LIKE '%memo%' OR c.name LIKE '%comment%' OR c.name LIKE '%message%')
 ORDER BY t.name, c.column_id;
-- P3C: tables whose name mentions alert, with their row counts from the catalog (no values read).
SELECT t.name AS table_name, SUM(ps.row_count) AS table_rows
  FROM sys.tables t
  JOIN sys.dm_db_partition_stats ps ON ps.object_id = t.object_id AND ps.index_id IN (0, 1)
 WHERE t.name LIKE '%alert%'
 GROUP BY t.name
 ORDER BY t.name;
