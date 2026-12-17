/* 10_src - INPUT layer: views over the restored source ($(SRC_DB)). Only the columns we use, snake_case names,
   MedLists codes decoded to their description. NO business rules or filters here (those live in xform) so every
   excluded or changed value stays explainable. If a column is missing this step fails: the source contract broke. */

CREATE OR ALTER VIEW src.patient AS
SELECT pp.PatientProfileId AS patient_profile_id, pp.PatientId AS patient_id, pp.pstatus, st.Description AS status_desc,
       pp.Last AS last_name, pp.First AS first_name, pp.Middle AS middle_name, pp.Suffix AS suffix,
       pp.PreviousLastName AS previous_last_name, pp.PreviousFirstName AS previous_first_name, pp.Nickname AS nickname,
       pp.Sex AS sex, pp.Birthdate AS birthdate, pp.SSN AS ssn,
       pp.Address1 AS address1, pp.Address2 AS address2, pp.City AS city, pp.State AS state, pp.Zip AS zip,
       pp.Country AS country,
       pp.Phone1 AS phone1, pp.Phone1Type AS phone1_type, pp.Phone2 AS phone2, pp.Phone2Type AS phone2_type,
       pp.Phone3 AS phone3, pp.Phone3Type AS phone3_type,
       pp.EMailAddress AS email, CAST(pp.AlertNotes AS nvarchar(max)) AS notes, pp.DeathDate AS death_date,
       pp.Created AS created, pp.PatientSameAsGuarantor AS patient_same_as_guarantor, pp.ReleaseInfo AS release_info,
       pp.PrivacyPolicyAcknowledgementDate AS privacy_ack_date, pp.ReleaseOfInformationIndicatorDate AS release_info_date,
       pp.BenefitAssignmentDate AS benefit_assign_date, pp.GuarantorId AS guarantor_id, pp.EmployerId AS employer_id,
       pp.FacilityId AS facility_id, pp.DoctorId AS usual_provider_id,
       fac.ListName AS facility_name, doc.ListName AS usual_provider_name,
       ms.Description AS marital_desc, rm.Description AS race_desc, em.Description AS ethnicity_desc,
       pl.Description AS pref_language_desc, lg.ShortDescription AS language_desc, cb.Description AS contact_by_desc,
       so.Description AS sexual_orientation_desc, gi.Description AS gender_identity_desc, pn.Description AS pronoun_desc,
       rs.Description AS referral_source_desc, gr.Description AS rel_to_guarantor_desc,
       pa.Description AS privacy_ack_desc, ri.Description AS release_info_desc, ba.Description AS benefit_assign_desc
  FROM $(SRC_DB).dbo.PatientProfile pp
  LEFT JOIN $(SRC_DB).dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
  LEFT JOIN $(SRC_DB).dbo.MedLists ms ON ms.MedListsId = pp.MaritalStatusMId
  LEFT JOIN $(SRC_DB).dbo.MedLists rm ON rm.MedListsId = pp.RaceMId
  LEFT JOIN $(SRC_DB).dbo.MedLists em ON em.MedListsId = pp.EthnicityMId
  LEFT JOIN $(SRC_DB).dbo.MedLists pl ON pl.MedListsId = pp.PrefLanguageMId
  LEFT JOIN $(SRC_DB).dbo.Language lg ON lg.LanguageId = pp.LanguageId
  LEFT JOIN $(SRC_DB).dbo.MedLists cb ON cb.MedListsId = pp.ContactByMId
  LEFT JOIN $(SRC_DB).dbo.MedLists so ON so.MedListsId = pp.SexualOrientationID
  LEFT JOIN $(SRC_DB).dbo.MedLists gi ON gi.MedListsId = pp.GenderIdentityID
  LEFT JOIN $(SRC_DB).dbo.MedLists pn ON pn.MedListsId = pp.PronounMId
  LEFT JOIN $(SRC_DB).dbo.MedLists rs ON rs.MedListsId = pp.ReferenceSourceMId
  LEFT JOIN $(SRC_DB).dbo.MedLists gr ON gr.MedListsId = pp.PatientRelationToGuarantorMId
  LEFT JOIN $(SRC_DB).dbo.MedLists pa ON pa.MedListsId = pp.PrivacyPolicyAcknowledgementMId
  LEFT JOIN $(SRC_DB).dbo.MedLists ri ON ri.MedListsId = pp.ReleaseOfInformationIndicatorMId
  LEFT JOIN $(SRC_DB).dbo.MedLists ba ON ba.MedListsId = pp.BenefitAssignmentMId
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility fac ON fac.DoctorFacilityId = pp.FacilityId
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility doc ON doc.DoctorFacilityId = pp.DoctorId;
GO
CREATE OR ALTER VIEW src.patient_race AS
SELECT pr.PatientProfileId AS patient_profile_id, m.Description AS race_desc,
       ROW_NUMBER() OVER (PARTITION BY pr.PatientProfileId ORDER BY pr.PatientRaceId) AS seq
  FROM $(SRC_DB).dbo.PatientRace pr JOIN $(SRC_DB).dbo.MedLists m ON m.MedListsId = pr.PatientRaceMid;
