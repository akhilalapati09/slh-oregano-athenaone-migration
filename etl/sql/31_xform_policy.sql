/* 31_xform_policy - PROCESSING for Patientinsurance. One row per PM policy (included or not, with the reason).
   athena takes one active policy per patient per type: the most recently modified wins (R-INS-DEDUP). */
DROP TABLE IF EXISTS xform.policy;

WITH typed AS (
  SELECT po.*,
         CASE WHEN po.policy_type_desc LIKE '%Mental%' THEN 'Mental'
              WHEN po.policy_type_desc LIKE '%Dental%' THEN 'Dental'
              WHEN po.order_for_claims = 1 THEN 'Primary'
              WHEN po.order_for_claims = 2 THEN 'Secondary' END AS ins_type
    FROM src.policy po),
excl AS (
  SELECT t.*,
         CASE WHEN ISNULL(t.inactive, 0) <> 0 THEN 'inactive policy'
              WHEN t.termination_date < CAST(GETDATE() AS date) THEN 'policy terminated'
              WHEN t.ins_type IS NULL THEN 'tertiary or unknown order (athena imports primary/secondary only)'
              WHEN NOT EXISTS (SELECT 1 FROM src.carrier c WHERE c.carrier_id = t.carrier_id) THEN 'carrier not found' END
           AS policy_exclusion
    FROM typed t),
ranked AS (
  SELECT t.*,
         ROW_NUMBER() OVER (PARTITION BY t.patient_profile_id, CASE WHEN t.policy_exclusion IS NULL THEN t.ins_type END
                            ORDER BY CASE WHEN t.policy_exclusion IS NULL THEN 0 ELSE 1 END, t.last_modified DESC,
                                     t.patient_insurance_id DESC) AS rn
    FROM excl t)
SELECT
  r.patient_insurance_id, r.patient_profile_id,
  CAST(CASE WHEN r.policy_exclusion IS NULL AND r.rn = 1 AND pt.include_flag = 1 THEN 1 ELSE 0 END AS bit) AS include_flag,
  COALESCE(r.policy_exclusion,
           CASE WHEN pt.patient_profile_id IS NULL THEN 'patient not found' END,
           CASE WHEN r.rn > 1 THEN 'older duplicate of the same type (newer policy kept)' END,
           CASE WHEN pt.include_flag = 0 THEN 'patient excluded: ' + pt.exclude_reason END) AS exclude_reason,
  -- patient (same values as Demographicsmatch)
  pt.last_name, pt.first_name, pt.middle_name, pt.legal_sex, pt.dob, pt.ssn, pt.home_phone, pt.work_phone, pt.mobile_phone,
  pt.address, pt.address_line_2, pt.city, pt.state, pt.zip, pt.record_number_category, pt.client_record_number,
  -- policy
  CONCAT(r.policy_type_desc, ' / order ', r.order_for_claims) AS insurance_type_src, r.ins_type AS insurance_type,
  c.name AS carrier_package_src, NULLIF(LTRIM(RTRIM(xc.athena_value)), N'') AS athena_insurance_package_id,
  CAST(CASE WHEN NULLIF(LTRIM(RTRIM(xc.athena_value)), N'') IS NOT NULL THEN 1 ELSE 0 END AS bit) AS carrier_package_mapped,
  xform.fn_text(c.payer_id, 200) AS insurance_company_id,
  xform.fn_text(c.address1, 100) AS insurance_company_address_1, xform.fn_text(c.address2, 100) AS insurance_company_address_2,
  xform.fn_text(c.city, 30) AS insurance_company_city, xform.fn_state(c.state) AS insurance_company_state,
  xform.fn_zip(c.zip) AS insurance_company_zip, xform.fn_text(c.name, 200) AS insurance_plan_name,
  CAST(c.carrier_id AS varchar(20)) AS insurance_plan_id,
  xform.fn_text(r.member_id, 25) AS insurance_member_id, xform.fn_text(r.group_number, 30) AS policy_group_number,
  xform.fn_mdy(r.effective_date) AS policy_issue_date, xform.fn_mdy(r.termination_date) AS policy_expiration_date,
  xform.fn_notes(r.notes, 1000) AS policy_notes,
  r.rel_to_insured_desc AS relationship_to_policy_holder_src, rel.relationship AS relationship_to_policy_holder,
  -- policy holder: the guarantor when the policy says insured = guarantor, else the insured fields on the policy
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_text(COALESCE(gh.last_name, r.insured_last_name), 100) END AS policy_holder_last_name,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_text(COALESCE(gh.first_name, r.insured_first_name), 35) END AS policy_holder_first_name,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_text(COALESCE(gh.middle_name, r.insured_middle_name), 25) END AS policy_holder_middle_initial,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_text(COALESCE(gh.suffix, r.insured_suffix), 10) END AS policy_holder_suffix,
  CASE WHEN rel.relationship <> 'Self' AND COALESCE(gh.sex, r.insured_sex) IN ('M', 'F') THEN COALESCE(gh.sex, r.insured_sex) END AS policy_holder_sex,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_mdy(COALESCE(gh.birthdate, r.insured_birthdate)) END AS policy_holder_dob,
  CASE WHEN rel.relationship <> 'Self' THEN COALESCE(gh.ssn, r.insured_ssn) END AS policy_holder_ssn_src,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_ssn(COALESCE(gh.ssn, r.insured_ssn)) END AS policy_holder_ssn,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_text(COALESCE(gh.address1, r.insured_address1), 100) END AS policy_holder_address,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_text(COALESCE(gh.address2, r.insured_address2), 100) END AS policy_holder_address_line_2,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_text(COALESCE(gh.city, r.insured_city), 30) END AS policy_holder_city,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_state(COALESCE(gh.state, r.insured_state)) END AS policy_holder_state,
  CASE WHEN rel.relationship <> 'Self' THEN xform.fn_zip(COALESCE(gh.zip, r.insured_zip)) END AS policy_holder_zip,
  'N' AS cancel_yn
