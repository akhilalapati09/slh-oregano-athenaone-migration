-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts and names only - no patient data. Each statement is one report: P5A, P5B, P5C, P5D (file name prefix + A..D).
-- P5 (ONA lead 12/11): linked VFT/OCT appointments landed on a doctor's calendar instead of the VFT OCT resource calendar,
-- and infusions on providers' calendars instead of the infusion chairs. PM_E03 / the ETL take the calendar from
-- COALESCE(Appointments.DoctorId, Appointments.ResourceId): the doctor wins when both are set and the resource is lost.
-- Scope: patient appointments (ApptKind 1), not canceled, on or after 12/01/2026 (after the 11/30/2026 cutoff).
-- P5A: the columns of the Appointments table (names and types only) - to find how linked appointments are stored.
SELECT c.column_id, c.name AS column_name, ty.name AS data_type, c.max_length
  FROM sys.columns c
  JOIN sys.types ty ON ty.user_type_id = c.user_type_id
 WHERE c.object_id = OBJECT_ID('dbo.Appointments')
 ORDER BY c.column_id;
-- P5B: future appointments by which calendar fields are filled, and what the current rule picks.
SELECT CASE WHEN a.DoctorId IS NOT NULL AND a.ResourceId IS NOT NULL THEN 'doctor + resource'
            WHEN a.DoctorId IS NOT NULL THEN 'doctor only'
            WHEN a.ResourceId IS NOT NULL THEN 'resource only'
            ELSE 'neither' END AS calendar_fields,
       CASE WHEN a.DoctorId IS NOT NULL AND a.ResourceId IS NOT NULL AND a.DoctorId = a.ResourceId THEN 'same id'
            WHEN a.DoctorId IS NOT NULL AND a.ResourceId IS NOT NULL THEN 'different ids' ELSE '-' END AS ids,
       COUNT(*) AS appointments
  FROM dbo.Appointments a
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY CASE WHEN a.DoctorId IS NOT NULL AND a.ResourceId IS NOT NULL THEN 'doctor + resource'
               WHEN a.DoctorId IS NOT NULL THEN 'doctor only'
               WHEN a.ResourceId IS NOT NULL THEN 'resource only'
               ELSE 'neither' END,
          CASE WHEN a.DoctorId IS NOT NULL AND a.ResourceId IS NOT NULL AND a.DoctorId = a.ResourceId THEN 'same id'
               WHEN a.DoctorId IS NOT NULL AND a.ResourceId IS NOT NULL THEN 'different ids' ELSE '-' END
 ORDER BY appointments DESC;
-- P5C: future appointments that have a resource: the resource (name, PM type) and the department, with counts. Resource
-- names are calendars (machines, chairs, rooms) - the list athena needs a resource / department crosswalk for.
SELECT res.ListName AS resource_name,
       CASE res.Type WHEN 1 THEN 'Doctor' WHEN 2 THEN 'Facility' WHEN 6 THEN 'Resource' WHEN 7 THEN 'Other provider'
                     ELSE 'Type ' + CAST(res.Type AS varchar(5)) END AS resource_type,
       fac.ListName AS department,
       SUM(CASE WHEN a.DoctorId IS NOT NULL AND a.DoctorId <> a.ResourceId THEN 1 ELSE 0 END) AS with_a_doctor,
       COUNT(*) AS appointments, MIN(CAST(a.ApptStart AS date)) AS first_date, MAX(CAST(a.ApptStart AS date)) AS last_date
  FROM dbo.Appointments a
  JOIN dbo.DoctorFacility res ON res.DoctorFacilityId = a.ResourceId
  LEFT JOIN dbo.DoctorFacility fac ON fac.DoctorFacilityId = a.FacilityId
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY res.ListName, res.Type, fac.ListName
 ORDER BY appointments DESC;
-- P5D: future appointments whose type looks like VFT / OCT / infusion: type, department, where the current rule sends them
-- (doctor or resource calendar) and the resource that would be right, with counts.
SELECT COALESCE(t.Name, a.Type) AS appt_type, fac.ListName AS department,
       CASE WHEN a.DoctorId IS NOT NULL THEN 'doctor calendar' WHEN a.ResourceId IS NOT NULL THEN 'resource calendar'
            ELSE 'none' END AS current_rule_sends_to,
       res.ListName AS resource_name, COUNT(*) AS appointments
  FROM dbo.Appointments a
  LEFT JOIN dbo.ApptType t ON t.ApptTypeId = a.ApptTypeId
  LEFT JOIN dbo.DoctorFacility fac ON fac.DoctorFacilityId = a.FacilityId
  LEFT JOIN dbo.DoctorFacility res ON res.DoctorFacilityId = a.ResourceId
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
   AND (COALESCE(t.Name, a.Type) LIKE '%VFT%' OR COALESCE(t.Name, a.Type) LIKE '%OCT%'
        OR COALESCE(t.Name, a.Type) LIKE '%visual field%' OR COALESCE(t.Name, a.Type) LIKE '%infus%'
        OR res.ListName LIKE '%VFT%' OR res.ListName LIKE '%OCT%' OR res.ListName LIKE '%infus%'
        OR res.ListName LIKE '%chair%')
 GROUP BY COALESCE(t.Name, a.Type), fac.ListName,
          CASE WHEN a.DoctorId IS NOT NULL THEN 'doctor calendar' WHEN a.ResourceId IS NOT NULL THEN 'resource calendar'
               ELSE 'none' END,
          res.ListName
 ORDER BY appointments DESC;
