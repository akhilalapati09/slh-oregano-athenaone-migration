/* EHR_S07_family_history.sql - SEGMENT 07: FAMILY HISTORY.                                                     READ-ONLY.
   athena target : Notesfield import, Section Name FAMILYHISTORY (Notesfield Specifications.xlsx).
   Source        : ML.FAMILYHEALTHHISTORY -> ML.FHXRELATIONSHIP (relative) -> ML.MASTERDIAGNOSIS (SNOMED condition);
                   plus ML.PROBLEM rows with QUALIFIER 'FH OF' (older "family history of" entries on the problem list).
   Rules         : R1 FAMILYHEALTHHISTORY: FILEDINERROR <> 'Y'; active and inactive (inactive -> note starts '(inactive)').
                   R2 PROBLEM 'FH OF': current row (XID = 1e35, CHANGE NOT IN (10,11,12)), STOPREASON not E / T
                      (entry error / correction); active and stopped (stopped -> note starts '(inactive)').
                   R3 any date (family history is not time-bound).
                   R4 Notes = '<relative>: <condition> - <comments>'; Note Date = signed / onset date.
   HOW TO RUN    : F5 on ONA0067, enter one PM PatientId for :pm_patient_id. OUTPUT IS PHI - review on ONA0067 only. */
WITH link AS (
  SELECT p.PID, p.PATIENTID AS ehr_mrn, TRIM(e.EXTERNALID) AS pm_patient_id, p.PSTATUS, p.ISPATIENT,
         p.LASTNAME, p.FIRSTNAME, p.MIDDLENAME, p.DATEOFBIRTH, p.SEX,
         SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) OVER (PARTITION BY TRIM(e.EXTERNALID)) AS live_charts
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) = :pm_patient_id),
pat AS (SELECT * FROM link WHERE ISPATIENT = 'Y' AND (NVL(PSTATUS, 'A') <> 'O' OR live_charts = 0)),
fhx AS (
  SELECT f.PID, f.FAMILYHEALTHHISTORYID AS src_id, 'FAMILYHEALTHHISTORY' AS src_table,
         TRIM(CASE WHEN f.INACTIVE = 'Y' THEN '(inactive) ' END || NVL(r.RELATION, r.DESCRIPTION) || ': '
              || NVL(md.LONGDESCRIPTION, f.DESCRIPTION)
              || CASE WHEN f.FHXCOMMENTS IS NOT NULL THEN ' - ' || f.FHXCOMMENTS END) AS note,
         f.SIGNEDDATE AS note_date
    FROM ML.FAMILYHEALTHHISTORY f
    LEFT JOIN ML.FHXRELATIONSHIP r  ON r.FHXRELATIONSHIPID = f.FHXRELATIONSHIPID
    LEFT JOIN ML.MASTERDIAGNOSIS md ON md.MASTERDIAGNOSISID = f.SNOMEDMASTERDIAGNOSISID
   WHERE f.PID IN (SELECT PID FROM pat)
     AND NVL(f.FILEDINERROR, 'N') <> 'Y'
  UNION ALL
  SELECT pr.PID, pr.SPRID, 'PROBLEM FH OF',
         CASE WHEN pr.STOPDATE <= SYSDATE THEN '(inactive) ' END || 'Family history of ' || pr.DESCRIPTION, pr.ONSETDATE
    FROM ML.PROBLEM pr
   WHERE pr.PID IN (SELECT PID FROM pat)
     AND UPPER(TRIM(pr.QUALIFIER)) = 'FH OF'
     AND pr.XID = 1e35 AND pr.CHANGE NOT IN (10, 11, 12)
     AND NVL(pr.STOPREASON, '-') NOT IN ('E', 'T'))
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Legal Sex",
  'FAMILYHISTORY'                                                AS "Section Name",
  SUBSTR(fhx.note, 1, 4000)                                      AS "Notes",
  TO_CHAR(fhx.note_date, 'MM/DD/YYYY')                           AS "Note Date",
  pat.ehr_mrn AS src_ehr_mrn, fhx.src_table, fhx.src_id
FROM fhx JOIN pat ON pat.PID = fhx.PID
ORDER BY pat.ehr_mrn, fhx.note_date;
