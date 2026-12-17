/* EHR_S03_allergies.sql - SEGMENT 03: ALLERGIES.                                                               READ-ONLY.
   athena target : Allergies import (Allergies Specifications.xlsx); uncoded / non-drug allergies -> Notesfield ALLERGY.
   Source        : ML.ALLERGY (+ ML.PERSON.NKDA for "no known drug allergies", see segment 00).
   Rules         : R1 current row: XID = 1e35 AND CHANGE NOT IN (10,11,12). STOPREASON E (entry error) and the superseded
                      versions C (changed) / P (corrected) are left out - the new version is its own row. Plus REMOVED
                      items: their last row (CHANGE 0) has no newer row (EHR_A11). Removed = never active, include_flag
                      ASK until the client decides (README D2).
                   R2 all allergies, active and stopped, any date (README D1, D2). Active (stop date empty or in the
                      future) -> Allergy Status 1; stopped (A disproved, D removed, O other) -> Allergy Status 0.
                   R3 Allergy Code / Concept Type: 11-digit NDC (NDCLABPROD + NDCPACKAGE) -> 'NDC'. athena's import has
                      no SNOMED concept type, so food / environmental allergies (ALLERGY.SNOMED) and uncoded drug
                      allergies -> include_flag N, Notesfield ALLERGY (README D5).
                   R4 Reactions: EMR stores free text (DESCRIPTION) plus Y flags (RASH, GI, HEME, RESP, SHOCK, OTHER).
                      Flags -> src_reaction_flags for mapping to athena's 'Allergy Reactions' list; free text -> Notes.
                      Severity is not recorded in the EMR (column unused) -> blank.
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
alg AS (
  SELECT a.*, CASE WHEN a.CHANGE = 0 THEN 0 WHEN a.STOPDATE IS NULL OR a.STOPDATE > SYSDATE THEN 1 ELSE 0 END AS is_active,
         CASE WHEN LENGTH(a.NDCLABPROD) = 9 AND LENGTH(a.NDCPACKAGE) = 2 THEN a.NDCLABPROD || a.NDCPACKAGE END AS ndc11,
         RTRIM(CASE WHEN a.RASH = 'Y' THEN 'Rash, ' END || CASE WHEN a.GI = 'Y' THEN 'GI, ' END
               || CASE WHEN a.HEME = 'Y' THEN 'Heme, ' END || CASE WHEN a.RESP = 'Y' THEN 'Respiratory, ' END
               || CASE WHEN a.SHOCK = 'Y' THEN 'Shock, ' END || CASE WHEN a.OTHER = 'Y' THEN 'Other, ' END, ', ') AS flags
    FROM ML.ALLERGY a LEFT JOIN ML.ALLERGY n ON n.AID = a.XID AND n.PID = a.PID
   WHERE a.PID IN (SELECT PID FROM pat)
     AND ((a.XID = 1e35 AND a.CHANGE NOT IN (10, 11, 12))
          OR (a.CHANGE = 0 AND a.XID <> 1e35 AND n.AID IS NULL))
     AND NVL(a.STOPREASON, '-') NOT IN ('E', 'C', 'P'))
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Legal Sex",
  alg.ndc11                                                      AS "Allergy Code",
  CASE WHEN alg.ndc11 IS NOT NULL THEN 'NDC' END                 AS "Allergy Concept Type",
  alg.NAME                                                       AS "Allergy Name",
  TO_CHAR(alg.ONSETDATE, 'MM/DD/YYYY')                           AS "Onset Date",
  alg.is_active                                                  AS "Allergy Status",
  SUBSTR(alg.DESCRIPTION, 1, 4000)                               AS "Notes",
  TO_CHAR(SYSDATE, 'MM/DD/YYYY')                                 AS "Extraction Date",
  CAST(NULL AS VARCHAR2(100))                                    AS "Allergy Reaction 1",
  CAST(NULL AS VARCHAR2(50))                                     AS "Allergy Reaction Severity 1",
  pat.ehr_mrn AS src_ehr_mrn, alg.AID AS src_allergy_id, alg.ALLCLASS AS src_allergy_class, alg.SNOMED AS src_snomed,
  alg.flags AS src_reaction_flags, alg.APROXONSETDATE AS src_approx_onset,
  alg.STOPREASON AS src_stop_reason, 
  CASE WHEN alg.is_active = 0 AND alg.STOPDATE <= SYSDATE THEN TO_CHAR(alg.STOPDATE, 'MM/DD/YYYY') END AS src_stop_date,
  alg.SDID AS src_entered_in_document, sl.NAME AS src_entered_location,
  TRIM(su.LASTNAME || ', ' || su.FIRSTNAME) AS src_signed_by,
  TO_CHAR(alg.DB_CREATE_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_created,
  TO_CHAR(alg.DB_UPDATED_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_updated,
  CASE WHEN alg.CHANGE = 0 THEN 'ASK' WHEN alg.ndc11 IS NULL THEN 'N' ELSE 'Y' END AS include_flag,
  CASE WHEN alg.CHANGE = 0 THEN 'removed from the list - waiting for client decision'
       WHEN alg.ndc11 IS NULL THEN 'non-drug or uncoded - Notesfield ALLERGY' END AS exclude_reason
FROM alg JOIN pat ON pat.PID = alg.PID
LEFT JOIN ML.DOCUMENT sd ON sd.SDID = alg.SDID
LEFT JOIN ML.LOCREG sl  ON sl.LOCID = sd.LOCOFCARE
LEFT JOIN ML.USR su     ON su.PVID = alg.PUBUSER
ORDER BY pat.ehr_mrn, alg.is_active DESC, alg.NAME;
