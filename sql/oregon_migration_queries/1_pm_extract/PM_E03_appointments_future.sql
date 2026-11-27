/* =====================================================================================================
   PM_E03_appointments_future.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)  ->  athenaOne "Appointment"
   Output: 30 columns, header names/order exactly as 'Headers - Appointment'.   READ ONLY.   CONTAINS PHI.
   Scope : FUTURE patient appointments (ApptKind = 1), not canceled, starting on / after @FromDate (01/19/2027, client decision 2026-11-25).
   Result summary without patient data: ../2_pm_audit/PM_A4_appointment_results.sql.

   RUN : SSMS -> PM database -> run -> "Save Results As..." -> appointments.csv   (see 01 for SSMS CSV options)
   ROWS: always the full set. Limit what you SEE with the app's row cap; 'Run as extract' returns all.

   SOURCE TABLES : Appointments (a)  [ApptKind 1 = patient appt, OwnerId = PatientProfileId - per data dictionary and
                   vendor view vPatientAppointments], PatientProfile, DoctorFacility (FacilityId = department,
                   DoctorId / ResourceId = provider), ApptType, MedLists (patient status).
   RULES (same as the ETL that builds the file, etl/sql/32_xform_appointment.sql)
     R1 Left out: other kinds (blocks, resources), canceled, before @FromDate, obsolete patients, patients without a last
        name, first name or date of birth (athena requires them).
     R2 Department, Provider Name and Appointment Type are the PM names. The client maps them to athena's names
        (client decision 2026-11-25). A blank Appointment Type has no type in PM either: athena requires one.
     R3 Duration = the appointment's minutes, else stop - start, else the type's default.
     R4 Text: line breaks and tabs become spaces. SSN: 9 digits, placeholders blank. Phone: 7 or 10 digits. State: 2 letters.
        Zip: no dashes or spaces. Notes: first 4000 characters, not shown on the schedule.
     R5 Match key: Record Number Category 'Legacy Patient ID' + PM PatientId.
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read; never blocks live PM users

DECLARE @RecordCategory varchar(50) = 'Legacy Patient ID';                    -- must match PM_E01_demographicsmatch.sql
DECLARE @FromDate       date = '2027-01-19';  -- client decision 2026-11-25: appointments from 01/19/2027

SELECT
  CAST(NULL AS varchar(12))                                              AS [Patient ID],
  n.last_name                                                            AS [Last Name],
  n.first_name                                                           AS [First Name],
  NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.Middle, CHAR(13), ' '),
          CHAR(10), ' '), CHAR(9), ' '))), 25), '') AS [Middle Name],
  CASE WHEN pp.Sex IN ('M', 'F', 'U') THEN pp.Sex END                    AS [Legal Sex],
  CONVERT(varchar(10), pp.Birthdate, 101)                                AS [DOB],
  CASE WHEN LEN(s.d) = 9 AND s.d NOT LIKE '%[^0-9]%'
        AND s.d NOT IN ('000000000', '999999999', '123456789') THEN s.d END AS [SSN],
  NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.Address1, CHAR(13), ' '),
          CHAR(10), ' '), CHAR(9), ' '))), 60), '') AS [Address],
  NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.Address2, CHAR(13), ' '),
          CHAR(10), ' '), CHAR(9), ' '))), 60), '') AS [Address Line 2],
  NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.City, CHAR(13), ' '), CHAR(10), ' '), CHAR(9), ' '))), 30), '') AS [City],
  CASE WHEN LEN(LTRIM(RTRIM(pp.State))) = 2 THEN UPPER(LTRIM(RTRIM(pp.State))) END AS [State or Province],
  NULLIF(LEFT(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(pp.Zip, '-', ''), ' ', ''), CHAR(9), ''),
                     CHAR(13), ''), CHAR(10), ''), 10), '')
                                                                         AS [Zip Code],
  NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.Country, CHAR(13), ' '),
          CHAR(10), ' '), CHAR(9), ' '))), 50), '') AS [Country],
  ph.home                                                                AS [Home Phone],
  ph.work                                                                AS [Work Phone],
  ph.mobile                                                              AS [Mobile Phone],
  fac.ListName                                                           AS [Department],        -- PM name, client maps
  prv.ListName                                                           AS [Provider Name],     -- PM name, client maps
  COALESCE(t.Name, a.Type)                                               AS [Appointment Type],  -- PM name, client maps
  CONVERT(varchar(10), a.ApptStart, 101)                                 AS [Appointment Date],
  CONVERT(varchar(5), a.ApptStart, 108)                                  AS [Start Time],        -- HH24:MI
  COALESCE(NULLIF(a.Duration, 0), DATEDIFF(MINUTE, a.ApptStart, a.ApptStop), t.Duration) AS [Duration],
  CAST(NULL AS varchar(1))                                               AS [Slot Length],
  NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(CAST(a.Notes AS varchar(max)), CHAR(13), ' '),
          CHAR(10), ' '), CHAR(9), ' '))), 4000), '')
                                                                         AS [Notes],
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
CROSS APPLY (SELECT NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.Last, CHAR(13), ' '),
          CHAR(10), ' '), CHAR(9), ' '))), 60), '') AS last_name,
                    NULLIF(LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(pp.First, CHAR(13), ' '),
          CHAR(10), ' '), CHAR(9), ' '))), 35), '') AS first_name) n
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
  AND n.last_name IS NOT NULL AND n.first_name IS NOT NULL AND pp.Birthdate IS NOT NULL
ORDER BY a.ApptStart, a.AppointmentsId;
