-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts only - no patient data. Each statement is one report: P10A, P10B (file name prefix + letter).
-- P10 (12/11): proves the new PM_E01 contact rules and the PM_E02 payer-id rule on LIVE PM before the files are run.
-- P10A: demographics file patients - emergency contact / guardian found by the new rules, and the relationship sent.
WITH p AS (
  SELECT pp.PatientProfileId AS id, pp.Birthdate
    FROM dbo.PatientProfile pp
    LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
   WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
     AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
     AND pp.Birthdate IS NOT NULL AND pp.Created < '2026-12-01'),
f AS (
  SELECT CASE WHEN p.Birthdate > DATEADD(year, -18, '2026-11-30') THEN 1 ELSE 0 END AS minor, gd.found AS guardian,
         ISNULL(ec.label, '(none)') AS ec_label
    FROM p
    OUTER APPLY (SELECT TOP 1 1 AS found FROM dbo.PatientRelationship r
                   JOIN dbo.PatientContacts pc ON pc.PatientContactsId = r.RelatedPartyId
                   LEFT JOIN dbo.MedLists gdl ON gdl.MedListsId = r.RelationshipTypeMId
                  WHERE r.PatientProfileId = p.id AND r.Type = 5
                    AND (r.IsGuardian = 'Y' OR gdl.Description LIKE '%Guardian%'
                         OR (p.Birthdate > DATEADD(year, -18, '2026-11-30')
                             AND (gdl.Description LIKE '%Parent%' OR gdl.Description LIKE '%Mother%'
                                  OR gdl.Description LIKE '%Father%')))
                    AND ISNULL(r.IsGuardian, '') <> 'N') gd
    OUTER APPLY (SELECT TOP 1 ISNULL(ecl.Description, '(blank label)') AS label FROM dbo.PatientRelationship r
                   JOIN dbo.PatientContacts pc ON pc.PatientContactsId = r.RelatedPartyId
                   LEFT JOIN dbo.MedLists ecl ON ecl.MedListsId = r.RelationshipTypeMId
                  WHERE r.PatientProfileId = p.id AND r.Type = 5 AND ISNULL(r.IsEmergencyContact, '') <> 'N'
                    AND ISNULL(ecl.Description, '') <> 'Patient'
                    AND NULLIF(LTRIM(RTRIM(CONCAT(pc.First, pc.Last))), '') IS NOT NULL
                  ORDER BY CASE WHEN r.IsEmergencyContact = 'Y' THEN 0 ELSE 1 END, r.ListOrder, r.PatientRelationshipId DESC) ec)
SELECT CASE WHEN minor = 1 THEN 'minor' ELSE 'adult' END AS patient_age, CASE WHEN guardian = 1 THEN 'yes' ELSE 'no' END AS guardian,
       ec_label AS emergency_contact_label, COUNT(*) AS patients
  FROM f
 GROUP BY minor, guardian, ec_label
 ORDER BY patient_age, guardian, patients DESC;
-- P10B: insurance file policies - which field gives the Insurance Company ID under the new rule, and policies on an
-- inactive carrier.
WITH pol AS (
  SELECT pi.PatientProfileId, pi.InsuranceCarriersId,
         ROW_NUMBER() OVER (PARTITION BY pi.PatientProfileId, k.kind ORDER BY pi.LastModified DESC, pi.PatientInsuranceId DESC) AS rn
    FROM dbo.PatientInsurance pi
    LEFT JOIN dbo.MedLists pt ON pt.MedListsId = pi.InsurancePolicyTypesMId
   CROSS APPLY (SELECT CASE WHEN pt.Description LIKE '%Mental%' THEN 'Mental' WHEN pt.Description LIKE '%Dental%' THEN 'Dental'
                            WHEN pi.OrderForClaims = 1 THEN 'Primary' WHEN pi.OrderForClaims = 2 THEN 'Secondary' END AS kind) k
   WHERE ISNULL(pi.Inactive, 0) = 0
     AND (pi.InsCardTerminationDate IS NULL OR pi.InsCardTerminationDate >= CAST(GETDATE() AS date)) AND k.kind IS NOT NULL)
SELECT CASE WHEN NULLIF(LTRIM(RTRIM(ic.ECSPayorId)), '') IS NOT NULL THEN 'ECSPayorId'
            WHEN py.Payor IS NOT NULL THEN 'PayorTable'
            WHEN NULLIF(LTRIM(RTRIM(ic.OtherPayerIdNumber)), '') IS NOT NULL THEN 'OtherPayerIdNumber'
            ELSE '(blank)' END AS payer_id_from,
       CASE WHEN ISNULL(ic.Inactive, 0) <> 0 THEN 'inactive carrier' ELSE 'active carrier' END AS carrier_state,
       COUNT(*) AS policies, COUNT(DISTINCT ic.InsuranceCarriersId) AS carriers
  FROM pol
  JOIN dbo.PatientProfile pp ON pp.PatientProfileId = pol.PatientProfileId
  JOIN dbo.InsuranceCarriers ic ON ic.InsuranceCarriersId = pol.InsuranceCarriersId
  LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
  OUTER APPLY (SELECT TOP 1 NULLIF(LTRIM(RTRIM(pt.Payor)), '') AS Payor FROM dbo.PayorTable pt
                WHERE pt.InsuranceCarriersId = ic.InsuranceCarriersId AND NULLIF(LTRIM(RTRIM(pt.Payor)), '') IS NOT NULL
                ORDER BY pt.PayorTableId) py
 WHERE pol.rn = 1 AND ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
   AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
   AND pp.Birthdate IS NOT NULL AND pp.Created < '2026-12-01'
 GROUP BY CASE WHEN NULLIF(LTRIM(RTRIM(ic.ECSPayorId)), '') IS NOT NULL THEN 'ECSPayorId'
               WHEN py.Payor IS NOT NULL THEN 'PayorTable'
               WHEN NULLIF(LTRIM(RTRIM(ic.OtherPayerIdNumber)), '') IS NOT NULL THEN 'OtherPayerIdNumber'
               ELSE '(blank)' END,
          CASE WHEN ISNULL(ic.Inactive, 0) <> 0 THEN 'inactive carrier' ELSE 'active carrier' END
 ORDER BY policies DESC;
