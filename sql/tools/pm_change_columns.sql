/* pm_change_columns.sql - run in the monitor app's SQL tab (or SSMS) on the box, connected to athenapm_oregano (restored copy).
   READ-ONLY (T-SQL, SQL Server). Counts and metadata only - NO patient values. Safe to send the results back.
   Goal (M0 Task 0.1 Step 2): for the 12 PM tables the ETL reads (etl/sql/10_src_views.sql), find the columns that could
   detect changes - name LIKE %Modified% / %Created% / %Updated%, or type timestamp/rowversion - and show per table the
   row count and how many rows have NULL in each candidate. A column is only trustworthy for change detection when it is
   a datetime/rowversion type with 0 NULLs (or a NULL count we can explain); anything else is rejected and the app falls
   back to row fingerprints.
   Nothing is created or changed: the only SQL built dynamically is one SELECT, assembled from INFORMATION_SCHEMA.COLUMNS
   with QUOTENAME and run with sp_executesql. Every statement is a SELECT: nothing is written, no temp table,
   no table variable. The 12 table names live in one text variable (@tables). No GO, no USE.
   Result sets: 1 database name; 2 the tables found (expect 12 rows); 3 candidate columns; 4 row count + NULL count per candidate
   (a table with no candidate column still gets one row: column_name NULL, null_count NULL). */
SET NOCOUNT ON;

DECLARE @tables nvarchar(400) = N'|PatientProfile|PatientRace|PatientEthnicity|Guarantor|Employer|PatientContacts|'
                              + N'PatientRelationship|PatientInsurance|Appointments|PatientVisit|PatientVisitDiags|PatientVisitProcs|';

-- 1. Which database this ran against (expect athenapm_oregano)
SELECT DB_NAME() AS database_name;

-- 2. Which of the 12 tables exist in dbo (expect 12 rows; a table not listed here is missing and absent from result 3 and 4)
SELECT t.TABLE_NAME AS table_found_in_dbo
  FROM INFORMATION_SCHEMA.TABLES t
 WHERE t.TABLE_SCHEMA = 'dbo' AND t.TABLE_TYPE = 'BASE TABLE' AND CHARINDEX(N'|' + t.TABLE_NAME + N'|', @tables) > 0
 ORDER BY t.TABLE_NAME;

-- 3. Candidate change columns (INFORMATION_SCHEMA reports rowversion as data type 'timestamp')
SELECT c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, c.IS_NULLABLE, c.ORDINAL_POSITION
  FROM INFORMATION_SCHEMA.COLUMNS c
 WHERE c.TABLE_SCHEMA = 'dbo' AND CHARINDEX(N'|' + c.TABLE_NAME + N'|', @tables) > 0
   AND (c.COLUMN_NAME LIKE '%Modified%' OR c.COLUMN_NAME LIKE '%Created%' OR c.COLUMN_NAME LIKE '%Updated%'
        OR c.DATA_TYPE IN ('timestamp', 'rowversion'))
 ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION;

-- 4. Per table COUNT(*) and, per candidate column, the number of NULLs (one SELECT built from the catalog, run below)
DECLARE @sql nvarchar(max);
SELECT @sql = STUFF((
  SELECT ' UNION ALL SELECT N''' + REPLACE(t.TABLE_NAME, '''', '''''') + ''' AS table_name, '
       + CASE WHEN c.COLUMN_NAME IS NULL THEN 'CAST(NULL AS sysname)'
              ELSE 'N''' + REPLACE(c.COLUMN_NAME, '''', '''''') + '''' END + ' AS column_name, '
       + 'COUNT_BIG(*) AS row_count, '
       + CASE WHEN c.COLUMN_NAME IS NULL THEN 'CAST(NULL AS bigint)'
              ELSE 'SUM(CAST(CASE WHEN ' + QUOTENAME(c.COLUMN_NAME) + ' IS NULL THEN 1 ELSE 0 END AS bigint))' END
       + ' AS null_count FROM dbo.' + QUOTENAME(t.TABLE_NAME)
    FROM INFORMATION_SCHEMA.TABLES t
    LEFT JOIN INFORMATION_SCHEMA.COLUMNS c
      ON c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME
     AND (c.COLUMN_NAME LIKE '%Modified%' OR c.COLUMN_NAME LIKE '%Created%' OR c.COLUMN_NAME LIKE '%Updated%'
          OR c.DATA_TYPE IN ('timestamp', 'rowversion'))
   WHERE t.TABLE_SCHEMA = 'dbo' AND t.TABLE_TYPE = 'BASE TABLE' AND CHARINDEX(N'|' + t.TABLE_NAME + N'|', @tables) > 0
   ORDER BY t.TABLE_NAME, c.ORDINAL_POSITION
  FOR XML PATH(''), TYPE).value('.', 'nvarchar(max)'), 1, 11, '');

IF @sql IS NULL
  SELECT CAST('none of the 12 tables found in dbo - wrong database?' AS varchar(100)) AS problem;
ELSE
BEGIN
  SET @sql = N'SELECT * FROM (' + @sql + N') x ORDER BY table_name, column_name';
  EXEC sp_executesql @sql;
END;
