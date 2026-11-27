/* EHR_S08_surgical_history.sql - SEGMENT 08: SURGICAL HISTORY.                                                 READ-ONLY.
   athena target : Surgicalhistory import (Surgicalhistory Specifications.xlsx); uncoded -> Notesfield SURGICALHISTORY.
   Source        : ML.PROBLEM rows with QUALIFIER 'S/P' (status post) -> ML.MASTERDIAGNOSIS (SNOMED).
                   athenaFlow has no separate surgical-history table; surgeries are recorded as "S/P <procedure>"
                   problems. Operative reports themselves migrate as documents (segment 09).
   Rules         : R1 current row (XID = 1e35, CHANGE NOT IN (10,11,12)), STOPREASON not E / T.
                   R2 any date (surgical history is lifetime), active or not - an S/P entry is history either way.
                   R3 Procedure Code Type 'SNOMED' + SNOMED code when present; otherwise include_flag N -> Notesfield
                      SURGICALHISTORY with the description (athena needs a CPT or SNOMED type here) - README D8.
                   R4 Surgery Date = onset date (the date the procedure happened, as entered).
   HOW TO RUN    : F5 on ONA0067, enter one PM PatientId for :pm_patient_id. OUTPUT IS PHI - review on ONA0067 only. */
WITH link AS (
  SELECT p.PID, p.PATIENTID AS ehr_mrn, TRIM(e.EXTERNALID) AS pm_patient_id, p.PSTATUS, p.ISPATIENT,
         p.LASTNAME, p.FIRSTNAME, p.MIDDLENAME, p.DATEOFBIRTH, p.SEX,
         SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) OVER (PARTITION BY TRIM(e.EXTERNALID)) AS live_charts
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) = :pm_patient_id),
pat AS (SELECT * FROM link WHERE ISPATIENT = 'Y' AND (NVL(PSTATUS, 'A') <> 'O' OR live_charts = 0))
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Sex",
  CASE WHEN sn.CODE IS NOT NULL THEN 'SNOMED' END                AS "Procedure Code Type",
  NVL(sn.CODE, pr.DESCRIPTION)                                   AS "Procedure",
  TO_CHAR(pr.ONSETDATE, 'MM/DD/YYYY')                            AS "Surgery Date",
  SUBSTR(pr.DESCRIPTION, 1, 4000)                                AS "Note",
  pat.ehr_mrn AS src_ehr_mrn, pr.SPRID AS src_problem_id, pr.APROXONSETDATE AS src_approx_date,
  CASE WHEN sn.CODE IS NULL THEN 'N' ELSE 'Y' END                AS include_flag,
  CASE WHEN sn.CODE IS NULL THEN 'no SNOMED code - Notesfield SURGICALHISTORY' END AS exclude_reason
FROM ML.PROBLEM pr
JOIN pat ON pat.PID = pr.PID
LEFT JOIN ML.MASTERDIAGNOSIS sn ON sn.MASTERDIAGNOSISID = pr.SNOMEDMASTERDIAGNOSISID AND sn.CODETYPE = 2
WHERE UPPER(TRIM(pr.QUALIFIER)) = 'S/P'
  AND pr.XID = 1e35 AND pr.CHANGE NOT IN (10, 11, 12)
  AND NVL(pr.STOPREASON, '-') NOT IN ('E', 'T')
ORDER BY pat.ehr_mrn, pr.ONSETDATE;
