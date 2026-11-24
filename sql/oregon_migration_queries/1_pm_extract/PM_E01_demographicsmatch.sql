/* =====================================================================================================
   PM_E01_demographicsmatch.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)  ->  athenaOne "Demographicsmatch"
   Output: 91 columns, header names/order exactly as 'Headers - Demographicsmatch'.   READ ONLY.   CONTAINS PHI.

   RUN : SSMS -> connect to PM database -> run -> right-click grid -> "Save Results As..." -> demographicsmatch.csv
         (SSMS: Tools > Options > Query Results > SQL Server > Results to Grid > tick
          "Include column headers when copying or saving" and "Quote strings containing list separators".)
   ROWS: always the full set. Limit what you SEE with the app's row cap; 'Run as extract' returns all.

   SOURCE TABLES : PatientProfile (pp), MedLists (coded values), Language, PatientRace, DoctorFacility (provider /
                   facility), Employer, Guarantor, PatientRelationship + PatientContacts (guardian, emergency contact).
   RULES         : obsolete charts excluded; phones -> 7/10 digits only; SSN -> 9 digits, placeholders blanked;
                   dates MM/DD/YYYY; coded values only emitted when they map to an athena valid value, else blank.
                   Columns with no PM source are left blank (never the text 'NULL').
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read; never blocks live PM users

DECLARE @RecordCategory varchar(50) = 'Legacy Patient ID';  -- athena Record Number Category name/ID (same in all 3 files)

SELECT
  CAST(NULL AS varchar(12))                                              AS [Patient ID],
  LEFT(LTRIM(RTRIM(pp.Last)), 60)                                        AS [Last Name],
  LEFT(LTRIM(RTRIM(pp.First)), 35)                                       AS [First Name],
  LEFT(LTRIM(RTRIM(pp.Middle)), 25)                                      AS [Middle Name],
  LEFT(LTRIM(RTRIM(pp.Suffix)), 10)                                      AS [Name Suffix],
  LEFT(LTRIM(RTRIM(pp.PreviousLastName)), 60)                            AS [Previous Last Name],
  LEFT(LTRIM(RTRIM(pp.PreviousFirstName)), 60)                           AS [Previous First Name],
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
  CASE WHEN cb.Description LIKE '%Portal%'                                THEN 'Portal'
       WHEN cb.Description LIKE '%Cell%' OR cb.Description LIKE '%Mobile%' THEN 'Mobile Phone'
       WHEN cb.Description LIKE '%Work%'                                  THEN 'Work Phone'
       WHEN cb.Description LIKE '%Home%' OR cb.Description = 'Phone'      THEN 'Home Phone'
       WHEN cb.Description LIKE '%Mail%' AND cb.Description NOT LIKE '%E%mail%' THEN 'Mail' END AS [Contact Preference],
  CAST(NULL AS varchar(1))                                               AS [Provider Group],  -- set in import params
  CASE WHEN so.Description IN ('Something else, please describe', 'Bisexual', 'Lesbian, gay or homosexual',
                               'Choose not to disclose', 'Straight or heterosexual', 'Don''t know')
       THEN so.Description END                                           AS [Sexual Orientation],
  CASE WHEN gi.Description IN ('Identifies as Male', 'Identifies as Female', 'Transgender Male/Female-to-Male (FTM)',
                               'Transgender Female/Male-to-Female (MTF)', 'Non-binary gender identity',
                               'Gender non-conforming (neither exclusively male nor female)',
                               'Additional gender category / other, please specify', 'Choose not to disclose', 'Unknown')
       THEN gi.Description END                                           AS [Gender Identity],
  CAST(NULL AS varchar(1))                                               AS [Assigned Sex at Birth],
  LEFT(LTRIM(RTRIM(pp.Nickname)), 35)                                    AS [First Name Used],
  CASE WHEN pn.Description LIKE 'he/him%'    THEN 'he/him'
       WHEN pn.Description LIKE 'she/her%'   THEN 'she/her'
       WHEN pn.Description LIKE 'they/them%' THEN 'they/them' END        AS [Preferred Pronouns],
  CAST(NULL AS varchar(1))                                               AS [Homeless],
  CAST(NULL AS varchar(1))                                               AS [Agricultural Worker],
  CAST(NULL AS varchar(1))                                               AS [Veteran Status],
  CAST(NULL AS varchar(1))                                               AS [Public Housing],
  CAST(NULL AS varchar(1))                                               AS [School Based],
  CAST(NULL AS varchar(1))                                               AS [Homeless type],
  CAST(NULL AS varchar(1))                                               AS [Agricultural worker type],
  CAST(NULL AS varchar(1))                                               AS [Unconfirmed family size],
  CAST(NULL AS varchar(1))                                               AS [Unconfirmed family size declined],
  CAST(NULL AS varchar(1))                                               AS [Unconfirmed pay period],
  CAST(NULL AS varchar(1))                                               AS [Unconfirmed income per pay period],
  CAST(NULL AS varchar(1))                                               AS [Unconfirmed income declined],
  CAST(NULL AS varchar(1))                                               AS [Registration Department],
  fac.ListName                                                           AS [Primary Department],  -- crosswalk
  CONVERT(varchar(10), pp.Created, 101)                                  AS [Registration Date],
  doc.ListName                                                           AS [Usual Provider],      -- crosswalk
  COALESCE(NULLIF(LTRIM(RTRIM(COALESCE(rc.r1, rm.Description))), ''), 'Patient Declined') AS [Race],   -- default
  rc.r2                                                                  AS [Race2],
  rc.r3                                                                  AS [Race3],
  COALESCE(NULLIF(LTRIM(RTRIM(COALESCE(et.e1, em.Description))), ''), 'Patient Declined') AS [Ethnicity 1],   -- default
  COALESCE(NULLIF(LTRIM(RTRIM(COALESCE(lg.ShortDescription, pl.Description))), ''),
           'Patient Declined')                                            AS [Primary Language],   -- default
  CASE WHEN ms.Description LIKE 'Div%'      THEN 'D'
       WHEN ms.Description LIKE 'Mar%'      THEN 'M'
       WHEN ms.Description LIKE 'Sing%'     THEN 'S'
       WHEN ms.Description LIKE 'Wid%'      THEN 'W'
       WHEN ms.Description LIKE 'Sep%'      THEN 'X'
       WHEN ms.Description LIKE '%Partner%' THEN 'P'
       WHEN ms.Description LIKE 'Unk%'      THEN 'U' ELSE 'U' END        AS [Marital Status],
  rs.Description                                                         AS [Referral Source],     -- crosswalk
  CASE WHEN st.Description LIKE 'Act%'                                   THEN 'active'
       WHEN st.Description LIKE 'Inact%' OR st.Description LIKE 'Deceas%' THEN 'inactive'
       WHEN pp.pstatus = 'A'                                             THEN 'active'
       WHEN pp.pstatus IN ('I', 'X')                                     THEN 'inactive' END AS [Patient Status],
  LEFT(LTRIM(RTRIM(emp.Name)), 100)                                      AS [Employer name],
  CAST(NULL AS varchar(1))                                               AS [Employer ID],
  eph.anyphone                                                           AS [Employer phone],
  LEFT(LTRIM(RTRIM(emp.Address1)), 50)                                   AS [Employer Address],
  LEFT(LTRIM(RTRIM(emp.City)), 30)                                       AS [Employer City],
  CASE WHEN LEN(LTRIM(RTRIM(emp.State))) = 2 THEN UPPER(LTRIM(RTRIM(emp.State))) END AS [Employer State],
  LEFT(REPLACE(LTRIM(RTRIM(emp.Zip)), '-', ''), 10)                      AS [Employer ZIP],
  CASE WHEN ISNULL(pp.PatientSameAsGuarantor, 0) <> 0                     THEN 'Self'
       WHEN g.GuarantorId IS NULL                                        THEN NULL
       WHEN gr.Description LIKE 'Self%'                                  THEN 'Self'
       WHEN gr.Description LIKE '%Spouse%' OR gr.Description LIKE '%Husband%' OR gr.Description LIKE '%Wife%' THEN 'Spouse'
       WHEN gr.Description LIKE 'Grandparent%' OR gr.Description LIKE 'Grandmother%'
         OR gr.Description LIKE 'Grandfather%'                           THEN 'Grandparent'
       WHEN gr.Description LIKE 'Grand%'                                 THEN 'Other'
       WHEN gr.Description LIKE '%Child%' OR gr.Description LIKE 'Son%' OR gr.Description LIKE 'Daughter%' THEN 'Child'
       ELSE 'Other' END                                                  AS [Patient Relationship to Guarantor],
  LEFT(LTRIM(RTRIM(g.Last)), 60)                                         AS [Guarantor Last Name],
  LEFT(LTRIM(RTRIM(g.First)), 35)                                        AS [Guarantor First Name],
  LEFT(LTRIM(RTRIM(g.Middle)), 25)                                       AS [Guarantor Middle Init./Name],
  LEFT(LTRIM(RTRIM(g.Suffix)), 10)                                       AS [Guarantor Name Suffix],
  CONVERT(varchar(10), g.Birthdate, 101)                                 AS [Guarantor DOB],
  CASE WHEN LEN(gs.d) = 9 AND gs.d NOT LIKE '%[^0-9]%'
        AND gs.d NOT IN ('000000000', '999999999', '123456789') THEN gs.d END AS [Guarantor SSN],
  LEFT(LTRIM(RTRIM(g.Address1)), 60)                                     AS [Guarantor Address],
  LEFT(LTRIM(RTRIM(g.Address2)), 60)                                     AS [Guarantor Address Line 2],
  LEFT(LTRIM(RTRIM(g.City)), 30)                                         AS [Guarantor City],
  CASE WHEN LEN(LTRIM(RTRIM(g.State))) = 2 THEN UPPER(LTRIM(RTRIM(g.State))) END AS [Guarantor State],
  LEFT(REPLACE(LTRIM(RTRIM(g.Zip)), '-', ''), 10)                        AS [Guarantor ZIP],
  COALESCE(gph.home, gph.mobile, gph.anyphone)                           AS [Guarantor Phone],
  LEFT(LTRIM(RTRIM(gemp.Name)), 100)                                     AS [Guarantor Employer Name],
  LEFT(LTRIM(RTRIM(gd.Last)), 60)                                        AS [Guardian Last Name],
  LEFT(LTRIM(RTRIM(gd.First)), 35)                                       AS [Guardian First Name],
  LEFT(LTRIM(RTRIM(gd.Middle)), 25)                                      AS [Guardian Middle Init./Name],
  LEFT(LTRIM(RTRIM(gd.Suffix)), 10)                                      AS [Guardian Name Suffix],
  LEFT(LTRIM(RTRIM(CONCAT(ec.First, ' ', ec.Last))), 50)                 AS [Emergency Contact Name],
  CASE WHEN ec.PatientContactsId IS NULL                                 THEN NULL
       WHEN ecr.Description LIKE '%Spouse%' OR ecr.Description LIKE '%Husband%' OR ecr.Description LIKE '%Wife%'
         OR ecr.Description LIKE '%Partner%'                             THEN 'SPOUSE'
       WHEN ecr.Description LIKE '%Guardian%'                            THEN 'GUARDIAN'
       WHEN ecr.Description LIKE 'Grand%'                                THEN 'OTHER'
       WHEN ecr.Description LIKE '%Mother%' OR ecr.Description LIKE '%Father%' OR ecr.Description LIKE '%Parent%'
                                                                         THEN 'PARENT'
       WHEN ecr.Description LIKE 'Son%' OR ecr.Description LIKE 'Daughter%' OR ecr.Description LIKE '%Child%' THEN 'CHILD'
       WHEN ecr.Description LIKE '%Brother%' OR ecr.Description LIKE '%Sister%' OR ecr.Description LIKE '%Sibling%'
                                                                         THEN 'SIBLING'
       WHEN ecr.Description LIKE '%Cousin%'                              THEN 'COUSIN'
       WHEN ecr.Description LIKE '%Friend%'                              THEN 'FRIEND'
       ELSE 'OTHER' END                                                  AS [Emergency Contact Relationship],
  COALESCE(ecph.home, ecph.work, ecph.anyphone)                          AS [Emergency Contact Phone],
  ecph.mobile                                                            AS [Emergency Contact Mobile Phone],
  LEFT(LTRIM(RTRIM(pp.EMailAddress)), 50)                                AS [Email],
  LEFT(LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(CAST(pp.ProfileNotes AS varchar(max)),
       CHAR(13), ' '), CHAR(10), ' '), CHAR(9), ' '))), 4000)            AS [Notes],
  CONVERT(varchar(10), pp.DeathDate, 101)                                AS [Deceased Date],
  CAST(NULL AS varchar(1))                                               AS [Homebound],
  CASE WHEN pa.Description LIKE 'Y%' OR pa.Description LIKE '%Acknowledg%' THEN 'Y' END AS [Notice of Privacy Given],
  CONVERT(varchar(10), pp.PrivacyPolicyAcknowledgementDate, 101)         AS [Date Notice of Privacy Given],
  CASE WHEN ri.Description LIKE 'Y%' OR ISNULL(pp.ReleaseInfo, 0) <> 0 THEN 'Y' END AS [Release of Billing Information],
  CONVERT(varchar(10), pp.ReleaseOfInformationIndicatorDate, 101)        AS [Effective Date of Release of Billing Information],
  CASE WHEN ba.Description LIKE 'Y%' THEN 'Y' END                        AS [Assignment of Benefits],
  CONVERT(varchar(10), pp.BenefitAssignmentDate, 101)                    AS [Effective Date of Assignment of Benefits],
  @RecordCategory                                                        AS [Record Number Category 1],
  pp.PatientId                                                           AS [Client Record Number 1]
FROM dbo.PatientProfile pp
CROSS APPLY (SELECT REPLACE(REPLACE(pp.SSN, '-', ''), ' ', '') AS d) s
LEFT JOIN dbo.MedLists st  ON st.MedListsId  = pp.PatientStatusMId
LEFT JOIN dbo.MedLists ms  ON ms.MedListsId  = pp.MaritalStatusMId
LEFT JOIN dbo.MedLists rm  ON rm.MedListsId  = pp.RaceMId
LEFT JOIN dbo.MedLists em  ON em.MedListsId  = pp.EthnicityMId
LEFT JOIN dbo.MedLists pl  ON pl.MedListsId  = pp.PrefLanguageMId
LEFT JOIN dbo.Language lg  ON lg.LanguageId  = pp.LanguageId
LEFT JOIN dbo.MedLists cb  ON cb.MedListsId  = pp.ContactByMId
LEFT JOIN dbo.MedLists so  ON so.MedListsId  = pp.SexualOrientationID
LEFT JOIN dbo.MedLists gi  ON gi.MedListsId  = pp.GenderIdentityID
LEFT JOIN dbo.MedLists pn  ON pn.MedListsId  = pp.PronounMId
LEFT JOIN dbo.MedLists rs  ON rs.MedListsId  = pp.ReferenceSourceMId
LEFT JOIN dbo.MedLists gr  ON gr.MedListsId  = pp.PatientRelationToGuarantorMId
LEFT JOIN dbo.MedLists pa  ON pa.MedListsId  = pp.PrivacyPolicyAcknowledgementMId
LEFT JOIN dbo.MedLists ri  ON ri.MedListsId  = pp.ReleaseOfInformationIndicatorMId
LEFT JOIN dbo.MedLists ba  ON ba.MedListsId  = pp.BenefitAssignmentMId
LEFT JOIN dbo.DoctorFacility fac ON fac.DoctorFacilityId = pp.FacilityId
LEFT JOIN dbo.DoctorFacility doc ON doc.DoctorFacilityId = pp.DoctorId
LEFT JOIN dbo.Employer  emp  ON emp.EmployerId  = pp.EmployerId
LEFT JOIN dbo.Guarantor g    ON g.GuarantorId   = pp.GuarantorId
CROSS APPLY (SELECT REPLACE(REPLACE(g.SSN, '-', ''), ' ', '') AS d) gs
LEFT JOIN dbo.Employer  gemp ON gemp.EmployerId = g.EmployerId
OUTER APPLY (SELECT MAX(CASE WHEN x.rn = 1 THEN x.d END) AS r1,
                    MAX(CASE WHEN x.rn = 2 THEN x.d END) AS r2,
                    MAX(CASE WHEN x.rn = 3 THEN x.d END) AS r3
               FROM (SELECT m.Description AS d, ROW_NUMBER() OVER (ORDER BY pr.PatientRaceId) AS rn
                       FROM dbo.PatientRace pr JOIN dbo.MedLists m ON m.MedListsId = pr.PatientRaceMid
                      WHERE pr.PatientProfileId = pp.PatientProfileId) x) rc
OUTER APPLY (SELECT TOP 1 m.Description AS e1
               FROM dbo.PatientEthnicity pe JOIN dbo.MedLists m ON m.MedListsId = pe.PatientEthnicityMid
              WHERE pe.PatientProfileId = pp.PatientProfileId ORDER BY pe.PatientEthnicityId) et
OUTER APPLY (SELECT TOP 1 pc.* FROM dbo.PatientRelationship r
               JOIN dbo.PatientContacts pc ON pc.PatientContactsId = r.RelatedPartyId
              WHERE r.PatientProfileId = pp.PatientProfileId AND r.Type = 5 AND r.IsGuardian = 'Y'
              ORDER BY r.ListOrder, r.PatientRelationshipId DESC) gd
OUTER APPLY (SELECT TOP 1 pc.*, r.RelationshipTypeMId FROM dbo.PatientRelationship r
               JOIN dbo.PatientContacts pc ON pc.PatientContactsId = r.RelatedPartyId
              WHERE r.PatientProfileId = pp.PatientProfileId AND r.Type = 5 AND r.IsEmergencyContact = 'Y'
              ORDER BY r.ListOrder, r.PatientRelationshipId DESC) ec
LEFT JOIN dbo.MedLists ecr ON ecr.MedListsId = ec.RelationshipTypeMId
/* Phone normalisation (same block per person): strip punctuation, drop leading 1, keep only 7/10 digits. */
OUTER APPLY (SELECT MAX(CASE WHEN v.t LIKE 'Home%' THEN c.d END) AS home,
                    MAX(CASE WHEN v.t LIKE 'Work%' OR v.t LIKE 'Business%' OR v.t LIKE 'Office%' THEN c.d END) AS work,
                    MAX(CASE WHEN v.t LIKE 'Cell%' OR v.t LIKE 'Mobile%' THEN c.d END) AS mobile
               FROM (VALUES (pp.Phone1, pp.Phone1Type), (pp.Phone2, pp.Phone2Type), (pp.Phone3, pp.Phone3Type)) v(p, t)
              CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.p, '(', ''), ')', ''), '-', ''),
                                  ' ', ''), '.', ''), '+', '') AS r) a
              CROSS APPLY (SELECT CASE WHEN LEN(a.r) = 11 AND LEFT(a.r, 1) = '1' THEN SUBSTRING(a.r, 2, 10) ELSE a.r END AS r) b
              CROSS APPLY (SELECT CASE WHEN LEN(b.r) IN (7, 10) AND b.r NOT LIKE '%[^0-9]%' THEN b.r END AS d) c) ph
