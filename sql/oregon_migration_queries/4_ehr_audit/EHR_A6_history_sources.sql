/* EHR_A6_history_sources.sql - WHERE does this EHR keep immunizations, surgical history and allergy history?
   READ-ONLY, counts + clinical term names only (no patient values; terms shown only when >= 5 patients have them).
   WHY: the 25-patient test (2026-11-20) found 0 immunizations (ML.IMMUNIZATION) and 0 surgical history (PROBLEM 'S/P')
   and only active allergies. Before the full extract we confirm whether this practice records them elsewhere (problem
   qualifiers such as HXOF 'History of', flowsheet observations) so nothing is silently missed.
   Scope: patients linked to a PM PatientId (ID space 1488220451000640). Query E is heavy (OBS) - run outside clinic hours. */

-- Query A. Problem list by qualifier (current rows): which qualifiers this practice uses.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(pr.QUALIFIER, '<blank>') AS qualifier,
       COUNT(*) AS problem_rows,
       SUM(CASE WHEN pr.STOPDATE IS NULL OR pr.STOPDATE > SYSDATE THEN 1 ELSE 0 END) AS active_rows,
       COUNT(DISTINCT pr.PID) AS patients
  FROM ML.PROBLEM pr JOIN pats p ON p.pid = pr.PID
 WHERE pr.XID = 1e35 AND pr.CHANGE NOT IN (10, 11, 12) AND NVL(pr.STOPREASON, '-') NOT IN ('E', 'T')
 GROUP BY NVL(pr.QUALIFIER, '<blank>')
 ORDER BY problem_rows DESC;

-- Query B. Top 'History of' / 'Status post' problem terms (>= 5 patients) - are surgeries recorded as HXOF?
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ * FROM (
SELECT pr.QUALIFIER AS qualifier, UPPER(TRIM(pr.DESCRIPTION)) AS problem_term,
       COUNT(*) AS problem_rows, COUNT(DISTINCT pr.PID) AS patients
  FROM ML.PROBLEM pr JOIN pats p ON p.pid = pr.PID
 WHERE pr.XID = 1e35 AND pr.CHANGE NOT IN (10, 11, 12) AND NVL(pr.STOPREASON, '-') NOT IN ('E', 'T')
   AND UPPER(TRIM(pr.QUALIFIER)) IN ('HXOF', 'HX OF', 'S/P')
 GROUP BY pr.QUALIFIER, UPPER(TRIM(pr.DESCRIPTION))
HAVING COUNT(DISTINCT pr.PID) >= 5
 ORDER BY patients DESC)
 WHERE ROWNUM <= 60;

-- Query C. Immunization module: every row by state, our patients vs all.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ CASE WHEN p.pid IS NULL THEN 'not PM-linked' ELSE 'PM-linked' END AS patients_group,
       NVL(i.INACTIVE, '<blank>') AS inactive, NVL(i.FILEDINERROR, '<blank>') AS filed_in_error,
       NVL(i.WASGIVEN, '<blank>') AS was_given,
       CASE WHEN TRIM(i.CVXCODE) IS NULL THEN 'N' ELSE 'Y' END AS has_cvx,
       COUNT(*) AS immunization_rows, COUNT(DISTINCT i.PID) AS patients,
       TO_CHAR(MIN(i.ADMINISTEREDDATE), 'YYYY') AS first_year, TO_CHAR(MAX(i.ADMINISTEREDDATE), 'YYYY') AS last_year
  FROM ML.IMMUNIZATION i LEFT JOIN pats p ON p.pid = i.PID
 GROUP BY CASE WHEN p.pid IS NULL THEN 'not PM-linked' ELSE 'PM-linked' END, NVL(i.INACTIVE, '<blank>'),
          NVL(i.FILEDINERROR, '<blank>'), NVL(i.WASGIVEN, '<blank>'), CASE WHEN TRIM(i.CVXCODE) IS NULL THEN 'N' ELSE 'Y' END
 ORDER BY 1, immunization_rows DESC;

-- Query D. Allergies (current rows) by stop reason: are stopped allergies recorded at all?
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ CASE WHEN a.STOPDATE IS NULL OR a.STOPDATE > SYSDATE THEN 'active' ELSE 'stopped' END AS state,
       NVL(a.STOPREASON, '<blank>') AS stop_reason, COUNT(*) AS allergy_rows, COUNT(DISTINCT a.PID) AS patients
  FROM ML.ALLERGY a JOIN pats p ON p.pid = a.PID
 WHERE a.XID = 1e35 AND a.CHANGE NOT IN (10, 11, 12)
 GROUP BY CASE WHEN a.STOPDATE IS NULL OR a.STOPDATE > SYSDATE THEN 'active' ELSE 'stopped' END, NVL(a.STOPREASON, '<blank>')
 ORDER BY 1, allergy_rows DESC;

-- Query E. Flowsheet observations that look like vaccines or surgical history (current rows, our patients).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
cand AS (
  SELECT h.HDID, h.NAME, h.DESCRIPTION, h.OBSTYPE
    FROM ML.OBSHEAD h
   WHERE REGEXP_LIKE(UPPER(h.NAME || ' ' || h.DESCRIPTION),
                     'VACC|IMMUN|VAX|INFLUENZA|FLU SHOT|TETANUS|TDAP|PNEUMO|HEP ?B|ZOSTER|SHINGLES|COVID|MMR|HPV|'
                     || 'SURG|OPERAT|PROCED|S/P|POST ?OP|PSH|PAST SURG'))
SELECT /*csv*/ c.NAME AS obs_name, c.DESCRIPTION AS obs_description, c.OBSTYPE AS obs_type,
       COUNT(*) AS obs_rows, COUNT(DISTINCT o.PID) AS patients,
       TO_CHAR(MIN(o.OBSDATE), 'YYYY') AS first_year, TO_CHAR(MAX(o.OBSDATE), 'YYYY') AS last_year
  FROM cand c JOIN ML.OBS o ON o.HDID = c.HDID JOIN pats p ON p.pid = o.PID
 WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
 GROUP BY c.NAME, c.DESCRIPTION, c.OBSTYPE
HAVING COUNT(DISTINCT o.PID) >= 5
 ORDER BY patients DESC;
