/* =====================================================================================================
   PM_A1_facility_scope.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)   READ ONLY.   COUNTS ONLY, NO PHI.
   Which patients belong to which PM facility, and where else (other facilities) they were seen.

   RUN : SSMS -> connect to the PM database (the one PM_E01..E03 run on) -> run the whole file (F5) -> 3 result grids.
         Running it anywhere else stops at the first line with 'Wrong database ...'.
   SOURCE TABLES : PatientProfile, MedLists (patient status), DoctorFacility (facility names), Appointments,
                   PatientVisit. Same columns and joins the migration ETL reads (etl/sql/10_src_views.sql).
   RULES (identical to the migration, etl/sql/30/32/33):
     patient included      = status not 'Obsolete%' and pstatus <> 'O'
     appointment counted   = ApptKind 1 (patient appointment), not canceled, all dates
     encounter counted     = every PatientVisit row, all dates
   The EHR extractor requests ONLY PM PatientIds included here - this is the gate that keeps patients outside the
   PM facilities out of the clinical extract. EHR chart link counts: PM_A2_ehr_link.sql (migration database).
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read; never blocks live PM users

IF OBJECT_ID('dbo.PatientProfile') IS NULL OR OBJECT_ID('dbo.PatientVisit') IS NULL
   OR OBJECT_ID('dbo.Appointments') IS NULL OR OBJECT_ID('dbo.DoctorFacility') IS NULL
    THROW 50001, 'Wrong database: connect to the PM database (athenaPractice, dbo.PatientProfile) and run again.', 1;

-- P1. Patients per PM home facility (PatientProfile.FacilityId): included / excluded.
SELECT ISNULL(fac.ListName, '<no facility>')                                         AS pm_facility,
       COUNT(*)                                                                      AS pm_patients,
       SUM(CASE WHEN inc.included = 1 THEN 1 ELSE 0 END)                             AS included,
       SUM(CASE WHEN inc.included = 0 THEN 1 ELSE 0 END)                             AS excluded_obsolete
  FROM dbo.PatientProfile pp
  LEFT JOIN dbo.MedLists st        ON st.MedListsId = pp.PatientStatusMId
  LEFT JOIN dbo.DoctorFacility fac ON fac.DoctorFacilityId = pp.FacilityId
 CROSS APPLY (SELECT CASE WHEN ISNULL(st.Description, '') LIKE 'Obsolete%' OR ISNULL(pp.pstatus, 'A') = 'O'
                          THEN 0 ELSE 1 END AS included) inc
 GROUP BY ISNULL(fac.ListName, '<no facility>')
 ORDER BY pm_patients DESC;

-- P2. Cross-facility visits: included patients seen (appointments + encounters, all dates) at a facility other than
--     their home facility. Large 'different' counts at a facility = check that facility's EHR location is on the
--     location allowlist (EHR_A2).
WITH pat AS (
  SELECT pp.PatientProfileId, pp.FacilityId AS home_facility_id
    FROM dbo.PatientProfile pp
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
   WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'),
visits AS (
  SELECT a.OwnerId AS PatientProfileId, a.FacilityId AS visit_facility_id, 'appointment' AS kind
    FROM dbo.Appointments a
   WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0
  UNION ALL
  SELECT v.PatientProfileId, v.FacilityId, 'encounter' FROM dbo.PatientVisit v)
SELECT ISNULL(hf.ListName, '<no facility>')                                          AS home_facility,
       ISNULL(vf.ListName, '<no facility>')                                          AS visit_facility,
       CASE WHEN ISNULL(p.home_facility_id, -1) = ISNULL(v.visit_facility_id, -1)
            THEN 'same' ELSE 'different' END                                         AS home_vs_visit,
       SUM(CASE WHEN v.kind = 'appointment' THEN 1 ELSE 0 END)                       AS appointments,
       SUM(CASE WHEN v.kind = 'encounter' THEN 1 ELSE 0 END)                         AS encounters,
       COUNT(DISTINCT v.PatientProfileId)                                            AS patients
  FROM visits v
  JOIN pat p ON p.PatientProfileId = v.PatientProfileId
  LEFT JOIN dbo.DoctorFacility hf ON hf.DoctorFacilityId = p.home_facility_id
  LEFT JOIN dbo.DoctorFacility vf ON vf.DoctorFacilityId = v.visit_facility_id
 GROUP BY ISNULL(hf.ListName, '<no facility>'), ISNULL(vf.ListName, '<no facility>'),
          CASE WHEN ISNULL(p.home_facility_id, -1) = ISNULL(v.visit_facility_id, -1) THEN 'same' ELSE 'different' END
 ORDER BY patients DESC;

-- P3. Every PM facility in use by included patients (home, appointment, encounter) - the list the client maps EHR
--     locations onto (EHR_A2).
WITH pat AS (
  SELECT pp.PatientProfileId, pp.FacilityId
    FROM dbo.PatientProfile pp
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
   WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'),
f AS (
  SELECT p.FacilityId AS facility_id, 'patient home' AS used_as FROM pat p
  UNION ALL
  SELECT a.FacilityId, 'appointment' FROM dbo.Appointments a JOIN pat p ON p.PatientProfileId = a.OwnerId
   WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0
  UNION ALL
  SELECT v.FacilityId, 'encounter' FROM dbo.PatientVisit v JOIN pat p ON p.PatientProfileId = v.PatientProfileId)
SELECT ISNULL(fac.ListName, '<no facility>')                                         AS pm_facility,
       SUM(CASE WHEN f.used_as = 'patient home' THEN 1 ELSE 0 END)                   AS home_patients,
       SUM(CASE WHEN f.used_as = 'appointment' THEN 1 ELSE 0 END)                    AS appointments,
       SUM(CASE WHEN f.used_as = 'encounter' THEN 1 ELSE 0 END)                      AS encounters
  FROM f
  LEFT JOIN dbo.DoctorFacility fac ON fac.DoctorFacilityId = f.facility_id
 GROUP BY ISNULL(fac.ListName, '<no facility>')
 ORDER BY home_patients DESC, appointments DESC;
