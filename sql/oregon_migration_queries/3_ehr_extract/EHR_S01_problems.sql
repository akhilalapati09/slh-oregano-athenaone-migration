/* EHR_S01_problems.sql - SEGMENT 01: PROBLEM LIST.                                                              READ-ONLY.
   athena target : Problems import (Problems Specifications.xlsx).
   Source        : ML.PROBLEM -> ML.MASTERDIAGNOSIS (SNOMED CODETYPE 2, ICD-10-CM CODETYPE 8).
   Rules         : R1 current row: XID = 1e35 AND CHANGE NOT IN (10,11,12) (10/11/12 = filed in error); plus REMOVED items:
                      their last row (CHANGE 0) has no newer row (EHR_A11). Removed = never active, include_flag ASK
                      until the client decides (README D2).
                   R2 drop entered-in-error / correction rows: STOPREASON E, T.
                   R3 QUALIFIER 'FH OF' (family history) -> segment 07; 'S/P' (status post) -> segment 08; not here.
                   R4 active (no stop date, or stop date in the future - EMR uses 12/31/4700) -> all, any onset date.
                      inactive / resolved -> all, any stop date (full history - README D1, D2).
                   R5 Problem Code Type = SNOMED when the problem has a SNOMED code (athena's recommended type),
                      else ICD-10; ICD-10 Codes always filled when known. No code at all -> include_flag N, goes to the
                      Notesfield PROBLEMLIST section instead (README D3).
                   R6 Status: active -> 'active'; STOPREASON S (resolved) -> 'resolved'; other stops -> 'inactive'.
                      End Date only for stopped problems. Legacy qualifier (R/O, HXOF, ...) kept in Problem Note.
   Audit columns : src_entered_in_document / src_entered_location (the signed note the entry was made in and its
                   location of care), src_signed_by, src_db_created / src_db_updated (database timestamps).
   HOW TO RUN    : F5 on ONA0067, enter one PM PatientId for :pm_patient_id. OUTPUT IS PHI - review on ONA0067 only. */
WITH link AS (
  SELECT p.PID, p.PATIENTID AS ehr_mrn, TRIM(e.EXTERNALID) AS pm_patient_id, p.PSTATUS, p.ISPATIENT,
         p.LASTNAME, p.FIRSTNAME, p.MIDDLENAME, p.DATEOFBIRTH, p.SEX,
         SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) OVER (PARTITION BY TRIM(e.EXTERNALID)) AS live_charts
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) = :pm_patient_id),
pat AS (SELECT * FROM link WHERE ISPATIENT = 'Y' AND (NVL(PSTATUS, 'A') <> 'O' OR live_charts = 0)),
prb AS (
  SELECT pr.*, CASE WHEN pr.CHANGE = 0 THEN 0 WHEN pr.STOPDATE IS NULL OR pr.STOPDATE > SYSDATE THEN 1 ELSE 0 END AS is_active
    FROM ML.PROBLEM pr LEFT JOIN ML.PROBLEM n ON n.SPRID = pr.XID AND n.PID = pr.PID
   WHERE pr.PID IN (SELECT PID FROM pat)
     AND ((pr.XID = 1e35 AND pr.CHANGE NOT IN (10, 11, 12))
          OR (pr.CHANGE = 0 AND pr.XID <> 1e35 AND n.SPRID IS NULL))
     AND NVL(pr.STOPREASON, '-') NOT IN ('E', 'T')
     AND NVL(UPPER(TRIM(pr.QUALIFIER)), '-') NOT IN ('FH OF', 'S/P'))
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Sex",
  CASE WHEN sn.CODE IS NOT NULL THEN 'SNOMED' WHEN i10.CODE IS NOT NULL THEN 'ICD-10' END AS "Problem Code Type",
  NVL(sn.CODE, i10.CODE)                                         AS "Problem Code",
  i10.CODE                                                       AS "ICD-10 Codes",
  TO_CHAR(prb.ONSETDATE, 'MM/DD/YYYY')                           AS "Start Date",
  CASE WHEN prb.is_active = 1 THEN 'active' WHEN prb.STOPREASON = 'S' THEN 'resolved' ELSE 'inactive' END AS "Status",
  SUBSTR(TRIM(CASE WHEN prb.QUALIFIER IS NOT NULL AND UPPER(TRIM(prb.QUALIFIER)) <> 'DX OF' THEN prb.QUALIFIER || ' ' END
              || prb.DESCRIPTION), 1, 4000)                      AS "Problem Note",
  CASE WHEN prb.is_active = 0 AND prb.STOPDATE <= SYSDATE THEN TO_CHAR(prb.STOPDATE, 'MM/DD/YYYY') END AS "End Date",
  TO_CHAR(SYSDATE, 'MM/DD/YYYY')                                 AS "Extraction Date",
  pat.ehr_mrn AS src_ehr_mrn, prb.SPRID AS src_problem_id, prb.QUALIFIER AS src_qualifier, prb.CODE AS src_code,
  prb.STOPREASON AS src_stop_reason,
  prb.SDID AS src_entered_in_document, sl.NAME AS src_entered_location,
  TRIM(su.LASTNAME || ', ' || su.FIRSTNAME) AS src_signed_by,
  TO_CHAR(prb.DB_CREATE_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_created,
  TO_CHAR(prb.DB_UPDATED_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_updated,
  CASE WHEN prb.CHANGE = 0 THEN 'ASK' WHEN NVL(sn.CODE, i10.CODE) IS NULL THEN 'N' ELSE 'Y' END AS include_flag,
  CASE WHEN prb.CHANGE = 0 AND prb.STOPREASON = 'O' THEN 'ruled out - waiting for client decision'
       WHEN prb.CHANGE = 0 THEN 'removed from the list - waiting for client decision'
       WHEN NVL(sn.CODE, i10.CODE) IS NULL THEN 'uncoded - Notesfield PROBLEMLIST' END AS exclude_reason
FROM prb
JOIN pat ON pat.PID = prb.PID
LEFT JOIN ML.MASTERDIAGNOSIS sn  ON sn.MASTERDIAGNOSISID  = prb.SNOMEDMASTERDIAGNOSISID AND sn.CODETYPE = 2
LEFT JOIN ML.MASTERDIAGNOSIS i10 ON i10.MASTERDIAGNOSISID = prb.ICD10MASTERDIAGNOSISID  AND i10.CODETYPE = 8
LEFT JOIN ML.DOCUMENT sd ON sd.SDID = prb.SDID
LEFT JOIN ML.LOCREG sl  ON sl.LOCID = sd.LOCOFCARE
LEFT JOIN ML.USR su     ON su.PVID = prb.PUBUSER
ORDER BY pat.ehr_mrn, prb.is_active DESC, prb.ONSETDATE, prb.SPRID;
