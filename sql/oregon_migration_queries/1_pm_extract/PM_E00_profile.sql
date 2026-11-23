/* =====================================================================================================
   PM_E00_profile.sql  -  PM database (athenaPractice 25.0 / Centricity PM, SQL Server, schema dbo)
   PURPOSE : profile coded values + volumes BEFORE building the 3 athenaOne import files.
             Output = counts and lookup descriptions ONLY. No names, DOB, SSN or other patient identifiers.
   RUN     : in SSMS (or sqlcmd) connected to the PM database, read-only login.
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read; never blocks live PM users

/* P1. Volumes */
SELECT 'PatientProfile' AS tbl, COUNT(*) AS cnt FROM dbo.PatientProfile
UNION ALL SELECT 'PatientInsurance (active)', COUNT(*) FROM dbo.PatientInsurance WHERE ISNULL(Inactive, 0) = 0
UNION ALL SELECT 'Future patient appts (not canceled)', COUNT(*) FROM dbo.Appointments
           WHERE ApptKind = 1 AND ISNULL(Canceled, 0) = 0 AND ApptStart >= CAST(GETDATE() AS date);

/* P2. Every MedLists-coded column used by the extracts -> distinct descriptions + counts (build crosswalks) */
SELECT 'PatientStatusMId' AS fld, m.TableName, m.Description, COUNT(*) AS cnt
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.PatientStatusMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'MaritalStatusMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.MaritalStatusMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'RaceMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.RaceMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'PatientRace', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientRace pr JOIN dbo.MedLists m ON m.MedListsId = pr.PatientRaceMid GROUP BY m.TableName, m.Description
UNION ALL SELECT 'EthnicityMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.EthnicityMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'PrefLanguageMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.PrefLanguageMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'LanguageId', 'Language', l.ShortDescription, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.Language l ON l.LanguageId = pp.LanguageId GROUP BY l.ShortDescription
UNION ALL SELECT 'ContactByMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.ContactByMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'GenderIdentityID', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.GenderIdentityID GROUP BY m.TableName, m.Description
UNION ALL SELECT 'SexualOrientationID', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.SexualOrientationID GROUP BY m.TableName, m.Description
UNION ALL SELECT 'PronounMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.PronounMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'ReferenceSourceMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.ReferenceSourceMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'PatientRelationToGuarantorMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.PatientRelationToGuarantorMId
 GROUP BY m.TableName, m.Description
UNION ALL SELECT 'PrivacyPolicyAcknowledgementMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.PrivacyPolicyAcknowledgementMId
 GROUP BY m.TableName, m.Description
UNION ALL SELECT 'ReleaseOfInformationIndicatorMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.ReleaseOfInformationIndicatorMId
 GROUP BY m.TableName, m.Description
UNION ALL SELECT 'BenefitAssignmentMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientProfile pp JOIN dbo.MedLists m ON m.MedListsId = pp.BenefitAssignmentMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'PatRelToInsuredMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientInsurance pi JOIN dbo.MedLists m ON m.MedListsId = pi.PatRelToInsuredMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'InsurancePolicyTypesMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientInsurance pi JOIN dbo.MedLists m ON m.MedListsId = pi.InsurancePolicyTypesMId GROUP BY m.TableName, m.Description
UNION ALL SELECT 'EC/Guardian RelationshipTypeMId', m.TableName, m.Description, COUNT(*)
  FROM dbo.PatientRelationship r JOIN dbo.MedLists m ON m.MedListsId = r.RelationshipTypeMId
 WHERE r.IsGuardian = 'Y' OR r.IsEmergencyContact = 'Y' GROUP BY m.TableName, m.Description
ORDER BY 1, 4 DESC;

