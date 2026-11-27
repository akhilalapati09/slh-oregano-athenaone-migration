-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q3) is the report id.
-- Q3 (D6). Allergies without a drug code (NDC), by name - 11 or more patients (rarer names may be free text).
--          Same as EHR_A10 query C. We match these names to the athena allergy list.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ UPPER(TRIM(a.NAME)) AS allergy_name, NVL(a.ALLCLASS, '<blank>') AS allergy_class,
       COUNT(*) AS current_rows, COUNT(DISTINCT a.PID) AS patients
  FROM ML.ALLERGY a JOIN pats p ON p.pid = a.PID
 WHERE a.XID = 1e35 AND a.CHANGE NOT IN (10, 11, 12) AND NVL(a.STOPREASON, '-') NOT IN ('E', 'C', 'P')
   AND NOT (NVL(LENGTH(a.NDCLABPROD), 0) = 9 AND NVL(LENGTH(a.NDCPACKAGE), 0) = 2)
 GROUP BY UPPER(TRIM(a.NAME)), NVL(a.ALLCLASS, '<blank>')
HAVING COUNT(DISTINCT a.PID) >= 11
 ORDER BY patients DESC;
