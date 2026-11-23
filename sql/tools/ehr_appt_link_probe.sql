/* ehr_appt_link_probe.sql - run in SQL Developer on ONA0067 (Oracle 11g EHR, connection cpoemr, login ONASMARTLINKS).
   READ-ONLY. Every result is a count, a share or a format mask (9 = digit, A = letter) - no patient-level rows.
   Run as a script (F5). Oracle 11g rules: ROWNUM (no FETCH FIRST), no LATERAL/APPLY, no WITH name equal to a table it reads.
   Goal (M0 Task 0.1 Step 3): can an EHR note be tied to a PM appointment, and by which rule (M5 uses it)?
     A. Does ML.APPT carry a PM appointment id?  B. How do signed notes of the last year meet APPT rows
     (same patient + same day, and the direct APPT.DOCID -> DOCUMENT.SDID key)?
   Dictionary columns relied on (etl/meta/emr_dictionary/columns.csv):
     ML.APPT      ID, PID, APPTDATE, APPTSTATUS (2 = canceled), EXTAPPTID, DOCID (= DOCUMENT.SDID, 0 = no document), VISITID
     ML.DOCUMENT  SDID, PID, STATUS (S = signed), XID (1E35 = not appended to another note), CLINICALDATE (microseconds since
                  1960-01-01, as in EHR_S09), DOCTYPE (= DOCTYPES.DTID)
     ML.DOCTYPES  DTID, DESCRIPTION (as in EHR_S09)
   Finding from the dictionary: APPT has NO column named like a PM appointment id. The only candidate is EXTAPPTID (VARCHAR2(75),
   "a unique ID assigned by the EMR application and used by LinkLogic to match on external appointment identifiers") -
   it may be empty or EMR-generated; query A1/A2 shows which, and the format masks are compared with the PM Appointments key.
   Dates: note day = TRUNC(1960-01-01 + CLINICALDATE / 86400000000); appointment day = TRUNC(APPTDATE). Both as stored. */

-- A1. APPT fill rates over all rows and over the last 12 months of appointment dates
SELECT 'all' AS scope, COUNT(*) AS appt_rows,
       SUM(CASE WHEN TRIM(EXTAPPTID) IS NOT NULL THEN 1 ELSE 0 END) AS with_extapptid,
       COUNT(DISTINCT TRIM(EXTAPPTID)) AS distinct_extapptid,
       SUM(CASE WHEN NVL(DOCID, 0) <> 0 THEN 1 ELSE 0 END) AS with_docid,
       SUM(CASE WHEN TRIM(VISITID) IS NOT NULL THEN 1 ELSE 0 END) AS with_visitid
  FROM ML.APPT
UNION ALL
SELECT 'last_12_months', COUNT(*),
       SUM(CASE WHEN TRIM(EXTAPPTID) IS NOT NULL THEN 1 ELSE 0 END),
       COUNT(DISTINCT TRIM(EXTAPPTID)),
       SUM(CASE WHEN NVL(DOCID, 0) <> 0 THEN 1 ELSE 0 END),
       SUM(CASE WHEN TRIM(VISITID) IS NOT NULL THEN 1 ELSE 0 END)
  FROM ML.APPT
 WHERE APPTDATE >= ADD_MONTHS(TRUNC(SYSDATE), -12);

-- A2. Shape of EXTAPPTID and VISITID (top 10 masks each, with row counts) - compare with the PM Appointments key format
SELECT * FROM (
  SELECT col, fmt, COUNT(*) AS n, ROW_NUMBER() OVER (PARTITION BY col ORDER BY COUNT(*) DESC) AS rk FROM (
    SELECT 'EXTAPPTID' AS col, REGEXP_REPLACE(REGEXP_REPLACE(TRIM(EXTAPPTID), '[0-9]', '9'), '[A-Za-z]', 'A') AS fmt
      FROM ML.APPT WHERE TRIM(EXTAPPTID) IS NOT NULL
    UNION ALL
    SELECT 'VISITID', REGEXP_REPLACE(REGEXP_REPLACE(TRIM(VISITID), '[0-9]', '9'), '[A-Za-z]', 'A')
      FROM ML.APPT WHERE TRIM(VISITID) IS NOT NULL)
  GROUP BY col, fmt)
 WHERE rk <= 10
 ORDER BY col, rk;

-- B1. Signed notes of the last 12 months (top-level, not addenda) against APPT on the same patient + same day.
--     "any" counts every APPT row of that patient/day; "live" ignores canceled ones (APPTSTATUS = 2).
--     by_docid = the note's SDID is stored in some APPT.DOCID (direct key, independent of patient/date).
--     Index-friendly: CLINICALDATE / APPTDATE are compared as bare columns, and the DOCID link is one DISTINCT scan of APPT
--     joined once, not a lookup per note. (B1 and B2 each build the same note list; 11g cannot share it between statements.)
WITH notes AS (
  SELECT d.SDID, d.PID, TRUNC(DATE '1960-01-01' + d.CLINICALDATE / 86400000000) AS note_day
    FROM ML.DOCUMENT d
   WHERE d.STATUS = 'S' AND NVL(d.XID, 1E35) = 1E35
     AND d.CLINICALDATE >= (ADD_MONTHS(TRUNC(SYSDATE), -12) - DATE '1960-01-01') * 86400000000
     AND d.CLINICALDATE <= 3153600000000000),