GO
-- ethnicity lives in PatientEthnicity (like race in PatientRace); PatientProfile.EthnicityMId is not maintained
CREATE OR ALTER VIEW src.patient_ethnicity AS
SELECT pe.PatientProfileId AS patient_profile_id, m.Description AS ethnicity_desc,
       ROW_NUMBER() OVER (PARTITION BY pe.PatientProfileId ORDER BY pe.PatientEthnicityId) AS seq
  FROM $(SRC_DB).dbo.PatientEthnicity pe JOIN $(SRC_DB).dbo.MedLists m ON m.MedListsId = pe.PatientEthnicityMid;
GO
CREATE OR ALTER VIEW src.guarantor AS
SELECT g.GuarantorId AS guarantor_id, g.Last AS last_name, g.First AS first_name, g.Middle AS middle_name,
       g.Suffix AS suffix, g.Sex AS sex, g.Birthdate AS birthdate, g.SSN AS ssn, g.Address1 AS address1,
       g.Address2 AS address2, g.City AS city, g.State AS state, g.Zip AS zip,
       g.Phone1 AS phone1, g.Phone1Type AS phone1_type, g.Phone2 AS phone2, g.Phone2Type AS phone2_type,
       g.Phone3 AS phone3, g.Phone3Type AS phone3_type, g.EmployerId AS employer_id
  FROM $(SRC_DB).dbo.Guarantor g;
GO
CREATE OR ALTER VIEW src.employer AS
SELECT e.EmployerId AS employer_id, e.Name AS name, e.Address1 AS address1, e.City AS city, e.State AS state,
       e.Zip AS zip, e.Phone1 AS phone1, e.Phone1Type AS phone1_type, e.Phone2 AS phone2, e.Phone2Type AS phone2_type
  FROM $(SRC_DB).dbo.Employer e;
GO
-- guardian / emergency contact links (PatientRelationship Type 5 -> PatientContacts)
CREATE OR ALTER VIEW src.patient_contact AS
SELECT r.PatientProfileId AS patient_profile_id, r.PatientRelationshipId AS relationship_id, r.ListOrder AS list_order,
       r.IsGuardian AS is_guardian, r.IsEmergencyContact AS is_emergency_contact, rt.Description AS relationship_desc,
       pc.PatientContactsId AS contact_id, pc.Last AS last_name, pc.First AS first_name, pc.Middle AS middle_name,
       pc.Suffix AS suffix, pc.Phone1 AS phone1, pc.Phone1Type AS phone1_type, pc.Phone2 AS phone2,
       pc.Phone2Type AS phone2_type, pc.Phone3 AS phone3, pc.Phone3Type AS phone3_type
  FROM $(SRC_DB).dbo.PatientRelationship r
  JOIN $(SRC_DB).dbo.PatientContacts pc ON pc.PatientContactsId = r.RelatedPartyId
  LEFT JOIN $(SRC_DB).dbo.MedLists rt ON rt.MedListsId = r.RelationshipTypeMId
 WHERE r.Type = 5;
