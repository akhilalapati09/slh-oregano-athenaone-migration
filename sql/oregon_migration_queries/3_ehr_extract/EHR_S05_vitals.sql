/* EHR_S05_vitals.sql - SEGMENT 05: VITALS.                                                                     READ-ONLY.
   athena target : Vitals import (Vitals Specifications.xlsx).
   Source        : ML.OBS (observations) -> ML.OBSHEAD (observation definitions).
   Rules         : R1 current row only: XID = 1e35 AND CHANGE NOT IN (10,11,12).
                   R2 all observations, any date (full history - README D1).
                   R3 vital mapping (vdef CTE below = the ONE place to change it; Query B lists candidates to confirm):
                        WEIGHT (lb) -> Weight, HEIGHT (in) -> Height, BMI -> BMI, PULSE RATE -> Pulse Rate,
                        BP SYSTOLIC + BP DIASTOLIC (same note + date) -> Blood Pressure 'sys/dia',
                        LOINC 8310-5 Temperature, 9279-1 Respiration Rate, 2708-6 / 59408-5 O2 Saturation,
                        8287-5 / 9843-4 Head Circumference, 8280-0 / 56115-9 Waist Circumference, 72514-3 / 38208-5 Pain Scale.
                      The metric copies (WEIGHT (KG), HEIGHT (CM)) are duplicates of the same reading -> not exported.
                   R4 Units exported as stored; athena requires units for height, weight, temperature, head / waist circ.
                   R5 non-numeric values (e.g. 'refused') -> include_flag N.
                   R6 a reading entered in a note whose type is 'Filed in Error' -> include_flag N, 'note filed in error'
                      (left out; 2026-11-27 probe: 70 vitals).
   Audit columns : src_entered_in_document / src_entered_location (the signed note the entry was made in and its
                   location of care), src_signed_by, src_db_created / src_db_updated (database timestamps).
   HOW TO RUN    : Query A: F5, enter one PM PatientId for :pm_patient_id. OUTPUT IS PHI - review on ONA0067 only.
                   Query B: lookup table only (no patient data) - safe to share; client confirms the vital list from it. */

-- Query A. Vitals for one patient.
WITH link AS (
  SELECT p.PID, p.PATIENTID AS ehr_mrn, TRIM(e.EXTERNALID) AS pm_patient_id, p.PSTATUS, p.ISPATIENT,
         p.LASTNAME, p.FIRSTNAME, p.MIDDLENAME, p.DATEOFBIRTH, p.SEX,
         SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) OVER (PARTITION BY TRIM(e.EXTERNALID)) AS live_charts
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) = :pm_patient_id),
pat AS (SELECT * FROM link WHERE ISPATIENT = 'Y' AND (NVL(PSTATUS, 'A') <> 'O' OR live_charts = 0)),
vdef AS (
  SELECT h.HDID, h.NAME, h.UNIT,
         CASE WHEN h.NAME = 'WEIGHT' THEN 'Weight' WHEN h.NAME = 'HEIGHT' THEN 'Height' WHEN h.NAME = 'BMI' THEN 'BMI'
              WHEN h.NAME = 'PULSE RATE' THEN 'Pulse Rate'
              WHEN h.NAME IN ('BP SYSTOLIC', 'BP DIASTOLIC') THEN 'Blood Pressure'
              WHEN h.LOINCCODE = '8310-5' THEN 'Temperature'
              WHEN h.LOINCCODE = '9279-1' THEN 'Respiration Rate'
              WHEN h.LOINCCODE IN ('2708-6', '59408-5') THEN 'O2 Saturation'
              WHEN h.LOINCCODE IN ('8287-5', '9843-4') THEN 'Head Circumference'
              WHEN h.LOINCCODE IN ('8280-0', '56115-9') THEN 'Waist Circumference'
              WHEN h.LOINCCODE IN ('72514-3', '38208-5') THEN 'Pain Scale' END AS vital,
         CASE h.NAME WHEN 'BP SYSTOLIC' THEN 'S' WHEN 'BP DIASTOLIC' THEN 'D' END AS bp_part
    FROM ML.OBSHEAD h
   WHERE h.NAME IN ('WEIGHT', 'HEIGHT', 'BMI', 'PULSE RATE', 'BP SYSTOLIC', 'BP DIASTOLIC')
      OR h.LOINCCODE IN ('8310-5', '9279-1', '2708-6', '59408-5', '8287-5', '9843-4', '8280-0', '56115-9',
                         '72514-3', '38208-5')),
