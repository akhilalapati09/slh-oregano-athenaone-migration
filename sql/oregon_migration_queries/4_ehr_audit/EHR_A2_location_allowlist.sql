/* SUPERSEDED FOR OWNERSHIP (client feedback 2026-11-24): location of care no longer decides which documents are the
   practice's - see EHR_A7_document_users.sql (owner / signer). Kept as the location -> department mapping worksheet.
   EHR_A2_location_allowlist.sql - LOCATION worksheet: every location of care in the EHR, with how much of its
   signed documentation belongs to OUR patients (PM-linked) vs everybody.              READ-ONLY, counts + location names.
   WHY: athena must receive only this practice's documentation. The client marks which LOCIDs are theirs (and maps each to
   a PM facility / athena department); those LOCIDs go into the own CTE of EHR_S00_patient_scope.sql and EHR_S09_documents_index.sql.
   Reading the result: a location where our_share_pct is ~100 is almost certainly ours; one with documents but ~0% ours
   belongs to another organization; mixed values = shared patients - the client decides (README D12).
   Heavy: one full pass over DOCUMENT (all years). Run outside clinic hours. */
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
docs AS (
  SELECT d.LOCOFCARE, COUNT(*) AS docs_all, COUNT(p.pid) AS docs_ours,
         COUNT(DISTINCT d.PID) AS patients_all, COUNT(DISTINCT p.pid) AS patients_ours
    FROM ML.DOCUMENT d LEFT JOIN pats p ON p.pid = d.PID
   WHERE d.STATUS = 'S'
   GROUP BY d.LOCOFCARE),
home AS (
  SELECT pr.HOMELOCATION, COUNT(*) AS home_patients_ours
    FROM ML.PERSON pr JOIN pats p ON p.pid = pr.PID
   GROUP BY pr.HOMELOCATION)
SELECT /*csv*/ l.LOCID, l.NAME, l.ABBREVNAME, l.PATH, l.PARENTID, l.DEPTH, l.STATUS, l.LOCNPI,
       NVL(d.docs_all, 0) AS docs_5yr_all, NVL(d.docs_ours, 0) AS docs_5yr_ours,
       ROUND(100 * NVL(d.docs_ours, 0) / NULLIF(d.docs_all, 0), 1) AS our_share_pct,
       NVL(d.patients_ours, 0) AS our_patients_seen, NVL(h.home_patients_ours, 0) AS our_patients_home_here,
       CAST(NULL AS VARCHAR2(3)) AS ours_y_n,               -- client fills: Y / N
       CAST(NULL AS VARCHAR2(100)) AS pm_facility           -- client fills: PM facility (from PM_A1_facility_scope.sql P1)
  FROM ML.LOCREG l
  LEFT JOIN docs d ON d.LOCOFCARE = l.LOCID
  LEFT JOIN home h ON h.HOMELOCATION = l.LOCID
UNION ALL   -- documents whose location is not in LOCREG at all
SELECT d.LOCOFCARE, '<location not in LOCREG>', NULL, NULL, NULL, NULL, NULL, NULL, d.docs_all, d.docs_ours,
       ROUND(100 * d.docs_ours / NULLIF(d.docs_all, 0), 1), d.patients_ours, 0, NULL, NULL
  FROM docs d WHERE NOT EXISTS (SELECT 1 FROM ML.LOCREG l WHERE l.LOCID = d.LOCOFCARE)
ORDER BY 1;
