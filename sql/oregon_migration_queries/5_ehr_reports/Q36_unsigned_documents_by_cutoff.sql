-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q36) is the report id.
-- Q36 (#13 follow-up, Ken 12/17: 'pull only unsigned dated on/before 11/30'; he sees 1,746). Q9 split by the cutoff:
-- documents of the practice's patients that are not signed - unsigned (U), on hold (H), in progress (A) - by document
-- type, status, whether an ONA user owns them, and the clinical date against the 11/30/2026 cutoff.
-- CLINICALDATE is microseconds since 01/01/1960; dated on/before 11/30/2026 = before 12/01/2026 00:00.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
         WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
d AS (
  SELECT NVL(t.DESCRIPTION, 'type ' || x.DOCTYPE) AS document_type,
         CASE NVL(x.STATUS, '-') WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold' WHEN 'A' THEN 'in progress'
              ELSE 'status ' || NVL(x.STATUS, '-') END AS status,
         CASE WHEN o.PVID IS NOT NULL THEN 'Y' ELSE 'N' END AS ona_owner,
         CASE WHEN x.CLINICALDATE IS NULL OR x.CLINICALDATE < 0 OR x.CLINICALDATE > 3153600000000000 THEN 'undated / bad date'
              WHEN x.CLINICALDATE < (DATE '2026-12-01' - DATE '1960-01-01') * 86400000000 THEN 'on/before 11/30/2026'
              ELSE 'after 11/30/2026' END AS period,
         x.PID
    FROM ML.DOCUMENT x
    JOIN pats p             ON p.pid = x.PID
    LEFT JOIN ML.DOCTYPES t ON t.DTID = x.DOCTYPE
    LEFT JOIN ona o         ON o.PVID = x.USRID
   WHERE NVL(x.STATUS, '-') <> 'S')
SELECT /*csv*/ period, ona_owner, status, document_type, COUNT(*) AS documents, COUNT(DISTINCT PID) AS patients
  FROM d
 GROUP BY period, ona_owner, status, document_type
 ORDER BY period, ona_owner DESC, status, documents DESC;
