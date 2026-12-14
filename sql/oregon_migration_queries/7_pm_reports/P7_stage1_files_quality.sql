-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts only - no patient data. Each statement is one report: P7A..P7I (file name prefix + letter).
-- P7 (user 12/11): deeper quality sweep of the three Stage 1 files on LIVE PM before they are generated again.
-- "In the file" = the PM_E01 patients: not obsolete, last + first name + DOB, registered on or before 11/30/2026.
-- Appointments: the PM_E03 window, patient appointments from 01/19/2027, not canceled.
-- P7A: appointments in the file window by PM status (ApptStatusMId).
WITH ap AS (
  SELECT a.ApptStatusMId
    FROM dbo.Appointments a
    JOIN dbo.PatientProfile pp ON pp.PatientProfileId = a.OwnerId
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
   WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2027-01-19'
     AND ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
     AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
     AND pp.Birthdate IS NOT NULL AND pp.Created < '2026-12-01')
SELECT ISNULL(sm.Description, '(blank)') AS appt_status, COUNT(*) AS appointments
  FROM ap
  LEFT JOIN dbo.MedLists sm ON sm.MedListsId = ap.ApptStatusMId
 GROUP BY sm.Description
 ORDER BY appointments DESC;
-- P7B: 'Rescheduled' bookings (not canceled, any date from 12/01/2026): is there a newer live booking for the same patient
-- (created on or after the day the rescheduled row was last changed), of the same type, and is the old row in the window?
WITH r AS (
  SELECT a.AppointmentsId, a.OwnerId, a.ApptTypeId, a.ApptStart, a.LastModified
    FROM dbo.Appointments a
    JOIN dbo.MedLists sm ON sm.MedListsId = a.ApptStatusMId
   WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01' AND sm.Description = 'Rescheduled'),
f AS (
  SELECT CASE WHEN r.ApptStart >= '2027-01-19' THEN 'in the file window' ELSE 'before 01/19/2027' END AS old_row,
         CASE WHEN EXISTS (SELECT 1 FROM dbo.Appointments n
                             LEFT JOIN dbo.MedLists nm ON nm.MedListsId = n.ApptStatusMId
                            WHERE n.OwnerId = r.OwnerId AND n.AppointmentsId <> r.AppointmentsId AND n.ApptKind = 1
                              AND ISNULL(n.Canceled, 0) = 0 AND ISNULL(nm.Description, '') <> 'Rescheduled'
                              AND n.Created >= DATEADD(day, -1, CAST(r.LastModified AS date))) THEN 'yes' ELSE 'no' END
           AS newer_booking,
         CASE WHEN EXISTS (SELECT 1 FROM dbo.Appointments n
                            WHERE n.OwnerId = r.OwnerId AND n.AppointmentsId <> r.AppointmentsId AND n.ApptKind = 1
                              AND ISNULL(n.Canceled, 0) = 0 AND n.ApptTypeId = r.ApptTypeId
                              AND n.Created >= DATEADD(day, -1, CAST(r.LastModified AS date))) THEN 'yes' ELSE 'no' END
           AS newer_same_type
    FROM r)
SELECT old_row, newer_booking, newer_same_type, COUNT(*) AS appointments
  FROM f
 GROUP BY old_row, newer_booking, newer_same_type
 ORDER BY old_row, newer_booking, newer_same_type;
-- P7C: file-window appointments with no appointment type, by calendar (rule now in PM_E03) - for a default per calendar.
SELECT ISNULL(cal.ListName, '(none)') AS calendar, ISNULL(NULLIF(LTRIM(RTRIM(a.Type)), ''), '(blank)') AS free_text_type,
       COUNT(*) AS appointments
  FROM dbo.Appointments a
  LEFT JOIN dbo.ApptType t ON t.ApptTypeId = a.ApptTypeId
  LEFT JOIN dbo.DoctorFacility res ON res.DoctorFacilityId = a.ResourceId
  LEFT JOIN dbo.DoctorFacility cal
         ON cal.DoctorFacilityId = CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2027-01-19' AND t.ApptTypeId IS NULL
 GROUP BY cal.ListName, a.Type
 ORDER BY appointments DESC;
-- P7D: EmrApptStart minus ApptStart, in minutes, with counts - one fixed value = a time-zone offset, not a data problem.
SELECT DATEDIFF(MINUTE, a.ApptStart, a.EmrApptStart) AS emr_minus_pm_minutes, COUNT(*) AS appointments
  FROM dbo.Appointments a
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2026-12-01'
 GROUP BY DATEDIFF(MINUTE, a.ApptStart, a.EmrApptStart)
 ORDER BY appointments DESC;
-- P7E: file-window appointments left out because of the patient, by reason (first reason that applies), plus deceased
-- patients who still have a booking.
WITH f AS (
  SELECT CASE WHEN pp.PatientProfileId IS NULL THEN '1 patient not found'
              WHEN ISNULL(st.Description, '') LIKE 'Obsolete%' OR ISNULL(pp.pstatus, 'A') = 'O' THEN '2 obsolete patient'
              WHEN NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NULL OR NULLIF(LTRIM(RTRIM(pp.First)), '') IS NULL
                OR pp.Birthdate IS NULL THEN '3 no last name, first name or DOB'
              WHEN pp.Created >= '2026-12-01' THEN '4 patient registered after 11/30/2026'
              WHEN pp.DeathDate IS NOT NULL THEN '5 IN THE FILE but the patient is deceased'
              ELSE '0 in the file' END AS result
    FROM dbo.Appointments a
    LEFT JOIN dbo.PatientProfile pp ON pp.PatientProfileId = a.OwnerId
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
   WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2027-01-19')
SELECT result, COUNT(*) AS appointments FROM f GROUP BY result ORDER BY result;
-- P7F: every policy of the file's patients, by what PM_E02 does with it: kind (Primary / Secondary / Mental / Dental /
-- order 3+ / no order), inactive, card terminated before today.
WITH pol AS (
  SELECT CASE WHEN pt.Description LIKE '%Mental%' THEN 'Mental' WHEN pt.Description LIKE '%Dental%' THEN 'Dental'
              WHEN pi.OrderForClaims = 1 THEN 'Primary' WHEN pi.OrderForClaims = 2 THEN 'Secondary'
              WHEN pi.OrderForClaims >= 3 THEN 'order 3+ (left out)' ELSE 'no order (left out)' END AS kind,
         CASE WHEN ISNULL(pi.Inactive, 0) <> 0 THEN 'inactive (left out)'
              WHEN pi.InsCardTerminationDate < CAST(GETDATE() AS date) THEN 'terminated (left out)'
              ELSE 'active' END AS state
    FROM dbo.PatientInsurance pi
    JOIN dbo.PatientProfile pp ON pp.PatientProfileId = pi.PatientProfileId
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
    LEFT JOIN dbo.MedLists pt ON pt.MedListsId = pi.InsurancePolicyTypesMId
   WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
     AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
     AND pp.Birthdate IS NOT NULL AND pp.Created < '2026-12-01')
SELECT kind, state, COUNT(*) AS policies FROM pol GROUP BY kind, state ORDER BY kind, state;
-- P7G: active policies of the file's patients - patients with more than one active policy of the same kind (PM_E02 keeps
-- only the latest modified), and whether the kept and dropped policies are with different carriers.
WITH pol AS (
  SELECT pi.PatientProfileId AS owner, pi.InsuranceCarriersId AS carrier,
         CASE WHEN pt.Description LIKE '%Mental%' THEN 'Mental' WHEN pt.Description LIKE '%Dental%' THEN 'Dental'
              WHEN pi.OrderForClaims = 1 THEN 'Primary' WHEN pi.OrderForClaims = 2 THEN 'Secondary' END AS kind
    FROM dbo.PatientInsurance pi
    JOIN dbo.PatientProfile pp ON pp.PatientProfileId = pi.PatientProfileId
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
    LEFT JOIN dbo.MedLists pt ON pt.MedListsId = pi.InsurancePolicyTypesMId
   WHERE ISNULL(pi.Inactive, 0) = 0
     AND (pi.InsCardTerminationDate IS NULL OR pi.InsCardTerminationDate >= CAST(GETDATE() AS date))
     AND ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
     AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
     AND pp.Birthdate IS NOT NULL AND pp.Created < '2026-12-01'),