appt_day AS (
  SELECT a.PID, TRUNC(a.APPTDATE) AS appt_day, COUNT(*) AS appts,
         SUM(CASE WHEN NVL(a.APPTSTATUS, 0) = 2 THEN 0 ELSE 1 END) AS live_appts
    FROM ML.APPT a
   WHERE a.APPTDATE >= ADD_MONTHS(TRUNC(SYSDATE), -13)
   GROUP BY a.PID, TRUNC(a.APPTDATE)),
doc_link AS (
  SELECT DISTINCT a.DOCID FROM ML.APPT a WHERE a.DOCID <> 0)
SELECT COUNT(*) AS signed_notes,
       SUM(CASE WHEN NVL(ad.appts, 0) = 0 THEN 1 ELSE 0 END) AS any_0_appts,
       SUM(CASE WHEN ad.appts = 1 THEN 1 ELSE 0 END) AS any_exactly_1_appt,
       SUM(CASE WHEN ad.appts > 1 THEN 1 ELSE 0 END) AS any_2plus_appts,
       ROUND(100 * SUM(CASE WHEN ad.appts = 1 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS any_exactly_1_pct,
       SUM(CASE WHEN NVL(ad.live_appts, 0) = 0 THEN 1 ELSE 0 END) AS live_0_appts,
       SUM(CASE WHEN ad.live_appts = 1 THEN 1 ELSE 0 END) AS live_exactly_1_appt,
       SUM(CASE WHEN ad.live_appts > 1 THEN 1 ELSE 0 END) AS live_2plus_appts,
       ROUND(100 * SUM(CASE WHEN ad.live_appts = 1 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS live_exactly_1_pct,
       SUM(CASE WHEN dl.DOCID IS NOT NULL THEN 1 ELSE 0 END) AS by_docid
  FROM notes n
  LEFT JOIN appt_day ad ON ad.PID = n.PID AND ad.appt_day = n.note_day
  LEFT JOIN doc_link dl ON dl.DOCID = n.SDID;

-- B2. The same split by document type (top 15 types by volume; type names are not patient data). Visit-type documents
--     (Office Visit, Telehealth, ...) are the ones that should meet an appointment; lab reports and letters should not.
WITH notes AS (
  SELECT d.SDID, d.PID, d.DOCTYPE, TRUNC(DATE '1960-01-01' + d.CLINICALDATE / 86400000000) AS note_day
    FROM ML.DOCUMENT d
   WHERE d.STATUS = 'S' AND NVL(d.XID, 1E35) = 1E35
     AND d.CLINICALDATE >= (ADD_MONTHS(TRUNC(SYSDATE), -12) - DATE '1960-01-01') * 86400000000
     AND d.CLINICALDATE <= 3153600000000000),
appt_day AS (
  SELECT a.PID, TRUNC(a.APPTDATE) AS appt_day,
         SUM(CASE WHEN NVL(a.APPTSTATUS, 0) = 2 THEN 0 ELSE 1 END) AS live_appts
    FROM ML.APPT a
   WHERE a.APPTDATE >= ADD_MONTHS(TRUNC(SYSDATE), -13)
   GROUP BY a.PID, TRUNC(a.APPTDATE)),
doc_link AS (
  SELECT DISTINCT a.DOCID FROM ML.APPT a WHERE a.DOCID <> 0)
SELECT * FROM (
  SELECT NVL(dt.DESCRIPTION, '<type ' || n.DOCTYPE || '>') AS doc_type, COUNT(*) AS signed_notes,
         SUM(CASE WHEN ad.live_appts = 1 THEN 1 ELSE 0 END) AS live_exactly_1_appt,
         SUM(CASE WHEN ad.live_appts > 1 THEN 1 ELSE 0 END) AS live_2plus_appts,
         SUM(CASE WHEN NVL(ad.live_appts, 0) = 0 THEN 1 ELSE 0 END) AS live_0_appts,
         ROUND(100 * SUM(CASE WHEN ad.live_appts = 1 THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS live_exactly_1_pct,
         SUM(CASE WHEN dl.DOCID IS NOT NULL THEN 1 ELSE 0 END) AS by_docid
    FROM notes n
    LEFT JOIN appt_day ad ON ad.PID = n.PID AND ad.appt_day = n.note_day
    LEFT JOIN doc_link dl ON dl.DOCID = n.SDID
    LEFT JOIN ML.DOCTYPES dt ON dt.DTID = n.DOCTYPE
   GROUP BY dt.DESCRIPTION, n.DOCTYPE
   ORDER BY COUNT(*) DESC)
 WHERE ROWNUM <= 15;
