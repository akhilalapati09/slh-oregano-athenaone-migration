-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q12) is the report id.
-- Q12 (Stage 3 encounters). Does every visit have a note to migrate? Signed notes OWNED or SIGNED by an ONA user, by note
--     type and clinical year: notes, patient-days (one patient on one date = what a PM encounter is), notes that have
--     text in ML.DOCDATA, RTF vs plain text, and notes carrying a 6-digit visit ID (PM ticket shape).
--     Compare patient_days per year with PM encounters per year (Run 18 encounter_history.csv) for the coverage answer.
--     ONA users = Q6 rule (home location NA or a direct child of NA) - the same users as ref/ona_user_pvids.csv.
--     Heavy: full pass over DOCUMENT plus the first DOCDATA chunk per note. Night window.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (
  SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
notes AS (
  SELECT /*+ MATERIALIZE */ d.SDID, d.PID, d.DOCTYPE, d.VISITID,
         TRUNC(d.CLINICALDATE / 86400000000) AS clin_day
    FROM ML.DOCUMENT d
    JOIN pats p ON p.pid = d.PID
   WHERE d.STATUS = 'S'
     AND (d.USRID IN (SELECT PVID FROM ona) OR d.PUBUSER IN (SELECT PVID FROM ona))),
first_chunk AS (
  SELECT dd.SDID, MIN(dd.DDID) AS ddid FROM ML.DOCDATA dd WHERE dd.SDID IN (SELECT SDID FROM notes) GROUP BY dd.SDID)
SELECT /*csv*/ NVL(t.DESCRIPTION, '<no type>') AS note_type,
       TO_CHAR(DATE '1960-01-01' + n.clin_day, 'YYYY') AS clinical_year,
       COUNT(*) AS notes,
       COUNT(DISTINCT n.PID || '-' || n.clin_day) AS patient_days,
       COUNT(DISTINCT n.PID) AS patients,
       COUNT(fc.SDID) AS notes_with_text,
       SUM(CASE WHEN dd.DATA LIKE '{\rtf%' THEN 1 ELSE 0 END) AS notes_rtf,
       SUM(CASE WHEN fc.SDID IS NOT NULL AND dd.DATA NOT LIKE '{\rtf%' THEN 1 ELSE 0 END) AS notes_plain_text,
       SUM(CASE WHEN REGEXP_LIKE(TRIM(n.VISITID), '^[0-9]{6}[A-Z]?$') THEN 1 ELSE 0 END) AS notes_with_pm_ticket
  FROM notes n
  LEFT JOIN ML.DOCTYPES t  ON t.DTID = n.DOCTYPE
  LEFT JOIN first_chunk fc ON fc.SDID = n.SDID
  LEFT JOIN ML.DOCDATA dd  ON dd.SDID = fc.SDID AND dd.DDID = fc.ddid
 GROUP BY NVL(t.DESCRIPTION, '<no type>'), TO_CHAR(DATE '1960-01-01' + n.clin_day, 'YYYY')
HAVING COUNT(*) >= 11
 ORDER BY note_type, clinical_year;
