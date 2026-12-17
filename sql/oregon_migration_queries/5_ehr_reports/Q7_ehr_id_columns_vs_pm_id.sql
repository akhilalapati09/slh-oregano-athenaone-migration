-- Q7: Which EHR chart number is the one staff know? For every PM-linked chart (not obsolete), how often PERSON.MEDRECNO,
-- PERSON.EXTERNALID and PERSON.PATIENTID equal the PM PatientId (EXTID, PM interface space). READ-ONLY, counts only.
-- Decides the Legacy EHR ID value in the Stage 1 Clientrecordnumber / Demographicsmatch files and the Stage 2 match key.
WITH link AS (
  SELECT TRIM(e.EXTERNALID) AS pm, TRIM(p.MEDRECNO) AS medrec, TRIM(p.EXTERNALID) AS ext, TRIM(p.PATIENTID) AS chart_no
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND p.ISPATIENT = 'Y' AND NVL(p.PSTATUS, 'A') <> 'O')
SELECT /*csv*/ COUNT(*) AS charts,
       COUNT(medrec) AS medrecno_filled, COUNT(DISTINCT medrec) AS medrecno_distinct,
       SUM(CASE WHEN medrec = pm THEN 1 ELSE 0 END) AS medrecno_equals_pm,
       SUM(CASE WHEN LTRIM(medrec, '0') = LTRIM(pm, '0') THEN 1 ELSE 0 END) AS medrecno_equals_pm_no_zeros,
       SUM(CASE WHEN REGEXP_LIKE(medrec, '^[0-9]+$') THEN 1 ELSE 0 END) AS medrecno_numeric,
       MIN(LENGTH(medrec)) AS medrecno_min_len, MAX(LENGTH(medrec)) AS medrecno_max_len,
       COUNT(ext) AS externalid_filled, SUM(CASE WHEN ext = pm THEN 1 ELSE 0 END) AS externalid_equals_pm,
       COUNT(chart_no) AS patientid_filled, SUM(CASE WHEN chart_no = pm THEN 1 ELSE 0 END) AS patientid_equals_pm
  FROM link
