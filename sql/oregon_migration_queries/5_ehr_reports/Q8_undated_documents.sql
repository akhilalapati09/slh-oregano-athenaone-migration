-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q8) is the report id.
-- Q8 (mapping sheet #12, ONA lead 11/29: "which document type has no date?"). Documents of the practice's patients whose
-- clinical date athena cannot take, by document type and status. athena needs a date that is not in the future.
-- CLINICALDATE = microseconds since 01/01/1960: blank = no date, 0 = exactly 01/01/1960 (a default, not a real date),
-- negative = before 1960, larger than now = in the future. has_created_date = how many of them have a database creation
-- date (DB_CREATE_DATE), the fallback we would propose.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
docs AS (
  SELECT NVL(t.DESCRIPTION, 'type ' || d.DOCTYPE) AS document_type, NVL(d.STATUS, '-') AS status, d.CLINICALDATE AS cd,
         d.DB_CREATE_DATE AS created, d.PID AS patient
    FROM ML.DOCUMENT d
    JOIN pats p            ON p.pid = d.PID
    LEFT JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
   WHERE d.CLINICALDATE IS NULL OR d.CLINICALDATE <= 0
      OR d.CLINICALDATE > (SYSDATE - DATE '1960-01-01') * 86400000000)
SELECT /*csv*/ document_type, status, COUNT(*) AS documents, COUNT(DISTINCT patient) AS patients,
       SUM(CASE WHEN cd IS NULL THEN 1 ELSE 0 END) AS no_date,
       SUM(CASE WHEN cd = 0 THEN 1 ELSE 0 END) AS date_01_01_1960,
       SUM(CASE WHEN cd < 0 THEN 1 ELSE 0 END) AS before_1960,
       SUM(CASE WHEN cd > 0 THEN 1 ELSE 0 END) AS future_date,
       SUM(CASE WHEN created IS NOT NULL THEN 1 ELSE 0 END) AS has_created_date
  FROM docs
 GROUP BY document_type, status
 ORDER BY documents DESC;
