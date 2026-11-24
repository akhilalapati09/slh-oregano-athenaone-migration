/* 35_issues - the DEBUGGING HUB. One row per value a rule blanked or could not map, for included records.
   'blanked'  = PM had a value, the rule produced nothing (e.g. invalid phone, placeholder SSN, unknown code)
   'unmapped' = crosswalk field with no athena value yet (the PM name is passed through)
   Rule statistics per run are summarised into etl.rule_stat. */
DROP TABLE IF EXISTS xform.issue;
CREATE TABLE xform.issue (
  entity     varchar(30)   NOT NULL,     -- patient | policy | appointment | encounter
  record_key bigint        NOT NULL,     -- patient_profile_id | patient_insurance_id | appointments_id | patient_visit_id
  field      varchar(80)   NOT NULL,
  rule_id    varchar(40)   NOT NULL,
  outcome    varchar(20)   NOT NULL,     -- blanked | unmapped
  src_value  nvarchar(200) NULL);

INSERT xform.issue
SELECT 'patient', p.patient_profile_id, v.field, v.rule_id, 'blanked', LEFT(v.src, 200)
  FROM xform.patient p
 CROSS APPLY (VALUES ('legal_sex', 'R-SEX', p.legal_sex_src, p.legal_sex),
                     ('ssn', 'R-SSN', p.ssn_src, p.ssn),
                     ('state', 'R-STATE', p.state_src, p.state),
                     ('zip', 'R-ZIP', p.zip_src, p.zip),
                     ('home_phone', 'R-PHONE', p.home_phone_src, p.home_phone),
                     ('work_phone', 'R-PHONE', p.work_phone_src, p.work_phone),
                     ('mobile_phone', 'R-PHONE', p.mobile_phone_src, p.mobile_phone),
                     ('contact_preference', 'R-CONTACT-PREF', p.contact_preference_src, p.contact_preference),
                     ('sexual_orientation', 'R-SEX-ORIENT', p.sexual_orientation_src, p.sexual_orientation),
                     ('gender_identity', 'R-GENDER-ID', p.gender_identity_src, p.gender_identity),
                     ('preferred_pronouns', 'R-PRONOUN', p.preferred_pronouns_src, p.preferred_pronouns),
                     ('marital_status', 'R-MARITAL', p.marital_status_src,
                      CASE WHEN p.marital_status <> 'U' OR p.marital_status_src LIKE 'Unk%' THEN p.marital_status END),
                     ('patient_status', 'R-PAT-STATUS', p.patient_status_src, p.patient_status),
                     ('guarantor_ssn', 'R-SSN', p.guarantor_ssn_src, p.guarantor_ssn)) v(field, rule_id, src, val)
 WHERE p.include_flag = 1 AND NULLIF(LTRIM(RTRIM(v.src)), '') IS NOT NULL AND v.val IS NULL;

INSERT xform.issue
SELECT 'patient', p.patient_profile_id, v.field, v.rule_id, 'unmapped', LEFT(v.src, 200)
  FROM xform.patient p
 CROSS APPLY (VALUES ('primary_department', 'R-XW-DEPARTMENT', p.primary_department_src, p.primary_department_mapped),
                     ('usual_provider', 'R-XW-PROVIDER', p.usual_provider_src, p.usual_provider_mapped)) v(field, rule_id, src, mapped)
 WHERE p.include_flag = 1 AND v.mapped = 0;

INSERT xform.issue
SELECT 'policy', p.patient_insurance_id, v.field, v.rule_id, v.outcome, LEFT(v.src, 200)
  FROM xform.policy p
 CROSS APPLY (VALUES ('policy_holder_ssn', 'R-SSN', 'blanked', p.policy_holder_ssn_src,
                      CASE WHEN p.policy_holder_ssn IS NULL THEN 0 ELSE 1 END),
                     ('athena_insurance_package_id', 'R-XW-CARRIER', 'unmapped', p.carrier_package_src,
                      CAST(p.carrier_package_mapped AS int))) v(field, rule_id, outcome, src, ok)
 WHERE p.include_flag = 1 AND NULLIF(LTRIM(RTRIM(v.src)), '') IS NOT NULL AND v.ok = 0;

INSERT xform.issue
SELECT 'appointment', a.appointments_id, v.field, v.rule_id, 'unmapped', LEFT(v.src, 200)
  FROM xform.appointment a
 CROSS APPLY (VALUES ('department', 'R-XW-DEPARTMENT', a.department_src, a.department_mapped),
                     ('provider_name', 'R-XW-PROVIDER', a.provider_name_src, a.provider_name_mapped),
                     ('appointment_type', 'R-XW-APPT-TYPE', a.appointment_type_src, a.appointment_type_mapped)) v(field, rule_id, src, mapped)
 WHERE a.include_flag = 1 AND v.mapped = 0;

INSERT xform.issue
SELECT 'encounter', e.patient_visit_id, v.field, v.rule_id, 'unmapped', LEFT(v.src, 200)
  FROM xform.encounter e
 CROSS APPLY (VALUES ('department', 'R-XW-DEPARTMENT', e.department_src, e.department_mapped),
                     ('rendering_provider', 'R-XW-PROVIDER', e.rendering_provider_src, e.rendering_provider_mapped)) v(field, rule_id, src, mapped)
 WHERE e.include_flag = 1 AND v.mapped = 0;

CREATE INDEX ix_issue ON xform.issue (entity, field, rule_id) INCLUDE (record_key);

DELETE etl.rule_stat WHERE run_id = $(RUN_ID);
INSERT etl.rule_stat (run_id, entity, field, rule_id, outcome, records)
SELECT $(RUN_ID), entity, field, rule_id, outcome, COUNT(*) FROM xform.issue GROUP BY entity, field, rule_id, outcome;
INSERT etl.rule_stat (run_id, entity, field, rule_id, outcome, records)
SELECT $(RUN_ID), 'patient', '(record)', 'R-INCLUDE', COALESCE(exclude_reason, 'included'), COUNT(*)
  FROM xform.patient GROUP BY exclude_reason
UNION ALL
SELECT $(RUN_ID), 'policy', '(record)', 'R-INCLUDE', COALESCE(exclude_reason, 'included'), COUNT(*)
  FROM xform.policy GROUP BY exclude_reason
UNION ALL
SELECT $(RUN_ID), 'appointment', '(record)', 'R-INCLUDE', COALESCE(exclude_reason, 'included'), COUNT(*)
  FROM xform.appointment GROUP BY exclude_reason
UNION ALL
SELECT $(RUN_ID), 'encounter', '(record)', 'R-INCLUDE', COALESCE(exclude_reason, 'included'), COUNT(*)
  FROM xform.encounter GROUP BY exclude_reason
UNION ALL
SELECT $(RUN_ID), 'provider', '(record)', 'R-XW-PROVIDER', CASE WHEN athena_provider IS NULL THEN 'unmapped' ELSE 'mapped' END, COUNT(*)
  FROM xform.provider GROUP BY CASE WHEN athena_provider IS NULL THEN 'unmapped' ELSE 'mapped' END;

UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM xform.issue) WHERE run_id = $(RUN_ID) AND step = '35_issues';
