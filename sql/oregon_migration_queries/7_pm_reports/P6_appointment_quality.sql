-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts and names only - no patient data. Each statement is one report: P6A..P6I (file name prefix + letter).
-- P6 (user 12/11, after the P5 resource-calendar bug): look for other ways a future appointment can land wrong or be
-- rejected by athena. Scope of every report: patient appointments (ApptKind 1), not canceled, on or after 12/01/2026.
-- "calendar" = the rule now in PM_E03 / the ETL: a PM Resource (DoctorFacility Type 6) wins, else DoctorId, else ResourceId.
-- P6A: status - PM appointment status (ApptStatusMId) and the Status text: a 'cancelled' / 'no show' / 'rescheduled' status
-- on a row whose Canceled flag is 0 would still be migrated as a live booking.
SELECT ISNULL(sm.Description, '(blank)') AS appt_status, ISNULL(NULLIF(LTRIM(RTRIM(a.Status)), ''), '(blank)') AS status_text,
       COUNT(*) AS appointments
  FROM dbo.Appointments a
  LEFT JOIN dbo.MedLists sm ON sm.MedListsId = a.ApptStatusMId
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY sm.Description, a.Status
 ORDER BY appointments DESC;
-- P6B: department - every FacilityId used, its PM type and inactive flag: a department that is not a PM facility, inactive,
-- or blank cannot map to an athena department.
SELECT ISNULL(fac.ListName, '(none)') AS department,
       CASE fac.Type WHEN 1 THEN 'Doctor' WHEN 2 THEN 'Facility' WHEN 5 THEN 'Company' WHEN 6 THEN 'Resource'
                     ELSE ISNULL('Type ' + CAST(fac.Type AS varchar(5)), '-') END AS pm_type,
       ISNULL(CAST(fac.Inactive AS varchar(5)), '-') AS inactive, COUNT(*) AS appointments
  FROM dbo.Appointments a
  LEFT JOIN dbo.DoctorFacility fac ON fac.DoctorFacilityId = a.FacilityId
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY fac.ListName, fac.Type, fac.Inactive
 ORDER BY appointments DESC;
-- P6C: calendar - every calendar the new rule picks, its PM type and inactive flag, with the doctor-side and resource-side
-- source: an inactive provider, a 'Facility' / 'Company' as calendar, or a blank calendar.
SELECT ISNULL(cal.ListName, '(none)') AS calendar,
       CASE cal.Type WHEN 1 THEN 'Doctor' WHEN 2 THEN 'Facility' WHEN 3 THEN 'Referring doctor' WHEN 5 THEN 'Company'
                     WHEN 6 THEN 'Resource' WHEN 7 THEN 'Other provider' ELSE ISNULL('Type ' + CAST(cal.Type AS varchar(5)), '-')
                     END AS pm_type,
       ISNULL(CAST(cal.Inactive AS varchar(5)), '-') AS inactive, COUNT(*) AS appointments,
       MIN(CAST(a.ApptStart AS date)) AS first_date, MAX(CAST(a.ApptStart AS date)) AS last_date
  FROM dbo.Appointments a
  LEFT JOIN dbo.DoctorFacility res ON res.DoctorFacilityId = a.ResourceId
  LEFT JOIN dbo.DoctorFacility cal
         ON cal.DoctorFacilityId = CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY cal.ListName, cal.Type, cal.Inactive
 ORDER BY appointments DESC;
