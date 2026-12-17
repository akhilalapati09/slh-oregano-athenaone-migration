/* =====================================================================================================
   PM_D01_appointment_debug_one_patient.sql  -  PM database (SQL Server, dbo).   READ ONLY.   SHOWS ONE PATIENT'S DATA.
   Debug of the ONA lead's 12/11 appointment issues (linked VFT/OCT on a doctor's calendar; infusions on providers' calendars
   instead of infusion chairs). Run on ONA0067 in the query console / SSMS and look at the grid; do NOT save the output
   into the repo, Drive or mail.

   1. In athena, open the chart (athena MRN from ONA lead) and read its "Legacy Patient ID" (= PM PatientProfileId).
   2. Put that number in @PmPatientId below and run.
   Shows the patient's appointments from 12/01/2026 on: what PM stores (doctor, resource, department, type, every
   Appointments column) next to what our files send today (COALESCE(DoctorId, ResourceId) = doctor wins).
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;

DECLARE @PmPatientId int = 0;   -- <- the Legacy Patient ID from the athena chart

SELECT a.AppointmentsId,
       CONVERT(varchar(16), a.ApptStart, 120)                      AS appt_start,
       CONVERT(varchar(16), a.ApptStop, 120)                       AS appt_stop,
       COALESCE(t.Name, a.Type)                                    AS appt_type,
       fac.ListName                                                AS department,
       doc.ListName                                                AS pm_doctor,
       res.ListName                                                AS pm_resource,
       CASE res.Type WHEN 1 THEN 'Doctor' WHEN 6 THEN 'Resource' ELSE CAST(res.Type AS varchar(5)) END AS resource_type,
       prv.ListName                                                AS our_file_sends_calendar,   -- current rule
       a.Canceled,
       a.*                                                                                       -- every column: link fields
  FROM dbo.Appointments a
  LEFT JOIN dbo.ApptType t        ON t.ApptTypeId = a.ApptTypeId
  LEFT JOIN dbo.DoctorFacility fac ON fac.DoctorFacilityId = a.FacilityId
  LEFT JOIN dbo.DoctorFacility doc ON doc.DoctorFacilityId = a.DoctorId
  LEFT JOIN dbo.DoctorFacility res ON res.DoctorFacilityId = a.ResourceId
  LEFT JOIN dbo.DoctorFacility prv ON prv.DoctorFacilityId = COALESCE(a.DoctorId, a.ResourceId)
 WHERE a.OwnerId = @PmPatientId AND a.ApptKind = 1 AND a.ApptStart >= '2026-12-01'
 ORDER BY a.ApptStart, a.AppointmentsId;
