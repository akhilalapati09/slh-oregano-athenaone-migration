/* INFORMATIONAL ONLY since 2026-11-24: ownership is decided by document owner / signer (EHR_A7), not by location, so the
   own CTE below stays at NULL and outside_practice stays 'UNCONFIRMED'.
   EHR_A3_cross_location_patients.sql - OUR patients documented at locations other than their home location, and (after sign-off) at
   locations outside the practice.                                         READ-ONLY, counts + location names only.
   WHY: shows exactly how much of our patients' documentation (all years) would be left out by the location allowlist, and
   which other locations they visit - evidence for the audit that nothing of another organization is migrated and
   nothing of ours is lost. Uses the same own CTE as 00 / 09 (NULL = not signed off: column outside_practice = 'UNCONFIRMED').
   Heavy: one full pass over DOCUMENT (all years). */

-- Query A. Home location x document location (top 100 pairs).
WITH own AS (SELECT LOCID FROM ML.LOCREG START WITH LOCID IN (NULL) CONNECT BY NOCYCLE PRIOR LOCID = PARENTID),
ownset AS (SELECT COUNT(*) AS n FROM own),
pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
agg AS (
  SELECT pr.HOMELOCATION, d.LOCOFCARE, COUNT(*) AS documents, COUNT(DISTINCT d.PID) AS patients
    FROM ML.DOCUMENT d JOIN pats p ON p.pid = d.PID JOIN ML.PERSON pr ON pr.PID = d.PID
   WHERE d.STATUS = 'S'
   GROUP BY pr.HOMELOCATION, d.LOCOFCARE)
SELECT /*csv*/ * FROM (   -- ROWNUM, not FETCH FIRST: works on Oracle 11g too
SELECT hl.NAME AS home_location, dl.NAME AS document_location,
       CASE WHEN a.HOMELOCATION = a.LOCOFCARE THEN 'same' ELSE 'different' END AS home_vs_document,
       CASE WHEN os.n = 0 THEN 'UNCONFIRMED' WHEN a.LOCOFCARE IN (SELECT LOCID FROM own) THEN 'N' ELSE 'Y' END
         AS outside_practice,
       a.documents, a.patients
  FROM agg a CROSS JOIN ownset os
  LEFT JOIN ML.LOCREG hl ON hl.LOCID = a.HOMELOCATION
  LEFT JOIN ML.LOCREG dl ON dl.LOCID = a.LOCOFCARE
 ORDER BY a.documents DESC)
 WHERE ROWNUM <= 100;

-- Query B. How many of our patients have documents (all years) at 1, 2, 3+ locations.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
per AS (
  SELECT d.PID, COUNT(DISTINCT d.LOCOFCARE) AS locations
    FROM ML.DOCUMENT d JOIN pats p ON p.pid = d.PID
   WHERE d.STATUS = 'S'
   GROUP BY d.PID)
SELECT /*csv*/ CASE WHEN locations >= 3 THEN '3+' ELSE TO_CHAR(locations) END AS locations_per_patient,
       COUNT(*) AS patients
  FROM per GROUP BY CASE WHEN locations >= 3 THEN '3+' ELSE TO_CHAR(locations) END ORDER BY 1;
