-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (E1) is the report id.
-- E1. Clinical rows by the type of note they were entered in, and whether that note has a visit ID.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
x AS (
  SELECT 'PROBLEM' AS list_name, t.SDID FROM ML.PROBLEM t JOIN pats p ON p.pid = t.PID
   WHERE t.XID = 1e35 AND t.CHANGE NOT IN (10, 11, 12)
  UNION ALL
  SELECT 'MEDICATION', t.SDID FROM ML.MEDICATE t JOIN pats p ON p.pid = t.PID
   WHERE t.XID = 1e35 AND t.CHANGE NOT IN (10, 11, 12, 16, 26)
  UNION ALL
  SELECT 'ALLERGY', t.SDID FROM ML.ALLERGY t JOIN pats p ON p.pid = t.PID
   WHERE t.XID = 1e35 AND t.CHANGE NOT IN (10, 11, 12)
  UNION ALL
  SELECT 'IMMUNIZATION', t.SDID FROM ML.IMMUNIZATION t JOIN pats p ON p.pid = t.PID
   WHERE NVL(t.INACTIVE, 'N') = 'N' AND NVL(t.FILEDINERROR, 'N') <> 'Y'
  UNION ALL
  SELECT 'FAMILY HISTORY', t.SDID FROM ML.FAMILYHEALTHHISTORY t JOIN pats p ON p.pid = t.PID
   WHERE NVL(t.FILEDINERROR, 'N') <> 'Y'
  UNION ALL
  SELECT 'VITALS', o.SDID FROM ML.OBS o JOIN pats p ON p.pid = o.PID JOIN ML.OBSHEAD h ON h.HDID = o.HDID
   WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
     AND h.NAME IN ('WEIGHT', 'HEIGHT', 'BMI', 'PULSE RATE', 'BP SYSTOLIC', 'BP DIASTOLIC'))
SELECT /*csv*/ x.list_name,
       CASE WHEN NVL(x.SDID, 0) <= 0 THEN '<no note>' WHEN d.SDID IS NULL THEN '<note not found>'
            ELSE NVL(t.DESCRIPTION, '<no type>') END AS note_type,
       CASE WHEN TRIM(d.VISITID) IS NOT NULL THEN 'Y' ELSE 'N' END AS note_has_visit_id,
       COUNT(*) AS clinical_rows
  FROM x
  LEFT JOIN ML.DOCUMENT d ON d.SDID = x.SDID AND NVL(x.SDID, 0) > 0
  LEFT JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
 GROUP BY x.list_name,
       CASE WHEN NVL(x.SDID, 0) <= 0 THEN '<no note>' WHEN d.SDID IS NULL THEN '<note not found>'
            ELSE NVL(t.DESCRIPTION, '<no type>') END,
       CASE WHEN TRIM(d.VISITID) IS NOT NULL THEN 'Y' ELSE 'N' END
 ORDER BY x.list_name, clinical_rows DESC;
