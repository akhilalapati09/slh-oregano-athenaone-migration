/* 40_dq - DATA QUALITY checks on the included records. Results go to etl.dq_result; a failed BLOCKING check stops
   the run before any file is written. Crosswalk checks become blocking for the go-live run ($(XW_BLOCKING) = 1). */
DELETE etl.dq_result WHERE run_id = $(RUN_ID);

INSERT etl.dq_result (run_id, check_id, description, actual, threshold, blocking, passed)
SELECT $(RUN_ID), c.check_id, c.description, c.actual, 0, c.blocking, CASE WHEN c.actual <= 0 THEN 1 ELSE 0 END
FROM (
  SELECT 'DQ-01' AS check_id, 'Duplicate patient match key (Client Record Number) among included patients' AS description,
         (SELECT COUNT(*) FROM (SELECT client_record_number FROM xform.patient WHERE include_flag = 1
                                GROUP BY client_record_number HAVING COUNT(*) > 1) d) AS actual, CAST(1 AS bit) AS blocking
  UNION ALL
  SELECT 'DQ-02', 'Included patients without Client Record Number',
         (SELECT COUNT(*) FROM xform.patient WHERE include_flag = 1 AND NULLIF(LTRIM(client_record_number), '') IS NULL), 1
  UNION ALL
  SELECT 'DQ-03', 'Included patients missing last name, first name or DOB',
         (SELECT COUNT(*) FROM xform.patient WHERE include_flag = 1 AND (last_name IS NULL OR first_name IS NULL OR dob IS NULL)), 0
  UNION ALL
  SELECT 'DQ-04', 'More than one included policy per patient per insurance type',
         (SELECT COUNT(*) FROM (SELECT patient_profile_id, insurance_type FROM xform.policy WHERE include_flag = 1
                                GROUP BY patient_profile_id, insurance_type HAVING COUNT(*) > 1) d), 1
  UNION ALL
  SELECT 'DQ-05', 'Included appointments with an unmapped department',
         (SELECT COUNT(*) FROM xform.appointment WHERE include_flag = 1 AND department_mapped = 0), $(XW_BLOCKING)
  UNION ALL
  SELECT 'DQ-06', 'Included appointments with an unmapped provider',
         (SELECT COUNT(*) FROM xform.appointment WHERE include_flag = 1 AND provider_name_mapped = 0), $(XW_BLOCKING)
  UNION ALL
  SELECT 'DQ-07', 'Included appointments with an unmapped appointment type',
         (SELECT COUNT(*) FROM xform.appointment WHERE include_flag = 1 AND appointment_type_mapped = 0), $(XW_BLOCKING)
  UNION ALL
  SELECT 'DQ-08', 'Included policies without an athena Insurance Package ID (lower athena match rate)',
         (SELECT COUNT(*) FROM xform.policy WHERE include_flag = 1 AND carrier_package_mapped = 0), 0
  UNION ALL
  SELECT 'DQ-09', 'Included appointments without date, time or duration',
         (SELECT COUNT(*) FROM xform.appointment WHERE include_flag = 1
             AND (appointment_date IS NULL OR start_time IS NULL OR ISNULL(duration, 0) <= 0)), 0
  UNION ALL
  SELECT 'DQ-10', 'Providers on future appointments without an athena provider',
         (SELECT COUNT(*) FROM xform.provider WHERE appointments_future > 0 AND athena_provider IS NULL), $(XW_BLOCKING)
  UNION ALL
  SELECT 'DQ-11', 'Included encounters with an unmapped rendering provider (history file, informational)',
         (SELECT COUNT(*) FROM xform.encounter WHERE include_flag = 1 AND rendering_provider_mapped = 0), 0
  UNION ALL
  SELECT 'DQ-12', 'Included encounters with no diagnosis and no procedure (informational)',
         (SELECT COUNT(*) FROM xform.encounter WHERE include_flag = 1 AND diagnosis_count = 0 AND procedure_count = 0), 0
  UNION ALL
  SELECT 'DQ-13', 'EHR MRN crosswalk file not loaded (1 = missing; Clientrecordnumber file gets no EHR rows)',
         CASE WHEN EXISTS (SELECT 1 FROM ref.ehr_mrn) THEN 0 ELSE 1 END, 0
  UNION ALL
  SELECT 'DQ-14', 'Included patients with no EHR chart linked (no EHR MRN in athena)',
         (SELECT COUNT(*) FROM xform.client_record_number c JOIN xform.patient p ON p.patient_profile_id = c.patient_profile_id
           WHERE p.include_flag = 1 AND c.record_seq = 2 AND c.exclude_reason = 'no EHR chart linked'), 0
  UNION ALL
  SELECT 'DQ-15', 'Included patients linked to 2+ EHR charts (EHR MRN left out - review duplicates)',
         (SELECT COUNT(*) FROM xform.client_record_number WHERE record_seq = 2 AND exclude_reason LIKE 'linked to %'), 0
  UNION ALL
  SELECT 'DQ-16', 'EHR MRN used by more than one included patient',
         (SELECT COUNT(*) FROM (SELECT ehr_mrn FROM xform.client_record_number WHERE include_flag = 1 AND record_seq = 2
                                GROUP BY ehr_mrn HAVING COUNT(*) > 1) d), 0
) c;

UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM etl.dq_result WHERE run_id = $(RUN_ID)) WHERE run_id = $(RUN_ID) AND step = '40_dq';
IF EXISTS (SELECT 1 FROM etl.dq_result WHERE run_id = $(RUN_ID) AND blocking = 1 AND passed = 0)
  THROW 50040, 'Blocking data-quality check failed - see etl.dq_result for this run. No files were written.', 1;