-- P6D: appointment type and length - type name (blank = no type), whether it comes from ApptType or only the free-text Type,
-- the booked minutes against the type's default minutes.
SELECT ISNULL(NULLIF(LTRIM(RTRIM(COALESCE(t.Name, a.Type))), ''), '(no type)') AS appt_type,
       CASE WHEN a.ApptTypeId IS NULL THEN 'free text only' WHEN t.ApptTypeId IS NULL THEN 'id not in ApptType'
            ELSE 'ApptType' END AS type_source,
       MAX(t.Duration) AS type_minutes, COUNT(*) AS appointments,
       SUM(CASE WHEN ISNULL(a.Duration, 0) = 0 THEN 1 ELSE 0 END) AS zero_or_blank_minutes,
       SUM(CASE WHEN a.Duration <> DATEDIFF(MINUTE, a.ApptStart, a.ApptStop) THEN 1 ELSE 0 END) AS minutes_differ_from_start_stop,
       MIN(a.Duration) AS min_minutes, MAX(a.Duration) AS max_minutes
  FROM dbo.Appointments a
  LEFT JOIN dbo.ApptType t ON t.ApptTypeId = a.ApptTypeId
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY ISNULL(NULLIF(LTRIM(RTRIM(COALESCE(t.Name, a.Type))), ''), '(no type)'),
          CASE WHEN a.ApptTypeId IS NULL THEN 'free text only' WHEN t.ApptTypeId IS NULL THEN 'id not in ApptType'
               ELSE 'ApptType' END
 ORDER BY appointments DESC;