g AS (
  SELECT kind, owner, COUNT(*) AS n, COUNT(DISTINCT carrier) AS carriers FROM pol WHERE kind IS NOT NULL GROUP BY kind, owner)
SELECT kind, CASE WHEN n = 1 THEN '1 policy' ELSE 'more than 1 (extra dropped)' END AS policies_of_this_kind,
       CASE WHEN n = 1 THEN '-' WHEN carriers = 1 THEN 'same carrier' ELSE 'different carriers' END AS carriers,
       COUNT(*) AS patients, SUM(n) AS policies
  FROM g
 GROUP BY kind, CASE WHEN n = 1 THEN '1 policy' ELSE 'more than 1 (extra dropped)' END,
          CASE WHEN n = 1 THEN '-' WHEN carriers = 1 THEN 'same carrier' ELSE 'different carriers' END
 ORDER BY kind, policies_of_this_kind, carriers;
-- P7H: the policies PM_E02 sends - one row per measure: missing payer id / carrier street / member id / issue date,
-- issue date in the future, an expiry date set, holder not self without a holder name, relationship values.
WITH pol AS (
  SELECT pi.*, ROW_NUMBER() OVER (PARTITION BY pi.PatientProfileId, k.kind
                                  ORDER BY pi.LastModified DESC, pi.PatientInsuranceId DESC) AS rn, k.kind
    FROM dbo.PatientInsurance pi
    LEFT JOIN dbo.MedLists pt ON pt.MedListsId = pi.InsurancePolicyTypesMId
   CROSS APPLY (SELECT CASE WHEN pt.Description LIKE '%Mental%' THEN 'Mental' WHEN pt.Description LIKE '%Dental%' THEN 'Dental'
                            WHEN pi.OrderForClaims = 1 THEN 'Primary' WHEN pi.OrderForClaims = 2 THEN 'Secondary' END AS kind) k
   WHERE ISNULL(pi.Inactive, 0) = 0
     AND (pi.InsCardTerminationDate IS NULL OR pi.InsCardTerminationDate >= CAST(GETDATE() AS date)) AND k.kind IS NOT NULL),