vobs AS (  -- never 'obs': a WITH name equal to table ML.OBS reads as recursion (ORA-32039)
  SELECT o.PID, o.SDID, o.OBSDATE, o.OBSID, TRIM(o.OBSVALUE) AS val, v.vital, v.bp_part, v.UNIT, v.NAME
    FROM ML.OBS o JOIN vdef v ON v.HDID = o.HDID
   WHERE o.PID IN (SELECT PID FROM pat)
     AND o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)),
readings AS (
  SELECT PID, SDID, OBSDATE, vital, val, UNIT, NAME, OBSID FROM vobs WHERE bp_part IS NULL
  UNION ALL
  SELECT PID, SDID, OBSDATE, 'Blood Pressure',
         MAX(CASE WHEN bp_part = 'S' THEN val END) || '/' || MAX(CASE WHEN bp_part = 'D' THEN val END),
         'mmHg', 'BP SYSTOLIC + BP DIASTOLIC', MIN(OBSID)
    FROM vobs WHERE bp_part IS NOT NULL
   GROUP BY PID, SDID, OBSDATE)
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Legal Sex",
  r.vital                                                        AS "Vital Name",
  r.val                                                          AS "Value",
  r.UNIT                                                         AS "Units",
  TO_CHAR(r.OBSDATE, 'MM/DD/YYYY')                               AS "Date Recorded",
  TO_CHAR(r.OBSDATE, 'HH24:MI')                                  AS "Time Recorded",
  pat.ehr_mrn AS src_ehr_mrn, r.NAME AS src_obs_name, r.OBSID AS src_obs_id,
  ao.SDID AS src_entered_in_document, sl.NAME AS src_entered_location,
  TRIM(su.LASTNAME || ', ' || su.FIRSTNAME) AS src_signed_by,
  TO_CHAR(ao.DB_CREATE_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_created,
  TO_CHAR(ao.DB_UPDATED_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_updated,
  CASE WHEN sdt.DESCRIPTION = 'Filed in Error' THEN 'N'
       WHEN REGEXP_LIKE(r.val, '^[0-9]+(\.[0-9]+)?(/[0-9]+(\.[0-9]+)?)?$') THEN 'Y' ELSE 'N' END AS include_flag,
  CASE WHEN sdt.DESCRIPTION = 'Filed in Error' THEN 'note filed in error'
       WHEN NOT REGEXP_LIKE(r.val, '^[0-9]+(\.[0-9]+)?(/[0-9]+(\.[0-9]+)?)?$') THEN 'value not numeric / BP half missing' END
                                                                 AS exclude_reason
FROM readings r JOIN pat ON pat.PID = r.PID
JOIN ML.OBS ao ON ao.OBSID = r.OBSID
LEFT JOIN ML.DOCUMENT sd ON sd.SDID = ao.SDID
LEFT JOIN ML.DOCTYPES sdt ON sdt.DTID = sd.DOCTYPE
LEFT JOIN ML.LOCREG sl  ON sl.LOCID = sd.LOCOFCARE
LEFT JOIN ML.USR su     ON su.PVID = ao.PUBUSER
ORDER BY pat.ehr_mrn, r.OBSDATE, r.vital;

-- Query B. Candidate vital definitions in this EMR (lookup table only, no patient data) - confirm the R3 list from it.
SELECT /*csv*/ h.HDID, h.NAME, h.DESCRIPTION, h.LOINCCODE, h.UNIT, h.OBSTYPE
  FROM ML.OBSHEAD h
 WHERE REGEXP_LIKE(h.NAME || ' ' || h.DESCRIPTION,
                   'WEIGHT|HEIGHT|BMI|BP |BLOOD PRESS|PULSE|TEMP|RESP|O2|OXIM|SPO2|HEAD CIRC|WAIST|PAIN', 'i')
 ORDER BY h.NAME;
