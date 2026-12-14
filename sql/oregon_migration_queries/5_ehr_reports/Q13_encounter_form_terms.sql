-- athenaFlow report queries for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. Two statements: Q13A, Q13B.
-- Q13 (Stage 3 encounters). Are reason for visit, HPI, ROS and physical exam stored as DISCRETE observation terms (form
--     output in ML.OBS) or only inside the note text? Observation terms entered in signed Office Visit notes owned or signed
--     by an ONA user (Q6 rule), with how many notes / patients use each. Vitals (not migrated in Stage 3) are left out.
--     Heavy: full pass over OBS. Night window.
-- Q13A: terms whose name / description points to a visit section (chief complaint, HPI, ROS, physical / neuro exam,
--       assessment / plan), used in 11 or more notes.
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
all_terms AS (
  SELECT h.HDID, h.NAME, h.DESCRIPTION, h.OBSTYPE,
         CASE WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION), 'BP |BLOOD PRESS|PULSE|HEART RATE|TEMP|RESP RATE|WEIGHT'
                                 || '|HEIGHT|BMI|O2 SAT|PULSE OX|HEAD CIRC|WAIST')
                THEN 'vitals'
              WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION), 'CHIEF|COMPLAINT|REASON FOR|^CC|VISIT REASON')
                THEN 'reason for visit'
              WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION), 'HPI|PRESENT ILL|ONSET|DURATION|SEVERITY|TIMING')
                THEN 'HPI'
              WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION), '^ROS|REVIEW OF SYS')
                THEN 'review of systems'
              WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION), '^PE |^PE-|PHYS.* EXAM|EXAMINATION|NEURO|MENTAL STAT'
                                 || '|CRANIAL|REFLEX|GAIT|STRENGTH|SENSORY|SENSATION|TOUCH|COORDINAT|TREMOR|ROMBERG|FUNDUS|PUPIL')
                THEN 'physical exam'
              WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION), 'ASSESS|IMPRESSION|DIAGNOS|PLAN|FOLLOW ?UP|RETURN')
                THEN 'assessment / plan'
         END AS category
    FROM ML.OBSHEAD h),
terms AS (  -- the section terms only, so OBS is read for these few HDIDs and not in full
  SELECT /*+ MATERIALIZE */ HDID, NAME, DESCRIPTION, OBSTYPE, category
    FROM all_terms WHERE category IS NOT NULL AND category <> 'vitals')
SELECT /*csv*/ tm.category, tm.NAME AS obs_name, tm.DESCRIPTION AS obs_description, tm.OBSTYPE AS obs_type,
       COUNT(*) AS obs_rows, COUNT(DISTINCT o.SDID) AS notes, COUNT(DISTINCT o.PID) AS patients,
       TO_CHAR(MIN(o.OBSDATE), 'YYYY') AS first_year, TO_CHAR(MAX(o.OBSDATE), 'YYYY') AS last_year
  FROM ML.OBS o
  JOIN visit_notes vn ON vn.SDID = o.SDID
  JOIN terms tm       ON tm.HDID = o.HDID
 WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
 GROUP BY tm.category, tm.NAME, tm.DESCRIPTION, tm.OBSTYPE
HAVING COUNT(DISTINCT o.SDID) >= 11
 ORDER BY tm.category, notes DESC;

-- Q13B: the 300 most used terms in the same notes that Q13A's name patterns did NOT place (a neurology form may name its
--       exam or HPI terms in a way the patterns miss), plus per-term counts so we can place them by hand.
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
unplaced AS (
  SELECT h.HDID, h.NAME, h.DESCRIPTION, h.OBSTYPE
    FROM ML.OBSHEAD h
   WHERE NOT REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION),
           'BP |BLOOD PRESS|PULSE|HEART RATE|TEMP|RESP RATE|WEIGHT|HEIGHT|BMI|O2 SAT|PULSE OX|HEAD CIRC|WAIST'
           || '|CHIEF|COMPLAINT|REASON FOR|^CC|VISIT REASON|HPI|PRESENT ILL|ONSET|DURATION|SEVERITY|TIMING|^ROS|REVIEW OF SYS'
           || '|^PE |^PE-|PHYS.* EXAM|EXAMINATION|NEURO|MENTAL STAT|CRANIAL|REFLEX|GAIT|STRENGTH|SENSORY|SENSATION|TOUCH'
           || '|COORDINAT|TREMOR|ROMBERG|FUNDUS|PUPIL|ASSESS|IMPRESSION|DIAGNOS|PLAN|FOLLOW ?UP|RETURN')),
counted AS (
  SELECT u.NAME, u.DESCRIPTION, u.OBSTYPE, COUNT(*) AS obs_rows, COUNT(DISTINCT o.SDID) AS notes,
         COUNT(DISTINCT o.PID) AS patients
    FROM ML.OBS o
    JOIN visit_notes vn ON vn.SDID = o.SDID
    JOIN unplaced u     ON u.HDID = o.HDID
   WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
   GROUP BY u.NAME, u.DESCRIPTION, u.OBSTYPE
  HAVING COUNT(DISTINCT o.SDID) >= 11)
SELECT /*csv*/ * FROM (
  SELECT NAME AS obs_name, DESCRIPTION AS obs_description, OBSTYPE AS obs_type, obs_rows, notes, patients
    FROM counted ORDER BY notes DESC)
 WHERE ROWNUM <= 300;
