/* =====================================================================================================
   PM_E05_appointments_all.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)   READ ONLY.   CONTAINS PHI.
   Review list, NOT an athena import file: every patient appointment of every year and status (past, future, canceled, no show),
   to see the providers, appointment types and statuses in use and to match Stage 3 encounter notes to visits.
   Minimum necessary: PM PatientId, date of birth and sex only - no name, SSN, address, phone or notes.

   RULES
     R1 ApptKind = 1 (patient appointment), as PM_E03. No date and no status filter: Canceled and Status are columns.
     R2 Same patients as PM_E01 / PM_E03: not obsolete, registered on or before the cutoff.
     R3 Provider as PM_E03: a PM Resource (Type 6) is the calendar, else the doctor. Both are given.
   RUN : agent run_extract (query_pack_tool extract --report PM_E05), or SSMS -> "Save Results As...".
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read; never blocks live PM users

DECLARE @CutoffDate date = '2026-11-30';   -- migration cutoff: patients registered in PM on or before this day (whole day)

SELECT
  a.AppointmentsId                                                       AS [Appointment ID],
  pp.PatientId                                                           AS [Client Record Number],
  CONVERT(varchar(10), pp.Birthdate, 101)                                AS [DOB],
  CASE WHEN pp.Sex IN ('M', 'F', 'U') THEN pp.Sex END                    AS [Legal Sex],
  CONVERT(varchar(10), a.ApptStart, 101)                                 AS [Appointment Date],
  CONVERT(varchar(5), a.ApptStart, 108)                                  AS [Start Time],        -- HH24:MI
  COALESCE(NULLIF(a.Duration, 0), DATEDIFF(MINUTE, a.ApptStart, a.ApptStop), t.Duration) AS [Duration],
  prv.ListName                                                           AS [Provider Name],     -- as PM_E03
  doc.ListName                                                           AS [Doctor],
  res.ListName                                                           AS [Resource],
  COALESCE(t.Name, a.Type)                                               AS [Appointment Type],
  fac.ListName                                                           AS [Department],
  COALESCE(NULLIF(LTRIM(RTRIM(a.Status)), ''), sm.Description)           AS [Status],
  CASE WHEN ISNULL(a.Canceled, 0) = 0 THEN 'N' ELSE 'Y' END              AS [Canceled],
  a.PatientVisitId                                                       AS [PM Visit ID]
FROM dbo.Appointments a
JOIN dbo.PatientProfile pp        ON pp.PatientProfileId = a.OwnerId
LEFT JOIN dbo.MedLists st         ON st.MedListsId       = pp.PatientStatusMId
LEFT JOIN dbo.MedLists sm         ON sm.MedListsId       = a.ApptStatusMId
LEFT JOIN dbo.DoctorFacility fac  ON fac.DoctorFacilityId = a.FacilityId
LEFT JOIN dbo.DoctorFacility res  ON res.DoctorFacilityId = a.ResourceId
LEFT JOIN dbo.DoctorFacility doc  ON doc.DoctorFacilityId = a.DoctorId
LEFT JOIN dbo.DoctorFacility prv  ON prv.DoctorFacilityId = CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END
LEFT JOIN dbo.ApptType t          ON t.ApptTypeId        = a.ApptTypeId
WHERE a.ApptKind = 1
  AND ISNULL(st.Description, '') NOT LIKE 'Obsolete%'
  AND ISNULL(pp.pstatus, 'A') <> 'O'
  AND pp.Created < DATEADD(day, 1, @CutoffDate)   -- same patients as PM_E01
ORDER BY a.ApptStart, a.AppointmentsId;
