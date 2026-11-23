/* =====================================================================================================
   PM_E03_appointments_future.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)  ->  athenaOne "Appointment"
   Output: 30 columns, header names/order exactly as 'Headers - Appointment'.   READ ONLY.   CONTAINS PHI.
   Scope : FUTURE patient appointments (ApptKind = 1), not canceled, starting today or later.

   RUN : SSMS -> PM database -> run -> "Save Results As..." -> appointments.csv   (see 01 for SSMS CSV options)
   ROWS: always the full set. Limit what you SEE with the app's row cap; 'Run as extract' returns all.

   SOURCE TABLES : Appointments (a)  [ApptKind 1 = patient appt, OwnerId = PatientProfileId - per data dictionary and
                   vendor view vPatientAppointments], PatientProfile, DoctorFacility (FacilityId = department,
                   DoctorId / ResourceId = provider), ApptType.
   CROSSWALKS    : Department, Provider Name and Appointment Type are emitted as PM names (DoctorFacility.ListName,
                   ApptType.Name). athena only accepts ITS names/IDs -> map with PM_E00_profile.sql P6 output.
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;

DECLARE @RecordCategory varchar(50) = 'Legacy Patient ID';                    -- must match PM_E01_demographicsmatch.sql
DECLARE @FromDate       date        = CAST(GETDATE() AS date);  -- "future" = on/after this date

SELECT
  CAST(NULL AS varchar(12))                                              AS [Patient ID],
  LEFT(LTRIM(RTRIM(pp.Last)), 60)                                        AS [Last Name],
  LEFT(LTRIM(RTRIM(pp.First)), 35)                                       AS [First Name],
  LEFT(LTRIM(RTRIM(pp.Middle)), 25)                                      AS [Middle Name],
  CASE WHEN pp.Sex IN ('M', 'F', 'U') THEN pp.Sex END                    AS [Legal Sex],
  CONVERT(varchar(10), pp.Birthdate, 101)                                AS [DOB],
  CASE WHEN LEN(s.d) = 9 AND s.d NOT LIKE '%[^0-9]%'
        AND s.d NOT IN ('000000000', '999999999', '123456789') THEN s.d END AS [SSN],
  LEFT(LTRIM(RTRIM(pp.Address1)), 60)                                    AS [Address],
  LEFT(LTRIM(RTRIM(pp.Address2)), 60)                                    AS [Address Line 2],
  LEFT(LTRIM(RTRIM(pp.City)), 30)                                        AS [City],
  LTRIM(RTRIM(pp.State))                                                 AS [State or Province],
  LTRIM(RTRIM(pp.Zip))                                                   AS [Zip Code],
  LTRIM(RTRIM(pp.Country))                                               AS [Country],
  ph.home                                                                AS [Home Phone],
  ph.work                                                                AS [Work Phone],
  ph.mobile                                                              AS [Mobile Phone],
  fac.ListName                                                           AS [Department],        -- crosswalk
  prv.ListName                                                           AS [Provider Name],     -- crosswalk
  COALESCE(t.Name, a.Type)                                               AS [Appointment Type],  -- crosswalk
  CONVERT(varchar(10), a.ApptStart, 101)                                 AS [Appointment Date],
  CONVERT(varchar(5), a.ApptStart, 108)                                  AS [Start Time],        -- HH24:MI
  COALESCE(NULLIF(a.Duration, 0), DATEDIFF(MINUTE, a.ApptStart, a.ApptStop), t.Duration) AS [Duration],
  CAST(NULL AS varchar(1))                                               AS [Slot Length],
  LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(CAST(a.Notes AS varchar(max)),
       CHAR(13), ' '), CHAR(10), ' '), CHAR(9), ' '))), 4000)            AS [Notes],
  CAST(NULL AS varchar(1))                                               AS [Appointment Cancel Reason],
  @RecordCategory                                                        AS [Record Number Category],
  pp.PatientId                                                           AS [Client Record Number],
  CAST(NULL AS varchar(1))                                               AS [Appointment Record Number Category 1],
  CAST(NULL AS varchar(1))                                               AS [Appointment Record Number 1],
  'N'                                                                    AS [Show Notes on Schedule]
FROM dbo.Appointments a
JOIN dbo.PatientProfile pp        ON pp.PatientProfileId = a.OwnerId
LEFT JOIN dbo.MedLists st         ON st.MedListsId       = pp.PatientStatusMId
LEFT JOIN dbo.DoctorFacility fac  ON fac.DoctorFacilityId = a.FacilityId
LEFT JOIN dbo.DoctorFacility prv  ON prv.DoctorFacilityId = COALESCE(a.DoctorId, a.ResourceId)
LEFT JOIN dbo.ApptType t          ON t.ApptTypeId        = a.ApptTypeId
CROSS APPLY (SELECT REPLACE(REPLACE(pp.SSN, '-', ''), ' ', '') AS d) s
OUTER APPLY (SELECT MAX(CASE WHEN v.t LIKE 'Home%' THEN c.d END) AS home,
                    MAX(CASE WHEN v.t LIKE 'Work%' OR v.t LIKE 'Business%' OR v.t LIKE 'Office%' THEN c.d END) AS work,
                    MAX(CASE WHEN v.t LIKE 'Cell%' OR v.t LIKE 'Mobile%' THEN c.d END) AS mobile
               FROM (VALUES (pp.Phone1, pp.Phone1Type), (pp.Phone2, pp.Phone2Type), (pp.Phone3, pp.Phone3Type)) v(p, t)
              CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.p, '(', ''), ')', ''), '-', ''),
                                  ' ', ''), '.', ''), '+', '') AS r) x
              CROSS APPLY (SELECT CASE WHEN LEN(x.r) = 11 AND LEFT(x.r, 1) = '1' THEN SUBSTRING(x.r, 2, 10) ELSE x.r END AS r) b
              CROSS APPLY (SELECT CASE WHEN LEN(b.r) IN (7, 10) AND b.r NOT LIKE '%[^0-9]%' THEN b.r END AS d) c) ph
WHERE a.ApptKind = 1
  AND ISNULL(a.Canceled, 0) = 0
  AND a.ApptStart >= @FromDate
  AND ISNULL(st.Description, '') NOT LIKE 'Obsolete%'
  AND ISNULL(pp.pstatus, 'A') <> 'O'
ORDER BY a.ApptStart, a.AppointmentsId;