-- P6E: overlaps and duplicates - per calendar (new rule): bookings that overlap another booking on the same calendar, and
-- the same patient booked twice at the same start (on any calendar).
WITH b AS (
  SELECT a.AppointmentsId AS id, a.OwnerId AS owner, a.ApptStart AS s, a.ApptStop AS e,
         CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END AS cal
    FROM dbo.Appointments a
    LEFT JOIN dbo.DoctorFacility res ON res.DoctorFacilityId = a.ResourceId
   WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'),
f AS (
  SELECT b1.cal,
         CASE WHEN EXISTS (SELECT 1 FROM b b2 WHERE b2.cal = b1.cal AND b2.id <> b1.id AND b2.s < b1.e AND b1.s < b2.e)
              THEN 1 ELSE 0 END AS overlap,
         CASE WHEN EXISTS (SELECT 1 FROM b b3 WHERE b3.owner = b1.owner AND b3.id <> b1.id AND b3.s = b1.s)
              THEN 1 ELSE 0 END AS dup
    FROM b b1)
SELECT ISNULL(cal.ListName, '(none)') AS calendar, COUNT(*) AS appointments,
       SUM(f.overlap) AS overlapping_another, SUM(f.dup) AS same_patient_same_start
  FROM f
  LEFT JOIN dbo.DoctorFacility cal ON cal.DoctorFacilityId = f.cal
 GROUP BY cal.ListName
 ORDER BY appointments DESC;
-- P6F: linked bookings - ApptSetId / ApptChainId: how many bookings are in a set or chain, the set sizes, and sets whose
-- members end up on different calendars or different days (they will arrive in athena as separate appointments).
WITH b AS (
  SELECT a.AppointmentsId AS id, a.ApptSetId AS set_id, a.ApptChainId AS chain_id, CAST(a.ApptStart AS date) AS d,
         CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END AS cal
    FROM dbo.Appointments a
    LEFT JOIN dbo.DoctorFacility res ON res.DoctorFacilityId = a.ResourceId
   WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'),
s AS (
  SELECT 'set' AS link, set_id AS link_id, COUNT(*) AS members, COUNT(DISTINCT cal) AS calendars, COUNT(DISTINCT d) AS days
    FROM b WHERE set_id IS NOT NULL AND set_id <> 0 GROUP BY set_id
  UNION ALL
  SELECT 'chain', chain_id, COUNT(*), COUNT(DISTINCT cal), COUNT(DISTINCT d)
    FROM b WHERE chain_id IS NOT NULL AND chain_id <> 0 GROUP BY chain_id)
SELECT link, members, calendars, days, COUNT(*) AS groups, SUM(members) AS appointments
  FROM s
 GROUP BY link, members, calendars, days
 ORDER BY link, members, calendars, days;
-- P6G: time sanity - start hour, length buckets, bookings over midnight, and EmrApptStart differing from ApptStart.
SELECT DATEPART(HOUR, a.ApptStart) AS start_hour,
       CASE WHEN ISNULL(a.Duration, 0) = 0 THEN '0 / blank' WHEN a.Duration < 10 THEN '1-9' WHEN a.Duration <= 60 THEN '10-60'
            WHEN a.Duration <= 240 THEN '61-240' ELSE 'over 240' END AS minutes_bucket,
       SUM(CASE WHEN CAST(a.ApptStop AS date) <> CAST(a.ApptStart AS date) THEN 1 ELSE 0 END) AS crosses_midnight,
       SUM(CASE WHEN a.EmrApptStart IS NOT NULL AND a.EmrApptStart <> a.ApptStart THEN 1 ELSE 0 END) AS emr_start_differs,
       COUNT(*) AS appointments
  FROM dbo.Appointments a
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY DATEPART(HOUR, a.ApptStart),
          CASE WHEN ISNULL(a.Duration, 0) = 0 THEN '0 / blank' WHEN a.Duration < 10 THEN '1-9' WHEN a.Duration <= 60 THEN '10-60'
               WHEN a.Duration <= 240 THEN '61-240' ELSE 'over 240' END
 ORDER BY start_hour, minutes_bucket;
-- P6H: telehealth, rooms, service location, referral and visit links - fields we do not send today, with fill counts.
SELECT COUNT(*) AS appointments,
       SUM(CASE WHEN NULLIF(LTRIM(RTRIM(a.VovMeetingId)), '') IS NOT NULL OR NULLIF(LTRIM(RTRIM(a.VovPatientUrl)), '') IS NOT NULL
                THEN 1 ELSE 0 END) AS telehealth_filled,
       SUM(CASE WHEN NULLIF(LTRIM(RTRIM(a.ServiceLocation)), '') IS NOT NULL THEN 1 ELSE 0 END) AS service_location_filled,
       COUNT(DISTINCT NULLIF(LTRIM(RTRIM(a.ServiceLocation)), '')) AS service_location_values,
       SUM(CASE WHEN NULLIF(LTRIM(RTRIM(a.RoomNo)), '') IS NOT NULL THEN 1 ELSE 0 END) AS room_filled,
       SUM(CASE WHEN a.ReferralSourceMId IS NOT NULL OR a.ReferralPatientId IS NOT NULL THEN 1 ELSE 0 END) AS referral_filled,
       SUM(CASE WHEN a.PriorAuthorizationNumber IS NOT NULL AND LTRIM(RTRIM(a.PriorAuthorizationNumber)) <> '' THEN 1 ELSE 0 END)
         AS prior_auth_filled,
       SUM(CASE WHEN a.CasesId IS NOT NULL THEN 1 ELSE 0 END) AS case_filled,
       SUM(CASE WHEN a.PatientVisitId IS NOT NULL THEN 1 ELSE 0 END) AS visit_already_created,
       SUM(CASE WHEN a.CompanyId IS NOT NULL THEN 1 ELSE 0 END) AS company_filled,
       SUM(CASE WHEN a.Notes IS NOT NULL AND DATALENGTH(a.Notes) > 0 THEN 1 ELSE 0 END) AS notes_filled,
       SUM(CASE WHEN DATALENGTH(a.Notes) > 4000 THEN 1 ELSE 0 END) AS notes_over_4000
  FROM dbo.Appointments a
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01';
-- P6I: service location values (names) with counts - in case they carry the real place (infusion, hospital, telehealth).
SELECT ISNULL(NULLIF(LTRIM(RTRIM(a.ServiceLocation)), ''), '(blank)') AS service_location, COUNT(*) AS appointments
  FROM dbo.Appointments a
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY ISNULL(NULLIF(LTRIM(RTRIM(a.ServiceLocation)), ''), '(blank)')
 ORDER BY appointments DESC;
