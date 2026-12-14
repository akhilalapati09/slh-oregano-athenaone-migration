-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts and labels only - no patient data. Each statement is one report: P9A..P9C (file name prefix + letter).
-- P9 (after P8): PM does not use PatientRelationship.IsGuardian / IsEmergencyContact (NULL almost everywhere); the role is in
-- Type (2, 3, 4 ~ 108k rows each, 5 ~ 7k). Which Type is the emergency contact / guardian / next of kin? And which carrier
-- field holds the payer id (ECSPayorId is blank everywhere)?
-- P9A: per Type - link rows, rows whose contact has a last name, a first name, a phone, and distinct relationship labels.
WITH r AS (
  SELECT r.Type,
         CASE WHEN NULLIF(LTRIM(RTRIM(pc.Last)), '') IS NOT NULL THEN 1 ELSE 0 END AS has_last,
         CASE WHEN NULLIF(LTRIM(RTRIM(pc.First)), '') IS NOT NULL THEN 1 ELSE 0 END AS has_first,
         CASE WHEN NULLIF(LTRIM(RTRIM(pc.Phone1)), '') IS NOT NULL OR NULLIF(LTRIM(RTRIM(pc.Phone2)), '') IS NOT NULL
                OR NULLIF(LTRIM(RTRIM(pc.Phone3)), '') IS NOT NULL THEN 1 ELSE 0 END AS has_num,
         CASE WHEN pc.PatientContactsId IS NOT NULL THEN 1 ELSE 0 END AS in_contacts,
         r.RelationshipTypeMId, r.ListOrder
    FROM dbo.PatientRelationship r
    LEFT JOIN dbo.PatientContacts pc ON pc.PatientContactsId = r.RelatedPartyId)
SELECT Type AS relationship_type, COUNT(*) AS link_rows, SUM(in_contacts) AS in_patient_contacts, SUM(has_last) AS with_last_name,
       SUM(has_first) AS with_first_name, SUM(has_num) AS with_a_number, COUNT(DISTINCT RelationshipTypeMId) AS relationship_labels,
       MIN(ListOrder) AS min_list_order, MAX(ListOrder) AS max_list_order
  FROM r
 GROUP BY Type
 ORDER BY Type;
-- P9B: per Type, the relationship labels (MedLists description of RelationshipTypeMId) and the Description column, top counts.
SELECT r.Type AS relationship_type, ISNULL(rt.Description, '(blank)') AS relationship_label,
       ISNULL(NULLIF(LTRIM(RTRIM(r.Description)), ''), '(blank)') AS link_description, COUNT(*) AS link_rows
  FROM dbo.PatientRelationship r
  LEFT JOIN dbo.MedLists rt ON rt.MedListsId = r.RelationshipTypeMId
 GROUP BY r.Type, rt.Description, NULLIF(LTRIM(RTRIM(r.Description)), '')
HAVING COUNT(*) >= 20
 ORDER BY r.Type, link_rows DESC;
-- P9C: the carriers of active policies - how many carriers / policies have each payer-like field filled.
WITH c AS (
  SELECT ic.InsuranceCarriersId AS id,
         CASE WHEN NULLIF(LTRIM(RTRIM(ic.ECSPayorId)), '') IS NOT NULL THEN 1 ELSE 0 END AS ecs,
         CASE WHEN NULLIF(LTRIM(RTRIM(ic.ELIPayorId)), '') IS NOT NULL THEN 1 ELSE 0 END AS eli,
         CASE WHEN NULLIF(LTRIM(RTRIM(ic.OtherPayerIdNumber)), '') IS NOT NULL THEN 1 ELSE 0 END AS other_id,
         CASE WHEN NULLIF(LTRIM(RTRIM(ic.ECSClaimOfficeNumber)), '') IS NOT NULL THEN 1 ELSE 0 END AS claim_office,
         CASE WHEN EXISTS (SELECT 1 FROM dbo.PayorTable pt WHERE pt.InsuranceCarriersId = ic.InsuranceCarriersId
                              AND NULLIF(LTRIM(RTRIM(pt.Payor)), '') IS NOT NULL) THEN 1 ELSE 0 END AS payor_table,
         CASE WHEN ic.MasterInsuranceCarriersId IS NOT NULL THEN 1 ELSE 0 END AS has_master,
         CASE WHEN ISNULL(ic.Inactive, 0) <> 0 THEN 1 ELSE 0 END AS carrier_inactive
    FROM dbo.InsuranceCarriers ic
   WHERE EXISTS (SELECT 1 FROM dbo.PatientInsurance pi WHERE pi.InsuranceCarriersId = ic.InsuranceCarriersId
                    AND ISNULL(pi.Inactive, 0) = 0)),
p AS (
  SELECT c.*, (SELECT COUNT(*) FROM dbo.PatientInsurance pi WHERE pi.InsuranceCarriersId = c.id AND ISNULL(pi.Inactive, 0) = 0)
           AS policies
    FROM c)
SELECT m.field, SUM(m.hit) AS carriers_filled, SUM(m.hit * p.policies) AS active_policies_filled,
       COUNT(*) AS carriers_in_use, SUM(p.policies) AS active_policies
  FROM p
 CROSS APPLY (VALUES ('ECSPayorId', p.ecs), ('ELIPayorId', p.eli), ('OtherPayerIdNumber', p.other_id),
                     ('ECSClaimOfficeNumber', p.claim_office), ('PayorTable.Payor', p.payor_table),
                     ('MasterInsuranceCarriersId', p.has_master), ('carrier inactive', p.carrier_inactive)) m(field, hit)
 GROUP BY m.field
 ORDER BY m.field;
