/* ehr_mrn_check.sql - run in SQL Developer (Oracle EHR, connection cpoemr, login ONASMARTLINKS) on ONA0067. READ-ONLY.
   Goal: find the link from the EHR patient (PERSON.PATIENTID = the chart MRN, e.g. 999999-9999999 - format confirmed) to the
   PM PatientId our files use (a number). PERSON.MEDRECNO / EXTERNALID are blank for that patient, so the link should
   be in EXTID (one row per patient per external system, e.g. the PM).
   Every result is a count, a Y/N or a format (9 = digit, A = letter) - no patient values - safe to send back.
   Run as a script (F5). Query A asks for :pm_patient_id and :ehr_mrn of one patient - never write them into this file. */

-- A. The patient you found: every external ID the EHR holds for them, by system.
--    exact = the ID is :pm_patient_id; no_zeros = it is :pm_patient_id once leading zeros/spaces are removed; format = its shape.
SELECT NVL(s.DESCRIPTION, '<space not in EXTIDSPACE>') AS id_space, e.EXTERNALSPACE,
       CASE WHEN TRIM(e.EXTERNALID) = :pm_patient_id THEN 'Y' ELSE 'N' END AS exact,
       CASE WHEN LTRIM(TRIM(e.EXTERNALID), '0') = :pm_patient_id THEN 'Y' ELSE 'N' END AS no_zeros,
       REGEXP_REPLACE(REGEXP_REPLACE(TRIM(e.EXTERNALID), '[0-9]', '9'), '[A-Za-z]', 'A') AS format
  FROM ML.PERSON p
  JOIN ML.EXTID e ON e.INTERNALID = p.PID
  LEFT JOIN ML.EXTIDSPACE s ON s.EXTERNALSPACE = e.EXTERNALSPACE
 WHERE p.PATIENTID = :ehr_mrn;
-- (no rows = this patient has no external IDs at all; then send B-D anyway)

-- B. All external ID systems: how many EHR patients each links, and the most common ID format.
SELECT NVL(s.DESCRIPTION, '<space not in EXTIDSPACE>') AS id_space, e.EXTERNALSPACE,
       COUNT(*) AS id_rows, COUNT(DISTINCT e.INTERNALID) AS patients,
       STATS_MODE(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(e.EXTERNALID), '[0-9]', '9'), '[A-Za-z]', 'A')) AS common_format
  FROM ML.EXTID e
  LEFT JOIN ML.EXTIDSPACE s ON s.EXTERNALSPACE = e.EXTERNALSPACE
 GROUP BY s.DESCRIPTION, e.EXTERNALSPACE
 ORDER BY patients DESC;

-- C. EHR patients: total, with any external ID, and with none (none = cannot be linked to the PM by ID).
SELECT COUNT(*) AS ehr_patients,
       SUM(CASE WHEN EXISTS (SELECT 1 FROM ML.EXTID e WHERE e.INTERNALID = p.PID) THEN 1 ELSE 0 END) AS with_external_id,
       SUM(CASE WHEN EXISTS (SELECT 1 FROM ML.EXTID e WHERE e.INTERNALID = p.PID) THEN 0 ELSE 1 END) AS without_external_id,
       COUNT(p.MEDRECNO) AS with_medrecno, COUNT(p.EXTERNALID) AS with_person_externalid
  FROM ML.PERSON p
 WHERE p.ISPATIENT = 'Y';

-- D. Formats of the PERSON ID columns across all patients (top 10 per column).
SELECT * FROM (
  SELECT col, fmt, COUNT(*) AS n, ROW_NUMBER() OVER (PARTITION BY col ORDER BY COUNT(*) DESC) AS rk FROM (
    SELECT 'PATIENTID' col, NVL(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(PATIENTID), '[0-9]', '9'), '[A-Za-z]', 'A'), '<blank>') fmt
      FROM ML.PERSON WHERE ISPATIENT = 'Y'
    UNION ALL
    SELECT 'MEDRECNO', NVL(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(MEDRECNO), '[0-9]', '9'), '[A-Za-z]', 'A'), '<blank>')
      FROM ML.PERSON WHERE ISPATIENT = 'Y'
    UNION ALL
    SELECT 'EXTERNALID', NVL(REGEXP_REPLACE(REGEXP_REPLACE(TRIM(EXTERNALID), '[0-9]', '9'), '[A-Za-z]', 'A'), '<blank>')
      FROM ML.PERSON WHERE ISPATIENT = 'Y')
  GROUP BY col, fmt)
 WHERE rk <= 10
 ORDER BY col, rk;

/* ===== The link is found: EXTID space 'MIK-NEUROLOGY' (EXTERNALSPACE 1488220451000640) holds the PM PatientId. ===== */

-- E. Quality of the link (counts only): duplicates either way would break a one-to-one crosswalk.
SELECT COUNT(*) AS link_rows,
       COUNT(DISTINCT e.INTERNALID) AS ehr_patients_linked,
       COUNT(DISTINCT TRIM(e.EXTERNALID)) AS pm_ids_linked,
       SUM(CASE WHEN p.PID IS NULL THEN 1 ELSE 0 END) AS links_to_missing_person,
       SUM(CASE WHEN p.PATIENTID IS NULL AND p.PID IS NOT NULL THEN 1 ELSE 0 END) AS person_without_mrn,
       (SELECT COUNT(*) FROM (SELECT TRIM(EXTERNALID) FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640
                               GROUP BY TRIM(EXTERNALID) HAVING COUNT(DISTINCT INTERNALID) > 1)) AS pm_ids_on_2plus_ehr_patients,
       (SELECT COUNT(*) FROM (SELECT INTERNALID FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640
                               GROUP BY INTERNALID HAVING COUNT(DISTINCT TRIM(EXTERNALID)) > 1)) AS ehr_patients_with_2plus_pm_ids
  FROM ML.EXTID e
  LEFT JOIN ML.PERSON p ON p.PID = e.INTERNALID
 WHERE e.EXTERNALSPACE = 1488220451000640;

-- F. The crosswalk export itself is sql/tools/ehr_mrn_export.sql (writes the CSV to the laptop; contains PHI).
