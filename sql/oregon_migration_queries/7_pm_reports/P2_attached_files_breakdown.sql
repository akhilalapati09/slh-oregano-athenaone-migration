-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts only - no patient data, no file names. Each statement is one report: P2A, P2B, P2C.
-- P2 (mapping sheet #8): size and shape of the files in dbo.PatientProfileAttachment (columns from P1A, 2026-12-04:
-- Data image = the file, Name = file name, Type, ReportTypeCodeMId -> MedLists, Created, PatientProfileId). P1B (catalog
-- sizes) failed on the agent's login, so the bytes are summed with DATALENGTH(Data). Patient included = the PM rule
-- (status not 'Obsolete...' and pstatus <> 'O', as LIST_PATIENTS_SQL / etl 30_xform_patient). Run after hours (live PM).
-- P2A: by file extension (from Name, never the name itself) and Type.
WITH f AS (
  SELECT CASE WHEN CHARINDEX('.', REVERSE(a.Name)) BETWEEN 2 AND 6
              THEN LOWER(RIGHT(a.Name, CHARINDEX('.', REVERSE(a.Name)) - 1)) ELSE '<none>' END AS file_extension,
         ISNULL(a.Type, '<blank>') AS attachment_type, a.PatientProfileId AS owner,
         CAST(ISNULL(DATALENGTH(a.Data), 0) AS BIGINT) AS bytes, a.Created,
         CASE WHEN ISNULL(s.Description, '') LIKE 'Obsolete%' OR ISNULL(p.pstatus, 'A') = 'O' THEN 0 ELSE 1 END AS included
    FROM dbo.PatientProfileAttachment a
    LEFT JOIN dbo.PatientProfile p ON p.PatientProfileId = a.PatientProfileId
    LEFT JOIN dbo.MedLists s       ON s.MedListsId = p.PatientStatusMId)
SELECT file_extension, attachment_type, COUNT(*) AS files, COUNT(DISTINCT owner) AS patients,
       SUM(included) AS files_included_patients, SUM(CASE WHEN bytes = 0 THEN 1 ELSE 0 END) AS empty_files,
       CAST(SUM(bytes) / 1073741824.0 AS DECIMAL(12, 2)) AS total_gb,
       CAST(SUM(CASE WHEN included = 1 THEN bytes ELSE 0 END) / 1073741824.0 AS DECIMAL(12, 2)) AS included_gb,
       CAST(MAX(bytes) / 1048576.0 AS DECIMAL(12, 2)) AS largest_mb,
       SUM(CASE WHEN bytes > 52428800 THEN 1 ELSE 0 END) AS over_50_mb,
       MIN(YEAR(Created)) AS first_year, MAX(YEAR(Created)) AS last_year
  FROM f
 GROUP BY file_extension, attachment_type
 ORDER BY files DESC;
-- P2B: by year created.
SELECT YEAR(a.Created) AS created_year, COUNT(*) AS files, COUNT(DISTINCT a.PatientProfileId) AS patients,
       CAST(SUM(CAST(ISNULL(DATALENGTH(a.Data), 0) AS BIGINT)) / 1073741824.0 AS DECIMAL(12, 2)) AS total_gb
  FROM dbo.PatientProfileAttachment a
 GROUP BY YEAR(a.Created)
 ORDER BY created_year;
-- P2C: by report type (MedLists description of ReportTypeCodeMId).
SELECT ISNULL(m.Description, '<no report type>') AS report_type, COUNT(*) AS files,
       COUNT(DISTINCT a.PatientProfileId) AS patients,
       CAST(SUM(CAST(ISNULL(DATALENGTH(a.Data), 0) AS BIGINT)) / 1073741824.0 AS DECIMAL(12, 2)) AS total_gb
  FROM dbo.PatientProfileAttachment a
  LEFT JOIN dbo.MedLists m ON m.MedListsId = a.ReportTypeCodeMId
 GROUP BY ISNULL(m.Description, '<no report type>')
 ORDER BY files DESC;
