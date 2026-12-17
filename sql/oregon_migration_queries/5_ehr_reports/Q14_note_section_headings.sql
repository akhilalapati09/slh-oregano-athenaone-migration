-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts only - no patient data, no note text. One statement per file; the file name prefix (Q14) is the report id.
-- Q14 (Stage 3 encounters). Can the note text be split into the sections the athena update flow fills? Signed Office Visit
--     notes owned or signed by an ONA user (Q6 rule), per clinical year: how many notes contain each candidate section
--     heading anywhere in their text (RTF or plain, case ignored, whole words), and how many contain none of them.
--     A heading split across two 2,000-character chunks is missed (rare; undercounts slightly).
--     SAMPLED: a fixed 10% row sample of DOCUMENT (SEED 14, same notes on every run), so counts are ~1/10 of the full
--     volume - read the shares (has_x / notes_with_text), not the totals. The full pass over all note text failed on the
--     agent (12/08, OperationalError). Heavy, night window.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (
  SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
visit_notes AS (
  SELECT /*+ MATERIALIZE */ d.SDID, TO_CHAR(DATE '1960-01-01' + TRUNC(d.CLINICALDATE / 86400000000), 'YYYY') AS clinical_year
    FROM ML.DOCUMENT SAMPLE (10) SEED (14) d
    JOIN pats p        ON p.pid = d.PID
    JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
   WHERE d.STATUS = 'S' AND t.DESCRIPTION = 'Office Visit'
     AND (d.USRID IN (SELECT PVID FROM ona) OR d.PUBUSER IN (SELECT PVID FROM ona))),
per_note AS (
  SELECT vn.SDID, vn.clinical_year,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), 'CHIEF COMPLAINT|REASON FOR (THE )?VISIT|(^|[^A-Z])CC:')
                  THEN 1 ELSE 0 END) AS h_rfv,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), 'HISTORY OF (THE )?PRESENT ILLNESS|(^|[^A-Z])HPI([^A-Z]|$)')
                  THEN 1 ELSE 0 END) AS h_hpi,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), 'REVIEW OF SYSTEMS|(^|[^A-Z])ROS([^A-Z]|$)')
                  THEN 1 ELSE 0 END) AS h_ros,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), 'PHYSICAL EXAM|(^|[^A-Z])EXAMINATION([^A-Z]|$)|(^|[^A-Z])PE:')
                  THEN 1 ELSE 0 END) AS h_pe,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), 'NEURO(LOGIC(AL)?)? EXAM|MENTAL STATUS|CRANIAL NERVES')
                  THEN 1 ELSE 0 END) AS h_neuro,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), '(^|[^A-Z])(ASSESSMENT|IMPRESSION)([^A-Z]|$)')
                  THEN 1 ELSE 0 END) AS h_assessment,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), '(^|[^A-Z])PLAN([^A-Z]|$)')
                  THEN 1 ELSE 0 END) AS h_plan,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), '(^|[^A-Z])DIAGNOS[EI]S([^A-Z]|$)')
                  THEN 1 ELSE 0 END) AS h_diagnosis,
         MAX(CASE WHEN REGEXP_LIKE(UPPER(dd.DATA), 'PAST MEDICAL HISTORY|SOCIAL HISTORY|FAMILY HISTORY')
                  THEN 1 ELSE 0 END) AS h_history,
         MAX(CASE WHEN dd.DATA LIKE '{\rtf%' THEN 1 ELSE 0 END) AS is_rtf
    FROM visit_notes vn
    JOIN ML.DOCDATA dd ON dd.SDID = vn.SDID
   GROUP BY vn.SDID, vn.clinical_year)
SELECT /*csv*/ v.clinical_year,
       COUNT(DISTINCT v.SDID) AS office_visit_notes,
       COUNT(pn.SDID) AS notes_with_text,
       SUM(pn.is_rtf) AS rtf_notes,
       SUM(pn.h_rfv) AS has_reason_for_visit, SUM(pn.h_hpi) AS has_hpi, SUM(pn.h_ros) AS has_ros,
       SUM(pn.h_pe) AS has_physical_exam, SUM(pn.h_neuro) AS has_neuro_exam, SUM(pn.h_assessment) AS has_assessment,
       SUM(pn.h_plan) AS has_plan, SUM(pn.h_diagnosis) AS has_diagnosis, SUM(pn.h_history) AS has_pmh_social_family,
       SUM(CASE WHEN pn.SDID IS NOT NULL AND pn.h_rfv + pn.h_hpi + pn.h_ros + pn.h_pe + pn.h_neuro + pn.h_assessment
                     + pn.h_plan + pn.h_diagnosis = 0 THEN 1 ELSE 0 END) AS no_section_heading,
       SUM(CASE WHEN pn.h_ros = 1 AND (pn.h_pe = 1 OR pn.h_neuro = 1) THEN 1 ELSE 0 END) AS has_ros_and_exam
  FROM visit_notes v
  LEFT JOIN per_note pn ON pn.SDID = v.SDID
 GROUP BY v.clinical_year
 ORDER BY v.clinical_year;