OUTER APPLY (SELECT MAX(CASE WHEN v.t LIKE 'Home%' THEN c.d END) AS home,
                    MAX(CASE WHEN v.t LIKE 'Cell%' OR v.t LIKE 'Mobile%' THEN c.d END) AS mobile,
                    MAX(CASE WHEN ISNULL(v.t, '') NOT LIKE 'Fax%' THEN c.d END) AS anyphone
               FROM (VALUES (g.Phone1, g.Phone1Type), (g.Phone2, g.Phone2Type), (g.Phone3, g.Phone3Type)) v(p, t)
              CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.p, '(', ''), ')', ''), '-', ''),
                                  ' ', ''), '.', ''), '+', '') AS r) a
              CROSS APPLY (SELECT CASE WHEN LEN(a.r) = 11 AND LEFT(a.r, 1) = '1' THEN SUBSTRING(a.r, 2, 10) ELSE a.r END AS r) b
              CROSS APPLY (SELECT CASE WHEN LEN(b.r) IN (7, 10) AND b.r NOT LIKE '%[^0-9]%' THEN b.r END AS d) c) gph
OUTER APPLY (SELECT MAX(CASE WHEN v.t LIKE 'Home%' THEN c.d END) AS home,
                    MAX(CASE WHEN v.t LIKE 'Work%' OR v.t LIKE 'Business%' OR v.t LIKE 'Office%' THEN c.d END) AS work,
                    MAX(CASE WHEN v.t LIKE 'Cell%' OR v.t LIKE 'Mobile%' THEN c.d END) AS mobile,
                    MAX(CASE WHEN ISNULL(v.t, '') NOT LIKE 'Fax%' THEN c.d END) AS anyphone
               FROM (VALUES (ec.Phone1, ec.Phone1Type), (ec.Phone2, ec.Phone2Type), (ec.Phone3, ec.Phone3Type)) v(p, t)
              CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.p, '(', ''), ')', ''), '-', ''),
                                  ' ', ''), '.', ''), '+', '') AS r) a
              CROSS APPLY (SELECT CASE WHEN LEN(a.r) = 11 AND LEFT(a.r, 1) = '1' THEN SUBSTRING(a.r, 2, 10) ELSE a.r END AS r) b
              CROSS APPLY (SELECT CASE WHEN LEN(b.r) IN (7, 10) AND b.r NOT LIKE '%[^0-9]%' THEN b.r END AS d) c) ecph