f AS (
  SELECT CASE WHEN NULLIF(LTRIM(RTRIM(ic.ECSPayorId)), '') IS NULL THEN 1 ELSE 0 END AS no_payer,
         CASE WHEN NULLIF(LTRIM(RTRIM(ic.Address1)), '') IS NULL THEN 1 ELSE 0 END AS no_street,
         CASE WHEN NULLIF(LTRIM(RTRIM(pol.InsuredId)), '') IS NULL THEN 1 ELSE 0 END AS no_member,
         CASE WHEN pol.InsCardEffectiveDate IS NULL THEN 1 ELSE 0 END AS no_issue,
         CASE WHEN pol.InsCardEffectiveDate > CAST(GETDATE() AS date) THEN 1 ELSE 0 END AS future_issue,
         CASE WHEN pol.InsCardTerminationDate IS NOT NULL THEN 1 ELSE 0 END AS has_expiry,
         CASE WHEN ISNULL(pol.InsuredSameAsPatient, 0) = 0 AND ISNULL(ri.Description, '') NOT LIKE 'Self%'
               AND NULLIF(LTRIM(RTRIM(COALESCE(gh.Last, pol.Last))), '') IS NULL THEN 1 ELSE 0 END AS holder_no_name,
         CASE WHEN ISNULL(pol.InsuredSameAsPatient, 0) = 0 AND ri.Description IS NULL THEN 1 ELSE 0 END AS rel_blank
    FROM pol
    JOIN dbo.PatientProfile pp ON pp.PatientProfileId = pol.PatientProfileId
    JOIN dbo.InsuranceCarriers ic ON ic.InsuranceCarriersId = pol.InsuranceCarriersId
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
    LEFT JOIN dbo.MedLists ri ON ri.MedListsId = pol.PatRelToInsuredMId
    LEFT JOIN dbo.Guarantor gh ON gh.GuarantorId = pp.GuarantorId AND ISNULL(pol.InsuredSameAsGuarantor, 0) <> 0
   WHERE pol.rn = 1 AND ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
     AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
     AND pp.Birthdate IS NOT NULL AND pp.Created < '2026-12-01')
SELECT m.measure, SUM(m.hit) AS policies
  FROM f
 CROSS APPLY (VALUES ('01 policies sent', 1), ('02 carrier has no payer id', f.no_payer), ('03 carrier has no street', f.no_street),
                     ('04 no member id', f.no_member), ('05 no issue date', f.no_issue), ('06 issue date in the future', f.future_issue),
                     ('07 expiry date set (future)', f.has_expiry), ('08 holder not self and no holder name', f.holder_no_name),
                     ('09 not self and relationship blank (sent as Unknown)', f.rel_blank)) m(measure, hit)
 GROUP BY m.measure
 ORDER BY m.measure;
-- P7I: demographics - one row per measure for the file's patients: guarantor, deceased, deceased with a future booking,
-- minors without a guardian, emergency contact, SSN, address parts, e-mail.
WITH p AS (
  SELECT pp.PatientProfileId AS id, pp.GuarantorId, pp.PatientSameAsGuarantor, pp.DeathDate, pp.Birthdate, pp.SSN,
         pp.City, pp.State, pp.Zip, pp.Address1, pp.EMailAddress
    FROM dbo.PatientProfile pp
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
   WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
     AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
     AND pp.Birthdate IS NOT NULL AND pp.Created < '2026-12-01'),
