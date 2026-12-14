/* EHR_S02_medications.sql - SEGMENT 02: MEDICATION LIST.                                                       READ-ONLY.
   athena target : Medication import (Medication Specifications.xlsx).
   Source        : ML.MEDICATE.
   Rules         : R1 current row: XID = 1e35 AND CHANGE NOT IN (10,11,12,16,26) (filed in error / deleted); plus REMOVED
                      items: their last row (CHANGE 0) has no newer row (EHR_A11). Removed = never active and loaded as
                      inactive (client answer D1, 2026-11-26); STOPREASON E (entry error) -> N.
                   R2 active (stop date empty or in the future) -> all; stopped -> all, any stop date
                      (full history - README D1, D2). Status 1 = active, 0 = inactive; Stop Date only for stopped medications.
                   R3 Medication ID / Concept Type: RxNorm (RXNORMIDENTIFIER) -> 'RxNorm_ID'; else 11-digit NDC
                      (NDCLABPROD 9 + NDCPACKAGE 2) -> 'NDC'; neither -> include_flag N, goes to Notesfield MEDICATIONLIST.
                   R4 Sig = INSTRUCTIONS (free text), else the structured dose string. Note = COMMENTS.
                   R5 Stop Reason exported as the EMR code (src_stop_reason) until mapped to athena's list (README D4).
                   R6 Supplies / equipment (MEDCATEGORY N) listed with include_flag N -> Notesfield MEDICATIONLIST
                      (athena's medication list is for drugs - README D4).
   R7 a row entered in a note whose type is 'Filed in Error' -> include_flag N, 'note filed in error' (left out;
                      2026-11-27 probe: 1 medication).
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
med AS (
  SELECT m.*, CASE WHEN m.CHANGE = 0 THEN 0 WHEN m.STOPDATE IS NULL OR m.STOPDATE > SYSDATE THEN 1 ELSE 0 END AS is_active,
         TRIM(m.RXNORMIDENTIFIER) AS rxnorm,
         CASE WHEN LENGTH(m.NDCLABPROD) = 9 AND LENGTH(m.NDCPACKAGE) = 2 THEN m.NDCLABPROD || m.NDCPACKAGE END AS ndc11
    FROM ML.MEDICATE m LEFT JOIN ML.MEDICATE n ON n.MID = m.XID AND n.PID = m.PID
   WHERE m.PID IN (SELECT PID FROM pat)
     AND ((m.XID = 1e35 AND m.CHANGE NOT IN (10, 11, 12, 16, 26))
          OR (m.CHANGE = 0 AND m.XID <> 1e35 AND n.MID IS NULL)))
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name",
  TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB", pat.SEX AS "Legal Sex",
  med.DESCRIPTION                                                AS "Medication Name",
  NVL(med.rxnorm, med.ndc11)                                     AS "Medication ID",
  CASE WHEN med.rxnorm IS NOT NULL THEN 'RxNorm_ID' WHEN med.ndc11 IS NOT NULL THEN 'NDC' END AS "Concept Type",
  SUBSTR(NVL(med.INSTRUCTIONS, med.DOSESTRING), 1, 4000)         AS "Sig",
  CAST(NULL AS VARCHAR2(10))                                     AS "Fill Date",
  TO_CHAR(med.STARTDATE, 'MM/DD/YYYY')                           AS "Start Date",
  CASE WHEN med.is_active = 0 AND med.STOPDATE <= SYSDATE THEN TO_CHAR(med.STOPDATE, 'MM/DD/YYYY') END AS "Stop Date",
  CAST(NULL AS VARCHAR2(50))                                     AS "Stop Reason",
  med.is_active                                                  AS "Status",
  SUBSTR(med.COMMENTS, 1, 4000)                                  AS "Note",
  TO_CHAR(SYSDATE, 'MM/DD/YYYY')                                 AS "Extraction Date",
  pat.ehr_mrn AS src_ehr_mrn, med.MID AS src_medication_id, med.STOPREASON AS src_stop_reason,
  med.MEDCATEGORY AS src_med_category,
  med.SDID AS src_entered_in_document, sl.NAME AS src_entered_location,
  TRIM(su.LASTNAME || ', ' || su.FIRSTNAME) AS src_signed_by,
  TO_CHAR(med.DB_CREATE_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_created,
  TO_CHAR(med.DB_UPDATED_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_updated,
  CASE WHEN sdt.DESCRIPTION = 'Filed in Error' THEN 'N'
       WHEN med.CHANGE = 0 AND med.STOPREASON = 'E' THEN 'N'
       WHEN med.MEDCATEGORY = 'N' OR NVL(med.rxnorm, med.ndc11) IS NULL THEN 'N' ELSE 'Y' END AS include_flag,
  CASE WHEN sdt.DESCRIPTION = 'Filed in Error' THEN 'note filed in error'
       WHEN med.CHANGE = 0 AND med.STOPREASON = 'E' THEN 'removed - entered in error'
       WHEN med.MEDCATEGORY = 'N' THEN 'supply / equipment - Notesfield MEDICATIONLIST'
       WHEN NVL(med.rxnorm, med.ndc11) IS NULL THEN 'uncoded - Notesfield MEDICATIONLIST' END AS exclude_reason
FROM med
JOIN pat ON pat.PID = med.PID
LEFT JOIN ML.DOCUMENT sd ON sd.SDID = med.SDID
LEFT JOIN ML.DOCTYPES sdt ON sdt.DTID = sd.DOCTYPE
LEFT JOIN ML.LOCREG sl  ON sl.LOCID = sd.LOCOFCARE
LEFT JOIN ML.USR su     ON su.PVID = med.PUBUSER
ORDER BY pat.ehr_mrn, med.is_active DESC, med.STARTDATE;
