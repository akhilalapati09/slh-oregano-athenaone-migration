-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts only - no patient data. One statement per file; the file name prefix (Q38) is the report id.
-- Q38 (Dup, Ken 12/17: of the 707 PM patients sent to the EMR about 250 got a NEW chart -> possible duplicate charts).
-- Three views, one row set:
--   pm_id_charts : PM patient ids (EXTID space 1488220451000640) by how many athenaFlow charts carry them (1, 2, 3+),
--                  and how many of those charts are not marked 'O'
--   chart_pm_ids : charts by how many PM patient ids they carry (1, 2+)
--   twins        : PM-linked charts that have another chart with the same last name, first name and date of birth, by
--                  what the other chart is (same PM id / another PM id / no PM id) and whether it holds any document
WITH ext AS (SELECT /*+ MATERIALIZE */ DISTINCT TRIM(EXTERNALID) AS pm_id, INTERNALID AS pid
               FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640 AND TRIM(EXTERNALID) IS NOT NULL),
per_pm AS (SELECT e.pm_id, COUNT(*) AS charts, SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) AS live
             FROM ext e JOIN ML.PERSON p ON p.PID = e.pid GROUP BY e.pm_id),
per_chart AS (SELECT pid, COUNT(*) AS ids FROM ext GROUP BY pid),
linked AS (SELECT /*+ MATERIALIZE */ p.PID, UPPER(TRIM(p.LASTNAME)) AS ln, UPPER(TRIM(p.FIRSTNAME)) AS fn, p.DATEOFBIRTH AS dob
             FROM ML.PERSON p WHERE p.PID IN (SELECT pid FROM ext) AND p.DATEOFBIRTH IS NOT NULL AND p.LASTNAME IS NOT NULL),
twin AS (
  SELECT l.PID AS pid, t.PID AS twin_pid,
         CASE WHEN EXISTS (SELECT 1 FROM ext a JOIN ext b ON b.pm_id = a.pm_id WHERE a.pid = l.PID AND b.pid = t.PID)
                THEN 'other chart has the same PM id'
              WHEN EXISTS (SELECT 1 FROM ext b WHERE b.pid = t.PID) THEN 'other chart has another PM id'
              ELSE 'other chart has no PM id' END AS kind,
         CASE WHEN EXISTS (SELECT 1 FROM ML.DOCUMENT d WHERE d.PID = t.PID) THEN 'Y' ELSE 'N' END AS twin_has_documents,
         CASE WHEN NVL(t.PSTATUS, 'A') = 'O' THEN 'O' ELSE 'not O' END AS twin_status
    FROM linked l
    JOIN ML.PERSON t ON UPPER(TRIM(t.LASTNAME)) = l.ln AND UPPER(TRIM(t.FIRSTNAME)) = l.fn AND t.DATEOFBIRTH = l.dob
                    AND t.PID <> l.PID)
SELECT /*csv*/ 'pm_id_charts' AS view_name,
       CASE WHEN charts >= 3 THEN '3+' ELSE TO_CHAR(charts) END AS charts_or_kind,
       CASE WHEN live >= 2 THEN '2+ not O' ELSE TO_CHAR(live) || ' not O' END AS detail, '-' AS twin_status,
       COUNT(*) AS pm_ids_or_charts
  FROM per_pm
 GROUP BY CASE WHEN charts >= 3 THEN '3+' ELSE TO_CHAR(charts) END,
          CASE WHEN live >= 2 THEN '2+ not O' ELSE TO_CHAR(live) || ' not O' END
UNION ALL
SELECT 'chart_pm_ids', CASE WHEN ids >= 2 THEN '2+' ELSE TO_CHAR(ids) END, '-', '-', COUNT(*)
  FROM per_chart GROUP BY CASE WHEN ids >= 2 THEN '2+' ELSE TO_CHAR(ids) END
UNION ALL
SELECT 'twins', kind, 'other chart has documents: ' || twin_has_documents, twin_status, COUNT(DISTINCT pid)
  FROM twin GROUP BY kind, twin_has_documents, twin_status;
