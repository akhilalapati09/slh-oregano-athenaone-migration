-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q4) is the report id.
-- Q4 (S05 / S06 / S08). Observation terms the practice's patients have, for Neurology to choose from: social history,
--          surgical history and vitals candidates, with how often each is used (5 or more patients).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
cand AS (
  SELECT h.HDID, h.NAME, h.DESCRIPTION, h.OBSTYPE,
         CASE WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION), 'SURG|OPERAT|S/P|POST ?OP|PSH|PROCEDURE HX')
                THEN 'surgical history'
              WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION),
                               'SMOK|TOBAC|CIGAR|VAP|ALCOH|ETOH|DRINK|DRUG USE|SUBSTANCE|EXERC|OCCUP|MARITAL|CAFF|SEXUAL|LIVES|EDUCAT')
                THEN 'social history'
              WHEN REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION),
                               'BP |BLOOD PRESS|PULSE|HEART RATE|TEMP|RESP|WEIGHT|HEIGHT|BMI|O2 SAT|PULSE OX|HEAD CIRC|PAIN|WAIST')
                THEN 'vitals'
         END AS category
    FROM ML.OBSHEAD h)
SELECT /*csv*/ c.category, c.NAME AS obs_name, c.DESCRIPTION AS obs_description, c.OBSTYPE AS obs_type,
       COUNT(*) AS obs_rows, COUNT(DISTINCT o.PID) AS patients,
       TO_CHAR(MIN(o.OBSDATE), 'YYYY') AS first_year, TO_CHAR(MAX(o.OBSDATE), 'YYYY') AS last_year
  FROM cand c
  JOIN ML.OBS o ON o.HDID = c.HDID
  JOIN pats p   ON p.pid = o.PID
 WHERE c.category IS NOT NULL AND o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
 GROUP BY c.category, c.NAME, c.DESCRIPTION, c.OBSTYPE
HAVING COUNT(DISTINCT o.PID) >= 5
 ORDER BY c.category, patients DESC;