OUTER APPLY (SELECT MAX(CASE WHEN ISNULL(v.t, '') NOT LIKE 'Fax%' THEN c.d END) AS anyphone
               FROM (VALUES (emp.Phone1, emp.Phone1Type), (emp.Phone2, emp.Phone2Type)) v(p, t)
              CROSS APPLY (SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(v.p, '(', ''), ')', ''), '-', ''),
                                  ' ', ''), '.', ''), '+', '') AS r) a
              CROSS APPLY (SELECT CASE WHEN LEN(a.r) = 11 AND LEFT(a.r, 1) = '1' THEN SUBSTRING(a.r, 2, 10) ELSE a.r END AS r) b
              CROSS APPLY (SELECT CASE WHEN LEN(b.r) IN (7, 10) AND b.r NOT LIKE '%[^0-9]%' THEN b.r END AS d) c) eph
WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%'
  AND ISNULL(pp.pstatus, 'A') <> 'O'
  -- athena requires last name, first name and DOB: patients without them are not migrated
  AND NULLIF(LTRIM(RTRIM(pp.Last)), '') IS NOT NULL AND NULLIF(LTRIM(RTRIM(pp.First)), '') IS NOT NULL
  AND pp.Birthdate IS NOT NULL
ORDER BY pp.PatientProfileId;