GO
CREATE OR ALTER VIEW src.policy AS
SELECT pi.PatientInsuranceId AS patient_insurance_id, pi.PatientProfileId AS patient_profile_id,
       pi.InsuranceCarriersId AS carrier_id, pi.OrderForClaims AS order_for_claims, pt.Description AS policy_type_desc,
       pi.Inactive AS inactive, pi.InsCardEffectiveDate AS effective_date, pi.InsCardTerminationDate AS termination_date,
       pi.LastModified AS last_modified, pi.InsuredId AS member_id, pi.GroupId AS group_number,
       CAST(pi.Notes AS nvarchar(max)) AS notes, pi.InsuredSameAsPatient AS insured_same_as_patient,
       pi.InsuredSameAsGuarantor AS insured_same_as_guarantor, rel.Description AS rel_to_insured_desc,
       pi.Last AS insured_last_name, pi.First AS insured_first_name, pi.Middle AS insured_middle_name,
       pi.Suffix AS insured_suffix, pi.Sex AS insured_sex, pi.Birthdate AS insured_birthdate, pi.SSN AS insured_ssn,
       pi.Address1 AS insured_address1, pi.Address2 AS insured_address2, pi.City AS insured_city,
       pi.State AS insured_state, pi.Zip AS insured_zip
  FROM $(SRC_DB).dbo.PatientInsurance pi
  LEFT JOIN $(SRC_DB).dbo.MedLists pt  ON pt.MedListsId  = pi.InsurancePolicyTypesMId
  LEFT JOIN $(SRC_DB).dbo.MedLists rel ON rel.MedListsId = pi.PatRelToInsuredMId;
GO
CREATE OR ALTER VIEW src.carrier AS
SELECT ic.InsuranceCarriersId AS carrier_id, ic.Name AS name, ic.ECSPayorId AS payer_id, ic.Address1 AS address1,
       ic.Address2 AS address2, ic.City AS city, ic.State AS state, ic.Zip AS zip
  FROM $(SRC_DB).dbo.InsuranceCarriers ic;
GO
CREATE OR ALTER VIEW src.appointment AS
SELECT a.AppointmentsId AS appointments_id, a.OwnerId AS patient_profile_id, a.ApptKind AS appt_kind,
       a.Canceled AS canceled, a.ApptStart AS appt_start, a.ApptStop AS appt_stop, a.Duration AS duration,
       a.FacilityId AS facility_id, fac.ListName AS facility_name, CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END AS provider_id,
       prv.ListName AS provider_name, a.ApptTypeId AS appt_type_id, COALESCE(t.Name, a.Type) AS appt_type_name,
       t.Duration AS appt_type_duration, CAST(a.Notes AS nvarchar(max)) AS notes
  FROM $(SRC_DB).dbo.Appointments a
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility fac ON fac.DoctorFacilityId = a.FacilityId
  -- a PM Resource (Type 6: VFT OCT, infusion chairs, EEG, Injections) is the calendar, not the doctor (ONA lead 12/11)
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility res ON res.DoctorFacilityId = a.ResourceId
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility prv ON prv.DoctorFacilityId = CASE WHEN res.Type = 6 THEN a.ResourceId ELSE COALESCE(a.DoctorId, a.ResourceId) END
  LEFT JOIN $(SRC_DB).dbo.ApptType t ON t.ApptTypeId = a.ApptTypeId;
