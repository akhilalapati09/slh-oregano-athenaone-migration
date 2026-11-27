/* EHR_S04_immunizations.sql - SEGMENT 04: IMMUNIZATIONS.                                                       READ-ONLY.
   athena target : Immunization import (Immunization Specifications.xlsx).
   Source        : ML.IMMUNIZATION (+ ML.USR for the vaccinator name).
   Rules         : R1 live rows only: INACTIVE 'N' (the dictionary says 0 / 1, the database holds N / Y; both accepted;
                      Y / 1 = superseded history row or removed), FILEDINERROR <> 'Y'.
                   R2 WASGIVEN 'Y' -> structured; 'N' (refused / not given) -> Notesfield (README D6); any other value (the
                      database also holds 'U') -> include_flag N for review: never recorded as a given dose.
                   R3 lifetime history (full history - README D1, D6).
                   R4 Genus ID = CVX code, Concept Type 'CVX'. No CVX -> include_flag N (Notesfield VACCINELIST).
                   R5 Patient-reported (HISTORICAL = 'Y') doses kept; flagged in src_historical.
                   R6 Route / Site / Manufacturer / Units exported as stored; athena validates them against its lists
                      (codes ROUTECODE / SITECODE preferred over descriptions).
   Audit columns : src_entered_in_document / src_entered_location (the signed note the entry was made in and its
                   location of care), src_signed_by / src_signed_date, src_db_created / src_db_updated (database timestamps).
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
  pat.SEX AS "Legal Sex",
  TRIM(i.CVXCODE)                                                AS "Genus ID",
  NVL(i.VACCINENAME, i.MEDICALDISPLAYNAME)                       AS "Genus Name",
  CASE WHEN TRIM(i.CVXCODE) IS NOT NULL THEN 'CVX' END           AS "Concept Type",
  TO_CHAR(i.ADMINISTEREDDATE, 'MM/DD/YYYY')                      AS "Administered Date",
  SUBSTR(TRIM(u.LASTNAME || ', ' || u.FIRSTNAME), 1, 30)         AS "Vaccinator",
  NVL(i.ROUTECODE, i.ROUTE)                                      AS "Route",
  NVL(i.SITECODE, i.SITE)                                        AS "Vaccine Site",
  SUBSTR(i.LOTNUMBER, 1, 30)                                     AS "Lot Number",
  NVL(i.MANUFACTURER, i.MANUFACTURERCODE)                        AS "Manufacturer of the Vaccine",
  TO_CHAR(i.EXPIRATIONDATE, 'MM/DD/YYYY')                        AS "Expiration Date",
  TO_CHAR(SYSDATE, 'MM/DD/YYYY')                                 AS "Extraction Date",
  i.ADMINISTEREDDOSE                                             AS "Amount",
  i.ADMINISTEREDDOSEUNITS                                        AS "Units",
  TO_CHAR(i.VISPUBLISHEDDATE, 'MM/DD/YYYY')                      AS "Date on VIS",
  TO_CHAR(i.VISGIVENDATE, 'MM/DD/YYYY')                          AS "VIS Given",
  pat.ehr_mrn AS src_ehr_mrn, i.IMMUNIZATIONID AS src_immunization_id, i.HISTORICAL AS src_historical,
  i.SIGNED AS src_signed,
  i.SDID AS src_entered_in_document, sl.NAME AS src_entered_location,
  TRIM(su.LASTNAME || ', ' || su.FIRSTNAME) AS src_signed_by,
  TO_CHAR(i.DB_CREATE_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_created,
  TO_CHAR(i.DB_UPDATED_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_updated,
  TO_CHAR(i.SIGNEDDATE, 'MM/DD/YYYY') AS src_signed_date,
  i.WASGIVEN AS src_was_given,
  CASE WHEN NVL(i.WASGIVEN, '-') <> 'Y' OR TRIM(i.CVXCODE) IS NULL THEN 'N' ELSE 'Y' END AS include_flag,
  CASE WHEN i.WASGIVEN = 'N' THEN 'not given / declined - Notesfield VACCINELIST'
       WHEN NVL(i.WASGIVEN, '-') <> 'Y' THEN 'given status unknown - review'
       WHEN TRIM(i.CVXCODE) IS NULL THEN 'no CVX code - Notesfield VACCINELIST' END AS exclude_reason
FROM ML.IMMUNIZATION i
JOIN pat ON pat.PID = i.PID
LEFT JOIN ML.USR u ON u.PVID = i.ADMINISTEREDBYPVID
LEFT JOIN ML.DOCUMENT sd ON sd.SDID = i.SDID
LEFT JOIN ML.LOCREG sl  ON sl.LOCID = sd.LOCOFCARE
LEFT JOIN ML.USR su     ON su.PVID = i.SIGNEDBYPVID
WHERE NVL(i.INACTIVE, 'N') IN ('N', '0')
  AND NVL(i.FILEDINERROR, 'N') <> 'Y'
ORDER BY pat.ehr_mrn, i.ADMINISTEREDDATE;
