/* EHR_S08_surgical_history.sql - SEGMENT 08: SURGICAL HISTORY.                                                 READ-ONLY.
   athena target : Surgicalhistory import (Surgicalhistory Specifications.xlsx); uncoded -> Notesfield SURGICALHISTORY.
   Source        : (1) ML.PROBLEM rows with QUALIFIER 'S/P' (status post) -> ML.MASTERDIAGNOSIS (SNOMED);
                   (2) ML.OBS past-surgical-history observations (surg CTE list) -> ML.OBSHEAD. The real source: OBS
                   'PAST SURG HX' has 65,431 patients / 217,336 rows, S/P problems only 127 (audit 2026-11-25).
                   Operative reports themselves migrate as documents (segment 09).
   Rules         : R1 current row (XID = 1e35, CHANGE NOT IN (10,11,12)), STOPREASON not E / T.
                   R2 any date (surgical history is lifetime), active or not - an S/P entry is history either way.
                   R3 Procedure Code Type 'SNOMED' + SNOMED code when present; otherwise include_flag N -> Notesfield
                      SURGICALHISTORY with the description (athena needs a CPT or SNOMED type here) - README D8.
                   R4 Surgery Date = onset date (the date the procedure happened, as entered).
                   R5 observations: current row (XID = 1e35, CHANGE NOT IN (10,11,12)), value not blank, every value any
                      date; free text -> include_flag N -> Notesfield SURGICALHISTORY '<item description>: <value>';
                      Surgery Date = the observation date (when it was recorded - the text may hold the real date).
                      The surg CTE list = RAW PULL (user 12/03): every surgical-history term of the Q4 run
                      2026-11-26; the ETL builder keeps the basics (athena_clinical.SURGICAL_BASICS) + every S/P
                      problem. Left out as not history: 'reviewed' flags, exam / scheduling / anesthesia / surgeon
                      fields, surgery plans and prep.
                   src_source = 'PROBLEM S/P' or 'OBS <term>'; src_problem_id = SPRID or OBSID.
   HOW TO RUN    : F5 on ONA0067, enter one PM PatientId for :pm_patient_id. OUTPUT IS PHI - review on ONA0067 only. */
WITH link AS (
  SELECT p.PID, p.PATIENTID AS ehr_mrn, TRIM(e.EXTERNALID) AS pm_patient_id, p.PSTATUS, p.ISPATIENT,
         p.LASTNAME, p.FIRSTNAME, p.MIDDLENAME, p.DATEOFBIRTH, p.SEX,
         SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) OVER (PARTITION BY TRIM(e.EXTERNALID)) AS live_charts
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) = :pm_patient_id),
pat AS (SELECT * FROM link WHERE ISPATIENT = 'Y' AND (NVL(PSTATUS, 'A') <> 'O' OR live_charts = 0)),
surg AS (SELECT h.HDID, h.NAME, NVL(h.DESCRIPTION, h.NAME) AS label FROM ML.OBSHEAD h WHERE h.NAME IN (
      'PAST SURG HX', 'DEP SURGERY', 'SURG COMM', 'GYN SURGERY', 'GYNSURG CMTS', 'CHOLECYSTECT', 'HYSTRCMY YR',
      'SUR PROCNAME', 'DATEOFSURG', 'PRIMARY SURG', 'SURGERY TYPE', 'LUMBRLAMINEC', 'PMH SURGERY', 'LEEP W/ECC',
      'PMH CATRCTSG', 'PMH KNEE SRG', 'PMH CRVLAMEC', 'PMH UTER SRG', 'PMH FOOTSURG', 'PMH ARTHROSH', 'PMH PROS SRG',
      'PMH PACEMAKR', 'HERNIA SURG', 'PMH THYRD SG', 'PMHSINUSURG', 'CARDIO SURG', 'PMHBRSTSURG', 'PERIPVASSURG',
      'ULCERSURGERY', 'RENAL SURGER', 'PMH LUNG SRG')),
sobs AS (
  SELECT o.PID, o.OBSDATE, o.OBSID, TRIM(o.OBSVALUE) AS val, s.NAME, s.label
    FROM ML.OBS o JOIN surg s ON s.HDID = o.HDID
   WHERE o.PID IN (SELECT PID FROM pat)
     AND o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
     AND TRIM(o.OBSVALUE) IS NOT NULL)
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Sex",
  CASE WHEN sn.CODE IS NOT NULL THEN 'SNOMED' END                AS "Procedure Code Type",
  NVL(sn.CODE, pr.DESCRIPTION)                                   AS "Procedure",
  TO_CHAR(pr.ONSETDATE, 'MM/DD/YYYY')                            AS "Surgery Date",
  SUBSTR(pr.DESCRIPTION, 1, 4000)                                AS "Note",
  pat.ehr_mrn AS src_ehr_mrn, pr.SPRID AS src_problem_id, pr.APROXONSETDATE AS src_approx_date,
  'PROBLEM S/P'                                                  AS src_source,
  CASE WHEN sn.CODE IS NULL THEN 'N' ELSE 'Y' END                AS include_flag,
  CASE WHEN sn.CODE IS NULL THEN 'no SNOMED code - Notesfield SURGICALHISTORY' END AS exclude_reason
FROM ML.PROBLEM pr
JOIN pat ON pat.PID = pr.PID
LEFT JOIN ML.MASTERDIAGNOSIS sn ON sn.MASTERDIAGNOSISID = pr.SNOMEDMASTERDIAGNOSISID AND sn.CODETYPE = 2
WHERE UPPER(TRIM(pr.QUALIFIER)) = 'S/P'
  AND pr.XID = 1e35 AND pr.CHANGE NOT IN (10, 11, 12)
  AND NVL(pr.STOPREASON, '-') NOT IN ('E', 'T')
UNION ALL
SELECT
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Sex",
  NULL                                                           AS "Procedure Code Type",
  SUBSTR(so.val, 1, 4000)                                        AS "Procedure",
  TO_CHAR(so.OBSDATE, 'MM/DD/YYYY')                              AS "Surgery Date",
  SUBSTR(so.label || ': ' || so.val, 1, 4000)                    AS "Note",
  pat.ehr_mrn AS src_ehr_mrn, so.OBSID AS src_problem_id, NULL AS src_approx_date,
  'OBS ' || so.NAME                                              AS src_source,
  'N'                                                            AS include_flag,
  'observation - Notesfield SURGICALHISTORY'                     AS exclude_reason
FROM sobs so
JOIN pat ON pat.PID = so.PID
ORDER BY src_ehr_mrn, src_source, src_problem_id;
