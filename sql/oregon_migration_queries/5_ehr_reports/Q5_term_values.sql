-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q5) is the report id.
/* Q5 - most common recorded values of each observation term (counts only, no patient data - safe to share).
   Only values recorded for 11 or more patients are shown, so free text that could identify a patient never appears.
   Heavy (all observations of the candidate terms): run outside clinic hours. Export the grid as CSV. */
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
cand AS (
  SELECT h.HDID, h.NAME
    FROM ML.OBSHEAD h
   WHERE REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION),
                     'SURG|OPERAT|S/P|POST ?OP|PSH|PROCEDURE HX|SMOK|TOBAC|CIGAR|VAP|ALCOH|ETOH|DRINK|DRUG USE|SUBSTANCE|EXERC|'
                     || 'OCCUP|MARITAL|CAFF|SEXUAL|LIVES|EDUCAT|BP |BLOOD PRESS|PULSE|HEART RATE|TEMP|RESP|WEIGHT|HEIGHT|BMI|'
                     || 'O2 SAT|PULSE OX|HEAD CIRC|PAIN|WAIST')),
v AS (
  SELECT c.NAME AS obs_name, SUBSTR(TRIM(o.OBSVALUE), 1, 60) AS obs_value, COUNT(*) AS entries, COUNT(DISTINCT o.PID) AS patients
    FROM cand c
    JOIN ML.OBS o ON o.HDID = c.HDID
    JOIN pats p   ON p.pid = o.PID
   WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12) AND TRIM(o.OBSVALUE) IS NOT NULL
   GROUP BY c.NAME, SUBSTR(TRIM(o.OBSVALUE), 1, 60)
  HAVING COUNT(DISTINCT o.PID) >= 11)
SELECT /*csv*/ obs_name, obs_value, entries, patients
  FROM (SELECT v.*, ROW_NUMBER() OVER (PARTITION BY obs_name ORDER BY patients DESC, obs_value) AS rn FROM v)
 WHERE rn <= 5
 ORDER BY obs_name, patients DESC;
