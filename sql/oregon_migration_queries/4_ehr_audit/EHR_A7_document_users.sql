/* EHR_A7_document_users.sql - DOCUMENT USER worksheet: which users own or sign the documents of OUR patients (PM-linked),
   and where our patients are registered.                 READ-ONLY, counts + staff names + location names (no patient data).
   WHY (client feedback 2026-11-24): this EHR is shared with other organizations and location of care cannot tell whose a
   document is. A document belongs to the practice when a practice user OWNS it (DOCUMENT.USRID, the responsible user) or
   SIGNED it (DOCUMENT.PUBUSER). The client marks which users are the practice's (ours_y_n); those PVIDs go into the ona
   CTE of EHR_S09_documents_index.sql (README D12).
   Reading Query A: a user whose our_share_pct is ~100 works almost only on our patients; a user with many documents but a
   low share belongs to another organization and only touched shared patients - the client decides.
   Heavy: one full pass over DOCUMENT (all years). Run outside clinic hours. */

-- Query A. Every user who owns or signed a signed document of our patients (the worksheet the client fills in).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
role AS (
  SELECT d.USRID AS pvid, 1 AS owned, 0 AS signed, d.PID, p.pid AS our_pid, d.CLINICALDATE, d.JOBTITLE
    FROM ML.DOCUMENT d LEFT JOIN pats p ON p.pid = d.PID
   WHERE d.STATUS = 'S' AND d.USRID IS NOT NULL
  UNION ALL
  SELECT d.PUBUSER, 0, 1, d.PID, p.pid, d.CLINICALDATE, CAST(NULL AS VARCHAR2(32))
    FROM ML.DOCUMENT d LEFT JOIN pats p ON p.pid = d.PID
   WHERE d.STATUS = 'S' AND d.PUBUSER IS NOT NULL),
agg AS (
  SELECT r.pvid,
         SUM(CASE WHEN r.our_pid IS NOT NULL THEN r.owned ELSE 0 END) AS docs_owned_ours,
         SUM(CASE WHEN r.our_pid IS NOT NULL THEN r.signed ELSE 0 END) AS docs_signed_ours,
         COUNT(*) AS docs_all_patients, COUNT(r.our_pid) AS docs_ours,
         COUNT(DISTINCT r.our_pid) AS patients_ours, MAX(r.JOBTITLE) AS job_title,
         MIN(CASE WHEN r.our_pid IS NOT NULL AND r.CLINICALDATE BETWEEN 0 AND 3153600000000000
                  THEN r.CLINICALDATE END) AS first_us,
         MAX(CASE WHEN r.our_pid IS NOT NULL AND r.CLINICALDATE BETWEEN 0 AND 3153600000000000
                  THEN r.CLINICALDATE END) AS last_us
    FROM role r
   GROUP BY r.pvid
  HAVING COUNT(r.our_pid) > 0)
SELECT /*csv*/ a.pvid AS PVID, u.LOGINNAME AS login_name, TRIM(u.LASTNAME || ', ' || u.FIRSTNAME) AS user_name,
       a.job_title, hl.NAME AS user_home_location, u.STATUS AS user_status, u.ISRESPPROV AS can_sign,
       a.docs_owned_ours, a.docs_signed_ours, a.docs_all_patients,
       ROUND(100 * a.docs_ours / NULLIF(a.docs_all_patients, 0), 1) AS our_share_pct, a.patients_ours,
       TO_CHAR(DATE '1960-01-01' + a.first_us / 86400000000, 'YYYY') AS first_year,
       TO_CHAR(DATE '1960-01-01' + a.last_us / 86400000000, 'YYYY') AS last_year,
       CAST(NULL AS VARCHAR2(3)) AS ours_y_n                -- client fills: Y / N
  FROM agg a
  LEFT JOIN ML.USR u     ON u.PVID = a.pvid
  LEFT JOIN ML.LOCREG hl ON hl.LOCID = u.HOMELOCATION
 ORDER BY a.docs_ours DESC, a.pvid;

-- Query B. Our patients by home location of care (expected: the shared ALL / MASS locations - any other row = patients to move).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ pr.HOMELOCATION AS LOCID, NVL(l.NAME, '<no home location>') AS location_name, l.ABBREVNAME AS abbrev_name,
       CASE WHEN UPPER(TRIM(l.ABBREVNAME)) IN ('ALL', 'MASS') OR UPPER(TRIM(l.NAME)) IN ('ALL', 'MASS') THEN 'Y' ELSE 'N' END
         AS expected_y_n,
       COUNT(*) AS patients,
       SUM(CASE WHEN NVL(pr.PSTATUS, 'A') = 'A' THEN 1 ELSE 0 END) AS active_patients
  FROM ML.PERSON pr JOIN pats p ON p.pid = pr.PID
  LEFT JOIN ML.LOCREG l ON l.LOCID = pr.HOMELOCATION
 WHERE pr.ISPATIENT = 'Y'
 GROUP BY pr.HOMELOCATION, NVL(l.NAME, '<no home location>'), l.ABBREVNAME,
          CASE WHEN UPPER(TRIM(l.ABBREVNAME)) IN ('ALL', 'MASS') OR UPPER(TRIM(l.NAME)) IN ('ALL', 'MASS') THEN 'Y' ELSE 'N' END
 ORDER BY patients DESC;
