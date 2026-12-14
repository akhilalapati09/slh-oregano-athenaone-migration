/* =====================================================================================================
   PM_E02_patientinsurance.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)  ->  athenaOne "Patientinsurance"
   Output: 50 columns, header names/order exactly as 'Headers - Patientinsurance'.   READ ONLY.   CONTAINS PHI.
   One row per ACTIVE policy (Inactive = 0 and card not terminated before today).

   RUN : SSMS -> PM database -> run -> "Save Results As..." -> patientinsurance.csv   (see 01 for SSMS CSV options)
   ROWS: always the full set. Limit what you SEE with the app's row cap; 'Run as extract' returns all.

   SOURCE TABLES : PatientInsurance (pi) -> InsuranceCarriers (ic)   [join confirmed by vendor view uvPatientInsurance]
                   PatientProfile (patient match fields), Guarantor (policy holder when InsuredSameAsGuarantor),
                   MedLists (relationship to insured, policy type).
   INSURANCE TYPE: Mental / Dental from InsurancePolicyTypesMId; otherwise OrderForClaims 1 = Primary, 2 = Secondary.
                   Order 3+ (tertiary) is NOT importable by athena and is excluded. One row per patient per type
                   (latest modified wins) - athena allows only one active primary and one active secondary.
                   ** Verify OrderForClaims meaning with PM_E00_profile.sql (P3) before the full run. **
   PACKAGE       : athena Insurance Package ID left blank -> athena matches on plan name + carrier address + payer ID.
                   Fill it later from a carrier crosswalk (PM_E00_profile.sql P7) for best match rate.
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;

DECLARE @RecordCategory varchar(50) = 'Legacy Patient ID';  -- must match PM_E01_demographicsmatch.sql
DECLARE @CutoffDate date = '2026-11-30';   -- migration cutoff: patients registered in PM on or before this day (whole day)

WITH pol AS (
  SELECT pi.*, ptype.InsType,
         ROW_NUMBER() OVER (PARTITION BY pi.PatientProfileId, ptype.InsType
                            ORDER BY pi.LastModified DESC, pi.PatientInsuranceId DESC) AS rn
    FROM dbo.PatientInsurance pi
    LEFT JOIN dbo.MedLists pt ON pt.MedListsId = pi.InsurancePolicyTypesMId
   CROSS APPLY (SELECT CASE WHEN pt.Description LIKE '%Mental%' THEN 'Mental'
                            WHEN pt.Description LIKE '%Dental%' THEN 'Dental'
                            WHEN pi.OrderForClaims = 1         THEN 'Primary'
                            WHEN pi.OrderForClaims = 2         THEN 'Secondary' END AS InsType) ptype
   WHERE ISNULL(pi.Inactive, 0) = 0
     AND (pi.InsCardTerminationDate IS NULL OR pi.InsCardTerminationDate >= CAST(GETDATE() AS date))
     AND ptype.InsType IS NOT NULL
)
SELECT
  CAST(NULL AS varchar(12))                                              AS [Patient ID],
  LEFT(LTRIM(RTRIM(pp.Last)), 60)                                        AS [Last Name],
  LEFT(LTRIM(RTRIM(pp.First)), 35)                                       AS [First Name],
  LEFT(LTRIM(RTRIM(pp.Middle)), 25)                                      AS [Middle Name],
  CASE WHEN pp.Sex IN ('M', 'F', 'U') THEN pp.Sex END                    AS [Legal Sex],
  CONVERT(varchar(10), pp.Birthdate, 101)                                AS [DOB],
  CASE WHEN LEN(s.d) = 9 AND s.d NOT LIKE '%[^0-9]%'
        AND s.d NOT IN ('000000000', '999999999', '123456789') THEN s.d END AS [SSN],
  -- phones, rule A (ONA lead 12/11): same as PM_E01
  CASE WHEN ph.home IS NOT NULL THEN COALESCE(ph.mobile, ph.other) WHEN ph.mobile IS NOT NULL THEN ph.other END AS [Home Phone],
  ph.work                                                                AS [Work Phone],
  COALESCE(ph.home, ph.mobile, ph.other)                                 AS [Mobile Phone],
  LEFT(LTRIM(RTRIM(pp.Address1)), 60)                                    AS [Address],
  LEFT(LTRIM(RTRIM(pp.Address2)), 60)                                    AS [Address Line 2],
  LEFT(LTRIM(RTRIM(pp.City)), 30)                                        AS [City],
  CASE WHEN LEN(LTRIM(RTRIM(pp.State))) = 2 THEN UPPER(LTRIM(RTRIM(pp.State))) END AS [State],
  LEFT(REPLACE(LTRIM(RTRIM(pp.Zip)), '-', ''), 10)                       AS [ZIP Code],
  @RecordCategory                                                        AS [Record Number Category 1],
  pp.PatientId                                                           AS [Client Record Number 1],
  CAST(NULL AS varchar(1))                                               AS [Provider Group],
  pol.InsType                                                            AS [Insurance Type],
  CAST(NULL AS varchar(1))                                               AS [athena Insurance Package ID],
  CAST(NULL AS varchar(1))                                               AS [Insurance Company Name],
  -- payer id (P9C live PM 12/11): ECSPayorId is blank everywhere; PayorTable covers ~92% of active policies
  LEFT(COALESCE(NULLIF(LTRIM(RTRIM(ic.ECSPayorId)), ''), py.Payor, NULLIF(LTRIM(RTRIM(ic.OtherPayerIdNumber)), '')), 200)
                                                                         AS [Insurance Company ID],
  LEFT(LTRIM(RTRIM(ic.Address1)), 100)                                   AS [Insurance Company Address 1],
  LEFT(LTRIM(RTRIM(ic.Address2)), 100)                                   AS [Insurance Company Address 2],
  LEFT(LTRIM(RTRIM(ic.City)), 30)                                        AS [Insurance Company City],
  CASE WHEN LEN(LTRIM(RTRIM(ic.State))) = 2 THEN UPPER(LTRIM(RTRIM(ic.State))) END AS [Insurance Company State],
  LEFT(REPLACE(REPLACE(LTRIM(RTRIM(ic.Zip)), '-', ''), ' ', ''), 10)     AS [Insurance Company Zip],
  LEFT(LTRIM(RTRIM(ic.Name)), 200)                                       AS [Insurance Plan Name],
  CAST(ic.InsuranceCarriersId AS varchar(20))                            AS [Insurance Plan ID],
  LEFT(LTRIM(RTRIM(pol.InsuredId)), 25)                                  AS [Insurance Member ID],
  LEFT(LTRIM(RTRIM(pol.GroupId)), 30)                                    AS [Policy / Group Number],
  CONVERT(varchar(10), pol.InsCardEffectiveDate, 101)                    AS [Policy Issue Date],
  CONVERT(varchar(10), pol.InsCardTerminationDate, 101)                  AS [Policy Expiration Date],
  LEFT(LTRIM(RTRIM(REPLACE(REPLACE(CAST(pol.Notes AS varchar(max)), CHAR(13), ' '), CHAR(10), ' '))), 1000)
                                                                         AS [Policy Notes],
  rel.Relationship                                                       AS [Patient's Relationship to Policy Holder],
  CASE WHEN rel.Relationship <> 'Self' THEN LEFT(LTRIM(RTRIM(COALESCE(gh.Last,   pol.Last))),   100) END
                                                                         AS [Policy Holder Last Name],
  CASE WHEN rel.Relationship <> 'Self' THEN LEFT(LTRIM(RTRIM(COALESCE(gh.First,  pol.First))),  35)  END
                                                                         AS [Policy Holder First Name],
  CASE WHEN rel.Relationship <> 'Self' THEN LEFT(LTRIM(RTRIM(COALESCE(gh.Middle, pol.Middle))), 25)  END
                                                                         AS [Policy Holder Middle Initial],
  CASE WHEN rel.Relationship <> 'Self' THEN LEFT(LTRIM(RTRIM(COALESCE(gh.Suffix, pol.Suffix))), 10)  END
                                                                         AS [Policy Holder Suffix],
  CASE WHEN rel.Relationship <> 'Self' AND COALESCE(gh.Sex, pol.Sex) IN ('M', 'F') THEN COALESCE(gh.Sex, pol.Sex) END
                                                                         AS [Policy Holder Sex],
  CASE WHEN rel.Relationship <> 'Self' THEN CONVERT(varchar(10), COALESCE(gh.Birthdate, pol.Birthdate), 101) END
                                                                         AS [Policy Holder DOB],
  CASE WHEN rel.Relationship <> 'Self' AND LEN(hs.d) = 9 AND hs.d NOT LIKE '%[^0-9]%'
        AND hs.d NOT IN ('000000000', '999999999', '123456789') THEN hs.d END AS [Policy Holder SSN],
  CASE WHEN rel.Relationship <> 'Self' THEN LEFT(LTRIM(RTRIM(COALESCE(gh.Address1, pol.Address1))), 100) END
                                                                         AS [Policy Holder Address],
  CASE WHEN rel.Relationship <> 'Self' THEN LEFT(LTRIM(RTRIM(COALESCE(gh.Address2, pol.Address2))), 100) END
                                                                         AS [Policy Holder Address Line 2],
  CASE WHEN rel.Relationship <> 'Self' THEN LEFT(LTRIM(RTRIM(COALESCE(gh.City, pol.City))), 30) END
                                                                         AS [Policy Holder City],
  CASE WHEN rel.Relationship <> 'Self' AND LEN(LTRIM(RTRIM(COALESCE(gh.State, pol.State)))) = 2
       THEN UPPER(LTRIM(RTRIM(COALESCE(gh.State, pol.State)))) END       AS [Policy Holder State],
  CASE WHEN rel.Relationship <> 'Self'
       THEN LEFT(REPLACE(REPLACE(LTRIM(RTRIM(COALESCE(gh.Zip, pol.Zip))), '-', ''), ' ', ''), 10) END
                                                                         AS [Policy Holder Zip],
  'N'                                                                    AS [Cancel Y/N],
  CAST(NULL AS varchar(1))                                               AS [Cancellation Notes],
  CAST(NULL AS varchar(1))                                               AS [Patient Insurance ID]
FROM pol
JOIN dbo.PatientProfile pp       ON pp.PatientProfileId    = pol.PatientProfileId
JOIN dbo.InsuranceCarriers ic    ON ic.InsuranceCarriersId = pol.InsuranceCarriersId
OUTER APPLY (SELECT TOP 1 NULLIF(LTRIM(RTRIM(pt.Payor)), '') AS Payor FROM dbo.PayorTable pt
              WHERE pt.InsuranceCarriersId = ic.InsuranceCarriersId AND NULLIF(LTRIM(RTRIM(pt.Payor)), '') IS NOT NULL
              ORDER BY pt.PayorTableId) py
LEFT JOIN dbo.MedLists st        ON st.MedListsId          = pp.PatientStatusMId
LEFT JOIN dbo.MedLists ri        ON ri.MedListsId          = pol.PatRelToInsuredMId
LEFT JOIN dbo.Guarantor gh       ON gh.GuarantorId         = pp.GuarantorId
                                AND ISNULL(pol.InsuredSameAsGuarantor, 0) <> 0
CROSS APPLY (SELECT REPLACE(REPLACE(pp.SSN, '-', ''), ' ', '') AS d) s
CROSS APPLY (SELECT REPLACE(REPLACE(COALESCE(gh.SSN, pol.SSN), '-', ''), ' ', '') AS d) hs
/* Patient's relationship to the policy holder -> athena 'Relationship To Insured' names */
CROSS APPLY (SELECT CASE
       WHEN ISNULL(pol.InsuredSameAsPatient, 0) <> 0 OR ri.Description LIKE 'Self%'        THEN 'Self'
       WHEN ri.Description IN ('Spouse', 'Child', 'Other', 'Grandparent', 'Grandchild', 'Nephew or Niece',
                               'Foster Child', 'Ward', 'Stepson or Stepdaughter', 'Employee', 'Unknown',
                               'Significant Other', 'Mother', 'Father', 'Emancipated Minor', 'Life Partner',
                               'Parent', 'Stepparent', 'Sibling', 'Aunt or Uncle')       THEN ri.Description
       WHEN ri.Description LIKE '%Spouse%' OR ri.Description LIKE '%Husband%' OR ri.Description LIKE '%Wife%' THEN 'Spouse'
       WHEN ri.Description LIKE 'Grand%child%' OR ri.Description LIKE 'Grand%son%'
         OR ri.Description LIKE 'Grand%daughter%'                                     THEN 'Grandchild'
       WHEN ri.Description LIKE 'Grand%'                                              THEN 'Grandparent'
       WHEN ri.Description LIKE 'Step%'                                               THEN 'Stepson or Stepdaughter'
       WHEN ri.Description LIKE '%Child%' OR ri.Description LIKE 'Son%' OR ri.Description LIKE 'Daughter%' THEN 'Child'
       WHEN ri.Description LIKE '%Employ%'                                            THEN 'Employee'
       WHEN ri.Description LIKE '%Partner%'                                           THEN 'Life Partner'
       WHEN ri.Description IS NOT NULL                                                THEN 'Other'
       WHEN ISNULL(pol.InsuredSameAsGuarantor, 0) <> 0 AND ISNULL(pp.PatientSameAsGuarantor, 0) <> 0 THEN 'Self'
       ELSE 'Unknown' END AS Relationship) rel