INTO xform.policy
FROM ranked r
LEFT JOIN xform.patient pt ON pt.patient_profile_id = r.patient_profile_id
LEFT JOIN src.carrier c    ON c.carrier_id = r.carrier_id
LEFT JOIN ref.crosswalk xc ON xc.xw = 'carrier_package' AND xc.pm_value = LTRIM(RTRIM(c.name))
LEFT JOIN src.patient sp   ON sp.patient_profile_id = r.patient_profile_id
LEFT JOIN src.guarantor gh ON gh.guarantor_id = sp.guarantor_id AND ISNULL(r.insured_same_as_guarantor, 0) <> 0
CROSS APPLY (SELECT CASE
       WHEN ISNULL(r.insured_same_as_patient, 0) <> 0 OR r.rel_to_insured_desc LIKE 'Self%' THEN 'Self'
       WHEN r.rel_to_insured_desc IN ('Spouse', 'Child', 'Other', 'Grandparent', 'Grandchild', 'Nephew or Niece', 'Foster Child',
                                      'Ward', 'Stepson or Stepdaughter', 'Employee', 'Unknown', 'Significant Other', 'Mother',
                                      'Father', 'Emancipated Minor', 'Life Partner', 'Parent', 'Stepparent', 'Sibling',
                                      'Aunt or Uncle') THEN r.rel_to_insured_desc
       WHEN r.rel_to_insured_desc LIKE '%Spouse%' OR r.rel_to_insured_desc LIKE '%Husband%' OR r.rel_to_insured_desc LIKE '%Wife%' THEN 'Spouse'
       WHEN r.rel_to_insured_desc LIKE 'Grand%child%' OR r.rel_to_insured_desc LIKE 'Grand%son%'
         OR r.rel_to_insured_desc LIKE 'Grand%daughter%' THEN 'Grandchild'
       WHEN r.rel_to_insured_desc LIKE 'Grand%' THEN 'Grandparent'
       WHEN r.rel_to_insured_desc LIKE 'Step%' THEN 'Stepson or Stepdaughter'
       WHEN r.rel_to_insured_desc LIKE '%Child%' OR r.rel_to_insured_desc LIKE 'Son%' OR r.rel_to_insured_desc LIKE 'Daughter%' THEN 'Child'
       WHEN r.rel_to_insured_desc LIKE '%Employ%' THEN 'Employee'
       WHEN r.rel_to_insured_desc LIKE '%Partner%' THEN 'Life Partner'
       WHEN r.rel_to_insured_desc IS NOT NULL THEN 'Other'
       WHEN ISNULL(r.insured_same_as_guarantor, 0) <> 0 AND ISNULL(sp.patient_same_as_guarantor, 0) <> 0 THEN 'Self'
       ELSE 'Unknown' END AS relationship) rel;

ALTER TABLE xform.policy ADD CONSTRAINT pk_xform_policy PRIMARY KEY (patient_insurance_id);
UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM xform.policy) WHERE run_id = $(RUN_ID) AND step = '31_xform_policy';