GO
CREATE OR ALTER VIEW src.provider AS
SELECT df.DoctorFacilityId AS provider_id, df.Type AS df_type,
       CASE df.Type WHEN 1 THEN 'Doctor' WHEN 2 THEN 'Facility' WHEN 3 THEN 'Referring doctor' WHEN 5 THEN 'Company'
                    WHEN 6 THEN 'Resource' WHEN 7 THEN 'Other provider' ELSE 'Type ' + CAST(df.Type AS varchar(5)) END AS type_desc,
       df.Inactive AS inactive, df.ListName AS list_name, df.Prefix AS prefix, df.First AS first_name, df.Middle AS middle_name,
       df.Last AS last_name, df.Suffix AS suffix, df.OrgName AS org_name, df.NPI AS npi, sp.Description AS specialty_desc
  FROM $(SRC_DB).dbo.DoctorFacility df
  LEFT JOIN $(SRC_DB).dbo.MedLists sp ON sp.MedListsId = df.SpecialtyMId;
GO
CREATE OR ALTER VIEW src.visit AS
SELECT v.PatientVisitId AS patient_visit_id, v.PatientProfileId AS patient_profile_id, v.Visit AS visit_date,
       v.TicketNumber AS ticket_number, v.Description AS description, v.DoctorId AS doctor_id, v.FacilityId AS facility_id,
       v.CompanyId AS company_id, v.ReferringDoctorId AS referring_doctor_id, doc.ListName AS doctor_name,
       fac.ListName AS facility_name, comp.ListName AS company_name, ref.ListName AS referring_name, ref.NPI AS referring_npi,
       fc.Description AS financial_class_desc, ic.Name AS primary_carrier_name
  FROM $(SRC_DB).dbo.PatientVisit v
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility doc  ON doc.DoctorFacilityId  = v.DoctorId
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility fac  ON fac.DoctorFacilityId  = v.FacilityId
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility comp ON comp.DoctorFacilityId = v.CompanyId
  LEFT JOIN $(SRC_DB).dbo.DoctorFacility ref  ON ref.DoctorFacilityId  = v.ReferringDoctorId
  LEFT JOIN $(SRC_DB).dbo.MedLists fc ON fc.MedListsId = v.FinancialClassMId
  LEFT JOIN $(SRC_DB).dbo.InsuranceCarriers ic ON ic.InsuranceCarriersId = v.PrimaryInsuranceCarriersId;
GO
CREATE OR ALTER VIEW src.visit_diag AS
SELECT d.PatientVisitDiagsId AS visit_diag_id, d.PatientVisitId AS patient_visit_id, d.ListOrder AS list_order,
       d.Code AS code, d.ICD9Code AS icd9_code, d.Description AS description
  FROM $(SRC_DB).dbo.PatientVisitDiags d;
GO
CREATE OR ALTER VIEW src.visit_proc AS
SELECT p.PatientVisitProcsId AS visit_proc_id, p.PatientVisitId AS patient_visit_id, p.ListOrder AS list_order,
       p.CPTCode AS cpt_code, p.Code AS code, p.Description AS description, m1.Code AS modifier1, m2.Code AS modifier2,
       m3.Code AS modifier3, m4.Code AS modifier4, p.Units AS units, p.DateOfServiceFrom AS service_date,
       p.TotalFee AS total_fee, p.Voided AS voided, p.VoidedParentId AS voided_parent_id
  FROM $(SRC_DB).dbo.PatientVisitProcs p
  LEFT JOIN $(SRC_DB).dbo.MedLists m1 ON m1.MedListsId = p.Modifier1MId
  LEFT JOIN $(SRC_DB).dbo.MedLists m2 ON m2.MedListsId = p.Modifier2MId
  LEFT JOIN $(SRC_DB).dbo.MedLists m3 ON m3.MedListsId = p.Modifier3MId
  LEFT JOIN $(SRC_DB).dbo.MedLists m4 ON m4.MedListsId = p.Modifier4MId;
GO
