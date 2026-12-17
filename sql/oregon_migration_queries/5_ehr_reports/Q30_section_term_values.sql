-- athenaFlow report queries for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts only - no patient data. Two statements: Q30A, Q30B.
-- Q30 (Stage 3 encounters, follows Q13 / Q14 of 12/08). The visit-section observation terms ONA's Office Visit notes use
--     (reason for visit, HPI, ROS, physical / neuro exam, visit type, instructions, assessment) - owner OR signer is an ONA
--     user (Q6 rule). Q14 found the ROS heading gone from note text from 2022: is ROS still recorded as terms, and are the
--     values short structured words (athena ROS / PE elements can be ticked) or sentences (whole-text insertion only)?
--     Heavy: OBS of these terms. Night window.
-- Q30A: per term and observation year - rows, notes, and value length (average, 90th percentile, share up to 30 chars).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (
  SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
visit_notes AS (
  SELECT /*+ MATERIALIZE */ d.SDID
    FROM ML.DOCUMENT d
    JOIN pats p        ON p.pid = d.PID
    JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
   WHERE d.STATUS = 'S' AND t.DESCRIPTION = 'Office Visit'
     AND (d.USRID IN (SELECT PVID FROM ona) OR d.PUBUSER IN (SELECT PVID FROM ona))),
terms AS (
  SELECT /*+ MATERIALIZE */ h.HDID, h.NAME,
         CASE WHEN h.NAME LIKE 'ROS%' THEN 'review of systems'
              WHEN h.NAME IN ('NEURO CC', 'VISIT REASON', 'CHIEF CMPLNT') THEN 'reason for visit'
              WHEN h.NAME IN ('NEURO HPI', 'NEUROHPI1', 'NEUROHPI2', 'HPI') THEN 'HPI'
              WHEN h.NAME IN ('VISIT TYPE', 'PI NEURO', 'ASSESSMENT') THEN 'visit / plan'
              ELSE 'physical exam' END AS section
    FROM ML.OBSHEAD h
   WHERE h.NAME IN ('ROS:GENERAL', 'ROS: NEURO', 'ROS:PULMON', 'ROS:MUSCSKEL', 'ROS ENT', 'ROS: GI', 'ROS EYES', 'ROS: PSYCH',
                    'ROS: CARDIAC', 'ROS: GU', 'ROS ALLERG', 'ROS ENDO', 'ROS HEME', 'ROS SKIN',
                    'CRAN NERVE', 'GAIT', 'PE-EXT SRGTH', 'STRENGT TONE', 'LIGHTTOUCH', 'REFLEX EXAM', 'NEOTHRFIND',
                    'PE-VIBRATION', 'CEREBELLEXAM', 'MOTOR EVAL', 'SPEECH', 'COGNITIV STS',
                    'NEURO CC', 'VISIT REASON', 'CHIEF CMPLNT', 'NEURO HPI', 'NEUROHPI1', 'NEUROHPI2', 'HPI',
                    'VISIT TYPE', 'PI NEURO', 'ASSESSMENT'))
SELECT /*csv*/ tm.section, tm.NAME AS obs_name, TO_CHAR(o.OBSDATE, 'YYYY') AS obs_year,
       COUNT(*) AS obs_rows, COUNT(DISTINCT o.SDID) AS notes,
       ROUND(AVG(LENGTH(TRIM(o.OBSVALUE)))) AS avg_value_chars,
       PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY LENGTH(TRIM(o.OBSVALUE))) AS p90_value_chars,
       ROUND(100 * SUM(CASE WHEN LENGTH(TRIM(o.OBSVALUE)) <= 30 THEN 1 ELSE 0 END) / COUNT(*)) AS pct_up_to_30_chars
  FROM ML.OBS o
  JOIN visit_notes vn ON vn.SDID = o.SDID
  JOIN terms tm       ON tm.HDID = o.HDID
 WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12) AND TRIM(o.OBSVALUE) IS NOT NULL
 GROUP BY tm.section, tm.NAME, TO_CHAR(o.OBSDATE, 'YYYY')
HAVING COUNT(DISTINCT o.SDID) >= 11
 ORDER BY tm.section, tm.NAME, obs_year;

-- Q30B: the 15 most common values of each ROS / exam / reason-for-visit / visit-type term (first 80 characters), only values
--       recorded for 11 or more patients, so free text that could identify a patient never appears (Q5 rule). The
--       narrative terms (HPI, instructions, assessment) are left out - Q30A's lengths describe them.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (
  SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
visit_notes AS (
  SELECT /*+ MATERIALIZE */ d.SDID
    FROM ML.DOCUMENT d
    JOIN pats p        ON p.pid = d.PID
    JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
   WHERE d.STATUS = 'S' AND t.DESCRIPTION = 'Office Visit'
     AND (d.USRID IN (SELECT PVID FROM ona) OR d.PUBUSER IN (SELECT PVID FROM ona))),
terms AS (
  SELECT /*+ MATERIALIZE */ h.HDID, h.NAME
    FROM ML.OBSHEAD h
   WHERE h.NAME IN ('ROS:GENERAL', 'ROS: NEURO', 'ROS:PULMON', 'ROS:MUSCSKEL', 'ROS ENT', 'ROS: GI', 'ROS EYES', 'ROS: PSYCH',
                    'ROS: CARDIAC', 'ROS: GU', 'ROS ALLERG', 'ROS ENDO', 'ROS HEME', 'ROS SKIN',
                    'CRAN NERVE', 'GAIT', 'PE-EXT SRGTH', 'STRENGT TONE', 'LIGHTTOUCH', 'REFLEX EXAM', 'NEOTHRFIND',
                    'PE-VIBRATION', 'CEREBELLEXAM', 'MOTOR EVAL', 'SPEECH', 'COGNITIV STS',
                    'NEURO CC', 'VISIT REASON', 'CHIEF CMPLNT', 'VISIT TYPE')),
v AS (
  SELECT tm.NAME AS obs_name, SUBSTR(TRIM(o.OBSVALUE), 1, 80) AS obs_value,
         COUNT(*) AS entries, COUNT(DISTINCT o.PID) AS patients,
         TO_CHAR(MIN(o.OBSDATE), 'YYYY') AS first_year, TO_CHAR(MAX(o.OBSDATE), 'YYYY') AS last_year
    FROM ML.OBS o
    JOIN visit_notes vn ON vn.SDID = o.SDID
    JOIN terms tm       ON tm.HDID = o.HDID
   WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12) AND TRIM(o.OBSVALUE) IS NOT NULL
   GROUP BY tm.NAME, SUBSTR(TRIM(o.OBSVALUE), 1, 80)
  HAVING COUNT(DISTINCT o.PID) >= 11)
SELECT /*csv*/ obs_name, value_rank, obs_value, entries, patients, first_year, last_year
  FROM (SELECT v.*, ROW_NUMBER() OVER (PARTITION BY obs_name ORDER BY patients DESC, obs_value) AS value_rank FROM v)
 WHERE value_rank <= 15
 ORDER BY obs_name, value_rank;
