/* =====================================================================================================
   PM_A4_appointment_results.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)   READ ONLY.   COUNTS ONLY, NO PHI.
   What the appointment file (PM_E03) contains, for the client's approval, and the PM names the client maps.

   RUN : SSMS -> connect to the PM database -> run the whole file (F5) -> 6 grids. Same @FromDate as PM_E03 (01/19/2027, client decision 2026-11-25).
         Running it anywhere else stops at the first line with 'Wrong database ...'.
   GRIDS: R1 included / left out by reason   R2 departments   R3 providers   R4 appointment types   R5 per month   R6 checks
   SOURCE TABLES : Appointments, PatientProfile, MedLists, DoctorFacility, ApptType.   RULES: as PM_E03.
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read; never blocks live PM users

IF OBJECT_ID('dbo.Appointments') IS NULL OR OBJECT_ID('dbo.PatientProfile') IS NULL
    THROW 50001, 'Wrong database: connect to the PM database (athenaPractice, dbo.Appointments) and run again.', 1;

DECLARE @FromDate date = '2027-01-19';  -- client decision 2026-11-25: appointments from 01/19/2027

IF OBJECT_ID('tempdb..#appt') IS NOT NULL DROP TABLE #appt;
SELECT a.AppointmentsId, a.OwnerId, a.ApptStart, a.ApptTypeId, a.FacilityId,
       CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END AS provider_id,
       NULLIF(LTRIM(RTRIM(COALESCE(t.Name, a.Type))), '') AS type_name, t.Duration AS type_minutes,
       fac.ListName AS department, prv.ListName AS provider, prv.Type AS provider_kind,
       COALESCE(NULLIF(a.Duration, 0), DATEDIFF(MINUTE, a.ApptStart, a.ApptStop), t.Duration) AS minutes,
       CASE WHEN ISNULL(a.ApptKind, 0) <> 1 THEN '2 not a patient appointment (block / resource)'
            WHEN ISNULL(a.Canceled, 0) <> 0 THEN '3 canceled'
            WHEN pp.PatientProfileId IS NULL THEN '4 patient not found'
            WHEN ISNULL(st.Description, '') LIKE 'Obsolete%' OR ISNULL(pp.pstatus, 'A') = 'O' THEN '5 obsolete patient'
            WHEN NULLIF(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.Last, CHAR(13), ' '), CHAR(10), ' '), CHAR(9), ' '))), '') IS NULL
              OR NULLIF(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.First, CHAR(13), ' '), CHAR(10), ' '), CHAR(9), ' '))), '') IS NULL
              OR pp.Birthdate IS NULL THEN '6 patient without last name, first name or date of birth'
            ELSE '1 INCLUDED IN THE FILE' END AS result
  INTO #appt
  FROM dbo.Appointments a
  LEFT JOIN dbo.PatientProfile pp   ON pp.PatientProfileId  = a.OwnerId AND a.ApptKind = 1
  LEFT JOIN dbo.MedLists st         ON st.MedListsId        = pp.PatientStatusMId
  LEFT JOIN dbo.DoctorFacility fac  ON fac.DoctorFacilityId = a.FacilityId
  LEFT JOIN dbo.DoctorFacility res  ON res.DoctorFacilityId = a.ResourceId   -- Resource wins (ONA lead 12/11)
  LEFT JOIN dbo.DoctorFacility prv  ON prv.DoctorFacilityId = CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END
  LEFT JOIN dbo.ApptType t          ON t.ApptTypeId         = a.ApptTypeId
 WHERE a.ApptStart >= @FromDate;

-- R1. Included and left out.
SELECT result, COUNT(*) AS appointments FROM #appt GROUP BY result ORDER BY result;

-- R2. Departments to map.
SELECT FacilityId AS pm_id, ISNULL(department, '<blank>') AS pm_department,
       COUNT(*) AS appointments, COUNT(DISTINCT OwnerId) AS patients
  FROM #appt WHERE result LIKE '1%' GROUP BY FacilityId, department ORDER BY appointments DESC;

-- R3. Providers to map.
SELECT provider_id AS pm_id, ISNULL(provider, '<blank>') AS pm_provider,
       CASE provider_kind WHEN 1 THEN 'Doctor' WHEN 6 THEN 'Resource' WHEN 7 THEN 'Other provider'
            ELSE 'Type ' + ISNULL(CAST(provider_kind AS varchar(5)), '?') END AS pm_kind, COUNT(*) AS appointments
  FROM #appt WHERE result LIKE '1%' GROUP BY provider_id, provider, provider_kind ORDER BY appointments DESC;

-- R4. Appointment types to map.
SELECT ApptTypeId AS pm_id, ISNULL(type_name, '<no type in PM>') AS pm_appointment_type, type_minutes AS pm_default_minutes,
       MIN(minutes) AS shortest_minutes, MAX(minutes) AS longest_minutes, COUNT(*) AS appointments
  FROM #appt WHERE result LIKE '1%' GROUP BY ApptTypeId, type_name, type_minutes ORDER BY appointments DESC;

-- R5. Per month.
SELECT CONVERT(varchar(7), ApptStart, 120) AS month, COUNT(*) AS appointments
  FROM #appt WHERE result LIKE '1%' GROUP BY CONVERT(varchar(7), ApptStart, 120) ORDER BY month;

-- R6. Checks on the included appointments. Every row should be 0 or explained.
SELECT c.check_name, c.appointments FROM (
  SELECT 1 AS n, 'no appointment type (athena requires one)' AS check_name, COUNT(*) AS appointments
    FROM #appt WHERE result LIKE '1%' AND type_name IS NULL
  UNION ALL SELECT 2, 'no department', COUNT(*) FROM #appt WHERE result LIKE '1%' AND department IS NULL
  UNION ALL SELECT 3, 'no provider', COUNT(*) FROM #appt WHERE result LIKE '1%' AND provider IS NULL
  UNION ALL SELECT 4, 'no duration, or 0 or less', COUNT(*) FROM #appt WHERE result LIKE '1%' AND ISNULL(minutes, 0) <= 0
  UNION ALL SELECT 5, 'repeated: same patient, date, time and provider (rows after the first)', ISNULL(SUM(k.n - 1), 0)
    FROM (SELECT COUNT(*) AS n FROM #appt WHERE result LIKE '1%'
           GROUP BY OwnerId, ApptStart, provider_id HAVING COUNT(*) > 1) k
  UNION ALL SELECT 6, 'same patient, date and time with another provider (rows after the first)', ISNULL(SUM(k.n - 1), 0)
    FROM (SELECT COUNT(DISTINCT ISNULL(provider_id, 0)) AS n FROM #appt WHERE result LIKE '1%'
           GROUP BY OwnerId, ApptStart HAVING COUNT(DISTINCT ISNULL(provider_id, 0)) > 1) k
  UNION ALL SELECT 7, 'same provider, date and time (rows after the first: double-booked slots)', ISNULL(SUM(k.n - 1), 0)
    FROM (SELECT COUNT(*) AS n FROM #appt WHERE result LIKE '1%'
           GROUP BY provider_id, ApptStart HAVING COUNT(*) > 1) k) c
 ORDER BY c.n;

DROP TABLE #appt;