f AS (
  SELECT CASE WHEN p.GuarantorId IS NULL THEN 1 ELSE 0 END AS no_guarantor,
         CASE WHEN ISNULL(p.PatientSameAsGuarantor, 0) <> 0 THEN 1 ELSE 0 END AS self_guarantor,
         CASE WHEN p.DeathDate IS NOT NULL THEN 1 ELSE 0 END AS deceased,
         CASE WHEN p.DeathDate IS NOT NULL AND EXISTS (SELECT 1 FROM dbo.Appointments a WHERE a.OwnerId = p.id AND a.ApptKind = 1
                                                        AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= '2027-01-19')
              THEN 1 ELSE 0 END AS deceased_booked,
         CASE WHEN p.Birthdate > DATEADD(year, -18, '2026-11-30') THEN 1 ELSE 0 END AS minor,
         CASE WHEN p.Birthdate > DATEADD(year, -18, '2026-11-30')
               AND NOT EXISTS (SELECT 1 FROM dbo.PatientRelationship r WHERE r.PatientProfileId = p.id AND r.Type = 5
                                  AND r.IsGuardian = 'Y') THEN 1 ELSE 0 END AS minor_no_guardian,
         CASE WHEN EXISTS (SELECT 1 FROM dbo.PatientRelationship r WHERE r.PatientProfileId = p.id AND r.Type = 5
                              AND r.IsEmergencyContact = 'Y') THEN 1 ELSE 0 END AS has_emergency,
         CASE WHEN p.Birthdate > '2026-11-30' OR p.Birthdate < '1900-01-01' THEN 1 ELSE 0 END AS odd_birth,
         CASE WHEN LEN(REPLACE(REPLACE(p.SSN, '-', ''), ' ', '')) = 9 AND REPLACE(REPLACE(p.SSN, '-', ''), ' ', '') NOT LIKE '%[^0-9]%'
               AND REPLACE(REPLACE(p.SSN, '-', ''), ' ', '') NOT IN ('000000000', '999999999', '123456789') THEN 1 ELSE 0 END
           AS ssn_ok,
         CASE WHEN NULLIF(LTRIM(RTRIM(p.Address1)), '') IS NULL THEN 1 ELSE 0 END AS no_street,
         CASE WHEN NULLIF(LTRIM(RTRIM(p.City)), '') IS NULL THEN 1 ELSE 0 END AS no_city,
         CASE WHEN LEN(LTRIM(RTRIM(ISNULL(p.State, '')))) <> 2 THEN 1 ELSE 0 END AS bad_state,
         CASE WHEN LEN(REPLACE(REPLACE(ISNULL(p.Zip, ''), '-', ''), ' ', '')) NOT IN (5, 9) THEN 1 ELSE 0 END AS bad_zip,
         CASE WHEN NULLIF(LTRIM(RTRIM(p.EMailAddress)), '') IS NOT NULL THEN 1 ELSE 0 END AS has_mail,
         CASE WHEN NULLIF(LTRIM(RTRIM(p.EMailAddress)), '') IS NOT NULL AND p.EMailAddress NOT LIKE '%_@_%._%' THEN 1 ELSE 0 END
           AS bad_mail
    FROM p)
SELECT m.measure, SUM(m.hit) AS patients
  FROM f
 CROSS APPLY (VALUES ('01 patients in the file', 1), ('02 no guarantor', f.no_guarantor), ('03 patient is own guarantor', f.self_guarantor),
                     ('04 deceased', f.deceased), ('05 deceased with a booking from 01/19/2027', f.deceased_booked),
                     ('06 minor (under 18 on 11/30/2026)', f.minor), ('07 minor without a guardian', f.minor_no_guardian),
                     ('08 has an emergency contact', f.has_emergency), ('09 birth date after 11/30/2026 or before 1900', f.odd_birth),
                     ('10 valid SSN', f.ssn_ok), ('11 no street', f.no_street), ('12 no city', f.no_city),
                     ('13 state not 2 letters', f.bad_state), ('14 zip not 5 or 9 digits', f.bad_zip),
                     ('15 e-mail filled', f.has_mail), ('16 e-mail malformed', f.bad_mail)) m(measure, hit)
 GROUP BY m.measure
 ORDER BY m.measure;