/* P3. Raw (non-MedLists) codes */
SELECT 'Sex' AS fld, Sex AS val, COUNT(*) AS cnt FROM dbo.PatientProfile GROUP BY Sex
UNION ALL SELECT 'pstatus', pstatus, COUNT(*) FROM dbo.PatientProfile GROUP BY pstatus
UNION ALL SELECT 'Phone1Type', Phone1Type, COUNT(*) FROM dbo.PatientProfile GROUP BY Phone1Type
UNION ALL SELECT 'Phone2Type', Phone2Type, COUNT(*) FROM dbo.PatientProfile GROUP BY Phone2Type
UNION ALL SELECT 'Phone3Type', Phone3Type, COUNT(*) FROM dbo.PatientProfile GROUP BY Phone3Type
UNION ALL SELECT 'Ins OrderForClaims', CAST(OrderForClaims AS varchar(10)), COUNT(*)
  FROM dbo.PatientInsurance WHERE ISNULL(Inactive, 0) = 0 GROUP BY OrderForClaims
UNION ALL SELECT 'Rel Type/Guardian/EC', CONCAT(Type, '/', IsGuardian, '/', IsEmergencyContact), COUNT(*)
  FROM dbo.PatientRelationship GROUP BY Type, IsGuardian, IsEmergencyContact
ORDER BY 1, 3 DESC;

/* P4. Identifier fill rates -> choose Client Record Number (must be the SAME in all 3 files) */
SELECT COUNT(*) AS patients,
       COUNT(PatientId) AS has_patientid, COUNT(DISTINCT PatientId) AS distinct_patientid,
       COUNT(MedicalRecordNumber) AS has_mrn, COUNT(DISTINCT MedicalRecordNumber) AS distinct_mrn,
       COUNT(ExternalId) AS has_externalid, COUNT(NULLIF(SSN, '')) AS has_ssn
  FROM dbo.PatientProfile;

/* P5. Guardian / emergency contact rows: does RelatedPartyId resolve to PatientContacts? (expect matched = total) */
SELECT COUNT(*) AS total, COUNT(pc.PatientContactsId) AS matched_patientcontacts
  FROM dbo.PatientRelationship r
  LEFT JOIN dbo.PatientContacts pc ON pc.PatientContactsId = r.RelatedPartyId
 WHERE r.Type = 5 AND (r.IsGuardian = 'Y' OR r.IsEmergencyContact = 'Y');

/* P6. Future appointments by facility / provider / type -> crosswalk to athena Department, Provider, Appt Type */
SELECT 'Facility' AS dim, f.DoctorFacilityId AS id, f.ListName AS name, COUNT(*) AS cnt
  FROM dbo.Appointments a JOIN dbo.DoctorFacility f ON f.DoctorFacilityId = a.FacilityId
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= CAST(GETDATE() AS date)
 GROUP BY f.DoctorFacilityId, f.ListName
UNION ALL
SELECT 'Provider', d.DoctorFacilityId, d.ListName, COUNT(*)
  FROM dbo.Appointments a JOIN dbo.DoctorFacility d ON d.DoctorFacilityId = ISNULL(a.DoctorId, a.ResourceId)
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= CAST(GETDATE() AS date)
 GROUP BY d.DoctorFacilityId, d.ListName
UNION ALL
SELECT 'ApptType', t.ApptTypeId, t.Name, COUNT(*)
  FROM dbo.Appointments a JOIN dbo.ApptType t ON t.ApptTypeId = a.ApptTypeId
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart >= CAST(GETDATE() AS date)
 GROUP BY t.ApptTypeId, t.Name
ORDER BY 1, 4 DESC;

/* P7. Insurance carriers on active policies -> athena Insurance Package crosswalk */
SELECT ic.InsuranceCarriersId, ic.Name, ic.ListName, ic.ECSPayorId, ic.City, ic.State, COUNT(*) AS policies
  FROM dbo.PatientInsurance pi JOIN dbo.InsuranceCarriers ic ON ic.InsuranceCarriersId = pi.InsuranceCarriersId
 WHERE ISNULL(pi.Inactive, 0) = 0
 GROUP BY ic.InsuranceCarriersId, ic.Name, ic.ListName, ic.ECSPayorId, ic.City, ic.State
 ORDER BY policies DESC;
