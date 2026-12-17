-- PM (athenaPractice, SQL Server) report queries for the sync agent's signed query pack (source pm, agent 2.4.0+). READ ONLY.
-- Counts and names only - no patient data. Each statement is one report: P8A..P8D (file name prefix + letter).
-- P8 (after P7): (1) emergency contact and guardian were empty for EVERY patient in the run 18 file and P7I found none:
-- our rule takes PatientRelationship Type 5 with IsGuardian / IsEmergencyContact = 'Y'. Is that wrong or is PM empty?
-- (2) InsuranceCarriers.ECSPayorId is blank for every carrier of the 116,163 policies we send: where is the payer id?
-- P8A: PatientRelationship by Type, the two flags and the related-party kind, with counts (values only).
SELECT r.Type AS relationship_type, ISNULL(CAST(r.IsGuardian AS varchar(10)), '(null)') AS is_guardian,
       ISNULL(CAST(r.IsEmergencyContact AS varchar(10)), '(null)') AS is_emergency_contact,
       CASE WHEN pc.PatientContactsId IS NOT NULL THEN 'PatientContacts' ELSE 'other / none' END AS related_party,
       COUNT(*) AS link_rows, COUNT(DISTINCT r.PatientProfileId) AS patients
  FROM dbo.PatientRelationship r
  LEFT JOIN dbo.PatientContacts pc ON pc.PatientContactsId = r.RelatedPartyId
 GROUP BY r.Type, r.IsGuardian, r.IsEmergencyContact, CASE WHEN pc.PatientContactsId IS NOT NULL THEN 'PatientContacts' ELSE 'other / none' END
 ORDER BY link_rows DESC;
-- P8B: the columns of PatientRelationship and PatientContacts (names and types only).
SELECT t.name AS table_name, c.column_id, c.name AS column_name, ty.name AS data_type
  FROM sys.columns c
  JOIN sys.tables t ON t.object_id = c.object_id
  JOIN sys.types ty ON ty.user_type_id = c.user_type_id
 WHERE t.name IN ('PatientRelationship', 'PatientContacts')
 ORDER BY t.name, c.column_id;
-- P8C: every PM column whose name mentions emergency / guardian / contact / next of kin, outside the two tables above.
SELECT t.name AS table_name, c.name AS column_name, ty.name AS data_type
  FROM sys.columns c
  JOIN sys.tables t ON t.object_id = c.object_id
  JOIN sys.types ty ON ty.user_type_id = c.user_type_id
 WHERE (c.name LIKE '%emerg%' OR c.name LIKE '%guardian%' OR c.name LIKE '%kin%' OR c.name LIKE '%contact%')
   AND t.name NOT IN ('PatientRelationship', 'PatientContacts')
 ORDER BY t.name, c.column_id;
-- P8D: the columns of InsuranceCarriers and of any table whose name mentions payer / payor (names and types only).
SELECT t.name AS table_name, c.column_id, c.name AS column_name, ty.name AS data_type
  FROM sys.columns c
  JOIN sys.tables t ON t.object_id = c.object_id
  JOIN sys.types ty ON ty.user_type_id = c.user_type_id
 WHERE t.name = 'InsuranceCarriers' OR t.name LIKE '%payer%' OR t.name LIKE '%payor%'
 ORDER BY t.name, c.column_id;
