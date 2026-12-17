/* EHR_A10_current_rows_allergies.sql - stop reasons on CURRENT rows only, and how allergies can be coded.
   READ-ONLY, counts + code values only; allergy names only when 11 or more patients have them (no patient data).
   WHY: A9 counted every row including history; only current rows (XID = 1e35) are extracted. Query A shows how many migrated
   rows were stopped as error / ruled out / changed / refined, so the client can decide what to leave out. Queries B and C show
   why allergies have no NDC (2026-11-25 test: 40 of 45) and whether their names are in the athena allergy list.
   Scope: PM-linked patients. Heavy: full passes over MEDICATE, PROBLEM and ALLERGY - run outside clinic hours. */

-- Query A. Current rows by list, stop reason and edit state.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ c.list_name, NVL(c.qualifier, '-') AS qualifier, NVL(c.stop_reason, '<blank>') AS stop_reason, c.change_code,
       c.is_active, COUNT(*) AS current_rows, COUNT(DISTINCT c.pid) AS patients
  FROM (
  SELECT 'PROBLEM' AS list_name, UPPER(TRIM(t.QUALIFIER)) AS qualifier, t.STOPREASON AS stop_reason, t.CHANGE AS change_code,
         CASE WHEN t.STOPDATE IS NULL OR t.STOPDATE > SYSDATE THEN 1 ELSE 0 END AS is_active, t.PID AS pid
    FROM ML.PROBLEM t JOIN pats p ON p.pid = t.PID WHERE t.XID = 1e35
  UNION ALL
  SELECT 'MEDICATION', NULL, t.STOPREASON, t.CHANGE,
         CASE WHEN t.STOPDATE IS NULL OR t.STOPDATE > SYSDATE THEN 1 ELSE 0 END, t.PID
    FROM ML.MEDICATE t JOIN pats p ON p.pid = t.PID WHERE t.XID = 1e35
  UNION ALL
  SELECT 'ALLERGY', NULL, t.STOPREASON, t.CHANGE,
         CASE WHEN t.STOPDATE IS NULL OR t.STOPDATE > SYSDATE THEN 1 ELSE 0 END, t.PID
    FROM ML.ALLERGY t JOIN pats p ON p.pid = t.PID WHERE t.XID = 1e35) c
 GROUP BY c.list_name, NVL(c.qualifier, '-'), NVL(c.stop_reason, '<blank>'), c.change_code, c.is_active
 ORDER BY c.list_name, current_rows DESC;

-- Query B. Extracted allergies by class and by the codes they carry.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(a.ALLCLASS, '<blank>') AS allergy_class,
       CASE WHEN LENGTH(a.NDCLABPROD) = 9 AND LENGTH(a.NDCPACKAGE) = 2 THEN 'NDC 11'
            WHEN a.NDCLABPROD IS NOT NULL OR a.NDCPACKAGE IS NOT NULL THEN 'NDC part' ELSE 'none' END AS ndc,
       CASE WHEN TRIM(a.GPI) IS NOT NULL THEN 'Y' ELSE 'N' END AS has_gpi, CASE WHEN a.DDID > 0 THEN 'Y' ELSE 'N' END AS has_ddid,
       CASE WHEN a.SNOMED > 0 THEN 'Y' ELSE 'N' END AS has_snomed,
       CASE WHEN TRIM(a.DESCRIPTION) IS NOT NULL THEN 'Y' ELSE 'N' END AS has_reaction_text,
       COUNT(*) AS current_rows, COUNT(DISTINCT a.PID) AS patients
  FROM ML.ALLERGY a JOIN pats p ON p.pid = a.PID
 WHERE a.XID = 1e35 AND a.CHANGE NOT IN (10, 11, 12) AND NVL(a.STOPREASON, '-') NOT IN ('E', 'C', 'P')
 GROUP BY NVL(a.ALLCLASS, '<blank>'),
       CASE WHEN LENGTH(a.NDCLABPROD) = 9 AND LENGTH(a.NDCPACKAGE) = 2 THEN 'NDC 11'
            WHEN a.NDCLABPROD IS NOT NULL OR a.NDCPACKAGE IS NOT NULL THEN 'NDC part' ELSE 'none' END,
       CASE WHEN TRIM(a.GPI) IS NOT NULL THEN 'Y' ELSE 'N' END, CASE WHEN a.DDID > 0 THEN 'Y' ELSE 'N' END,
       CASE WHEN a.SNOMED > 0 THEN 'Y' ELSE 'N' END, CASE WHEN TRIM(a.DESCRIPTION) IS NOT NULL THEN 'Y' ELSE 'N' END
 ORDER BY current_rows DESC;

-- Query C. Names of the extracted allergies without an NDC (11 or more patients) - matched to the athena allergy list offline.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ UPPER(TRIM(a.NAME)) AS allergy_name, NVL(a.ALLCLASS, '<blank>') AS allergy_class,
       COUNT(*) AS current_rows, COUNT(DISTINCT a.PID) AS patients
  FROM ML.ALLERGY a JOIN pats p ON p.pid = a.PID
 WHERE a.XID = 1e35 AND a.CHANGE NOT IN (10, 11, 12) AND NVL(a.STOPREASON, '-') NOT IN ('E', 'C', 'P')
   AND NOT (NVL(LENGTH(a.NDCLABPROD), 0) = 9 AND NVL(LENGTH(a.NDCPACKAGE), 0) = 2)
 GROUP BY UPPER(TRIM(a.NAME)), NVL(a.ALLCLASS, '<blank>')
HAVING COUNT(DISTINCT a.PID) >= 11
 ORDER BY patients DESC;