OUTER APPLY (  -- first valid number per kind (slot order); 'other' = first untyped / message / second home number
  SELECT MAX(CASE WHEN o.k = 'home' AND o.rk = 1 THEN o.d END) AS home,
         MAX(CASE WHEN o.k = 'work' AND o.rk = 1 THEN o.d END) AS work,
         MAX(CASE WHEN o.k = 'mobile' AND o.rk = 1 THEN o.d END) AS mobile,
         MAX(CASE WHEN o.oth = 1 AND o.ro = 1 THEN o.d END) AS other
    FROM (SELECT z.*, ROW_NUMBER() OVER (PARTITION BY z.oth ORDER BY z.n) AS ro
            FROM (SELECT y.*, CASE WHEN y.d IS NOT NULL AND (y.k IS NULL OR (y.k = 'home' AND y.rk > 1)) THEN 1 ELSE 0 END AS oth
                    FROM (SELECT v.n, k.k, c.d,
                                 ROW_NUMBER() OVER (PARTITION BY k.k ORDER BY CASE WHEN c.d IS NULL THEN 1 ELSE 0 END, v.n) AS rk
                            FROM (VALUES (1, pp.Phone1, pp.Phone1Type), (2, pp.Phone2, pp.Phone2Type),
                                         (3, pp.Phone3, pp.Phone3Type)) v(n, p, t)
                           CROSS APPLY (SELECT CASE WHEN v.t LIKE 'Home%' THEN 'home'
                                                    WHEN v.t LIKE 'Work%' OR v.t LIKE 'Business%' OR v.t LIKE 'Office%' THEN 'work'
                                                    WHEN v.t LIKE 'Cell%' OR v.t LIKE 'Mobile%' THEN 'mobile'
                                                    WHEN ISNULL(v.t, '') LIKE 'Fax%' THEN 'fax' END AS k) k
                           CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.p, '(', ''), ')', ''), '-', ''),
                                               ' ', ''), '.', ''), '+', '') AS r) a
                           CROSS APPLY (SELECT CASE WHEN LEN(a.r) = 11 AND LEFT(a.r, 1) = '1' THEN SUBSTRING(a.r, 2, 10)
                                                    ELSE a.r END AS r) b
                           CROSS APPLY (SELECT CASE WHEN LEN(b.r) IN (7, 10) AND b.r NOT LIKE '%[^0-9]%' THEN b.r END AS d) c
                         ) y) z) o) ph
WHERE pol.rn = 1
  AND ISNULL(st.Description, '') NOT LIKE 'Obsolete%'
  AND ISNULL(pp.pstatus, 'A') <> 'O'
  -- same patients as PM_E01: last name, first name and DOB present, registered on or before the cutoff
  AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
  AND pp.Birthdate IS NOT NULL
  AND pp.Created < DATEADD(day, 1, @CutoffDate)
ORDER BY pp.PatientProfileId, CASE pol.InsType WHEN 'Primary' THEN 1 WHEN 'Secondary' THEN 2 ELSE 3 END;
