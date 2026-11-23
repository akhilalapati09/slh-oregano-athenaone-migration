/* EHR_A4_patient_linkage.sql - is the PM <-> EHR patient link complete and one-to-one?          READ-ONLY, counts only.
   WHY: proves we neither miss practice patients (charted in the EHR at our locations but with no PM link) nor pull the
   wrong chart (one PM PatientId on several charts, one chart on several PM PatientIds, merged charts).
   Pair with 2_pm_audit/PM_A1_facility_scope.sql (PM side: which included PM patients have / lack an EHR chart). */

-- Query A. Link shape: PM PatientIds per chart and charts per PM PatientId (live charts = not obsolete).
WITH lk AS (
  SELECT TRIM(e.EXTERNALID) AS pm_id, p.PID, NVL(p.PSTATUS, 'A') AS pstatus
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) IS NOT NULL)
SELECT /*csv*/ 'PM PatientIds linked' AS measure, COUNT(DISTINCT pm_id) AS value FROM lk
UNION ALL SELECT 'EHR charts linked', COUNT(DISTINCT PID) FROM lk
UNION ALL SELECT 'PM PatientIds on 2+ live charts (left out for review)',
       COUNT(*) FROM (SELECT pm_id FROM lk WHERE pstatus <> 'O' GROUP BY pm_id HAVING COUNT(DISTINCT PID) > 1)
UNION ALL SELECT 'PM PatientIds whose only charts are obsolete',
       COUNT(*) FROM (SELECT pm_id FROM lk GROUP BY pm_id HAVING SUM(CASE WHEN pstatus <> 'O' THEN 1 ELSE 0 END) = 0)
UNION ALL SELECT 'EHR charts carrying 2+ PM PatientIds',
       COUNT(*) FROM (SELECT PID FROM lk GROUP BY PID HAVING COUNT(DISTINCT pm_id) > 1)
UNION ALL SELECT 'Linked charts that are not patients (ISPATIENT <> Y)',
       COUNT(DISTINCT lk.PID) FROM lk JOIN ML.PERSON p ON p.PID = lk.PID WHERE NVL(p.ISPATIENT, 'N') <> 'Y'
UNION ALL SELECT 'Linked charts involved in a chart merge (ML_MERGEAUDIT)',
       COUNT(DISTINCT lk.PID) FROM lk WHERE EXISTS (SELECT 1 FROM ML.ML_MERGEAUDIT m WHERE lk.PID IN (m.SOURCEID, m.DESTID));

-- Query B. Possibly MISSED patients: live EHR patients with signed documents (any year) but NO PM link, by the
-- location the documents were written at. Rows at the practice's own locations need an explanation from the client
-- (registered in the EHR only, link missing in the PM interface, test patients, ...).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
unl AS (
  SELECT d.LOCOFCARE, COUNT(DISTINCT d.PID) AS unlinked_patients, COUNT(*) AS documents
    FROM ML.DOCUMENT d JOIN ML.PERSON pr ON pr.PID = d.PID
   WHERE d.STATUS = 'S'
     AND pr.ISPATIENT = 'Y' AND NVL(pr.PSTATUS, 'A') <> 'O'
     AND NOT EXISTS (SELECT 1 FROM pats p WHERE p.pid = d.PID)
   GROUP BY d.LOCOFCARE)
SELECT /*csv*/ u.LOCOFCARE AS locid, NVL(l.NAME, '<location not in LOCREG>') AS document_location,
       u.unlinked_patients, u.documents
  FROM unl u LEFT JOIN ML.LOCREG l ON l.LOCID = u.LOCOFCARE
 ORDER BY u.unlinked_patients DESC;
