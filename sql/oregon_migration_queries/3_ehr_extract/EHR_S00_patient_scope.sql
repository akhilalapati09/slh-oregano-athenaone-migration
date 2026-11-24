/* EHR_S00_patient_scope.sql - SEGMENT 00: PATIENT SCOPE (who we extract clinical data for).                         READ-ONLY.
   athena target : none directly - every clinical file matches the patient on Record Number Category 1 = Legacy Patient ID and
                   Client Record Number 1 = PM PatientId (same key as Demographicsmatch / Clientrecordnumber), plus name/DOB.
   Source        : ML.EXTID (ID space MIK-NEUROLOGY = PM interface, EXTERNALSPACE 1488220451000640) -> ML.PERSON.
   Rules         : P1 the EHR chart must be linked to a PM PatientId (only PM-migrated patients get clinical data). The
                      extractor only asks for PM PatientIds that the PM migration INCLUDED (xform.patient include_flag = 1,
                      see 2_pm_audit/PM_A1_facility_scope.sql), so a patient outside the PM facilities is never requested.
                   P2 a PM PatientId linked to several EHR charts: charts marked obsolete (PSTATUS O = merged duplicate)
                      are skipped when a non-obsolete chart exists (same rule as the EHR MRN in Clientrecordnumber).
                   P3 ISPATIENT = 'Y'.
                   P4 full history: no date window (README D1); src_last_signed_document shows the latest activity.
   Audit columns : home location of care and home_location_expected: Y when it is one of the shared locations the
                   practice's patients are registered at (ALL / MASS - client feedback 2026-11-24: patients are not
                   put in a location per group), N for any other location = report to the client so the patient can
                   be moved (counts per location: EHR_A7 Query B). It excludes nobody. Responsible provider, restricted chart
                   (sensitive / user-excluded - README D13), other external ID spaces on the chart (another practice's
                   PM - README D12), chart merges recorded in ML_MERGEAUDIT.
   HOW TO RUN    : SQL Developer on ONA0067, connection cpoemr. F5; enter one PM PatientId when asked for :pm_patient_id.
                   OUTPUT IS PHI - review on ONA0067 only; do not copy, screenshot or email it.
   THE pat CTE BELOW IS THE PATIENT SCOPE FOR EVERY OTHER SEGMENT FILE - keep them identical. */
WITH shared AS (  -- shared locations of care the practice's patients are registered at (abbreviated name or name)
  SELECT LOCID FROM ML.LOCREG
   WHERE UPPER(TRIM(ABBREVNAME)) IN ('ALL', 'MASS') OR UPPER(TRIM(NAME)) IN ('ALL', 'MASS')),
link AS (
  SELECT p.PID, p.PATIENTID AS ehr_mrn, TRIM(e.EXTERNALID) AS pm_patient_id, p.PSTATUS, p.ISPATIENT,
         p.LASTNAME, p.FIRSTNAME, p.MIDDLENAME, p.DATEOFBIRTH, p.SEX, p.NKDA,
         p.HOMELOCATION, p.RESPPROVID, p.SENSITIVECHART, p.USEREXCLUSIONTYPE,
         SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) OVER (PARTITION BY TRIM(e.EXTERNALID)) AS live_charts
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) = :pm_patient_id),
pat AS (SELECT * FROM link WHERE ISPATIENT = 'Y' AND (NVL(PSTATUS, 'A') <> 'O' OR live_charts = 0))
SELECT /*csv*/
  'Legacy Patient ID'                                   AS "Record Number Category 1",
  pat.pm_patient_id                             AS "Client Record Number 1",
  pat.LASTNAME                                  AS "Last Name",
  pat.FIRSTNAME                                 AS "First Name",
  pat.MIDDLENAME                                AS "Middle Name",
  TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY')        AS "DOB",
  pat.SEX                                       AS "Legal Sex",
  pat.ehr_mrn                                   AS src_ehr_mrn,
  pat.PID                                       AS src_ehr_pid,
  pat.PSTATUS                                   AS src_ehr_status,          -- A active, I inactive, X deceased, O obsolete
  pat.live_charts                               AS src_live_charts_for_pm_id,
  pat.NKDA                                      AS src_nkda,                -- no known drug allergies flag (see 03)
  hl.NAME                                       AS src_home_location,
  CASE WHEN pat.HOMELOCATION IN (SELECT LOCID FROM shared) THEN 'Y' ELSE 'N' END AS home_location_expected,
  TRIM(rp.LASTNAME || ', ' || rp.FIRSTNAME)     AS src_responsible_provider,
  CASE WHEN pat.SENSITIVECHART = 1 OR pat.USEREXCLUSIONTYPE = 1 THEN 'Y' ELSE 'N' END AS restricted_chart,
  (SELECT LISTAGG(NVL(s.DESCRIPTION, TO_CHAR(x.EXTERNALSPACE)), '; ') WITHIN GROUP (ORDER BY s.DESCRIPTION)
     FROM ML.EXTID x LEFT JOIN ML.EXTIDSPACE s ON s.EXTERNALSPACE = x.EXTERNALSPACE
    WHERE x.INTERNALID = pat.PID AND x.EXTERNALSPACE <> 1488220451000640) AS other_id_spaces,
  (SELECT COUNT(*) FROM ML.ML_MERGEAUDIT ma WHERE pat.PID IN (ma.SOURCEID, ma.DESTID)) AS chart_merges,
  TO_CHAR(DATE '1960-01-01' + d.last_us / 86400000000, 'MM/DD/YYYY') AS src_last_signed_document
FROM pat
LEFT JOIN ML.LOCREG hl ON hl.LOCID = pat.HOMELOCATION
LEFT JOIN ML.USR rp    ON rp.PVID = pat.RESPPROVID
LEFT JOIN (SELECT dd.PID, MAX(dd.CLINICALDATE) AS last_us
             FROM ML.DOCUMENT dd
            WHERE dd.STATUS = 'S' AND dd.CLINICALDATE BETWEEN 0 AND 3153600000000000
              AND dd.PID IN (SELECT PID FROM pat)
            GROUP BY dd.PID) d ON d.PID = pat.PID
ORDER BY pat.ehr_mrn;
