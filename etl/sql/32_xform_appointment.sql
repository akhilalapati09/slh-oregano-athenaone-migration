/* 32_xform_appointment - PROCESSING for Appointment. One row per PM appointment (included or not, with the reason).
   Included = patient appointment (ApptKind 1), not canceled, starting on/after the cut-off date
   ($(FROM_DATE); default 1900-01-01 = all appointments, past + future). */
DROP TABLE IF EXISTS xform.appointment;

SELECT
  a.appointments_id, a.patient_profile_id,
  CAST(CASE WHEN x.reason IS NULL THEN 1 ELSE 0 END AS bit) AS include_flag, x.reason AS exclude_reason,
  pt.last_name, pt.first_name, pt.middle_name, pt.legal_sex, pt.dob, pt.ssn, pt.address, pt.address_line_2, pt.city,
  pt.state, pt.zip, pt.country, pt.home_phone, pt.work_phone, pt.mobile_phone,
  a.facility_name AS department_src,
  COALESCE(xd.athena_value, a.facility_name) AS department,
  CAST(CASE WHEN a.facility_name IS NULL OR xd.athena_value IS NOT NULL THEN 1 ELSE 0 END AS bit) AS department_mapped,
  a.provider_name AS provider_name_src,
  COALESCE(xp.athena_value, a.provider_name) AS provider_name,
  CAST(CASE WHEN a.provider_name IS NULL OR xp.athena_value IS NOT NULL THEN 1 ELSE 0 END AS bit) AS provider_name_mapped,
  a.appt_type_name AS appointment_type_src,
  COALESCE(xt.athena_value, a.appt_type_name) AS appointment_type,
  CAST(CASE WHEN a.appt_type_name IS NULL OR xt.athena_value IS NOT NULL THEN 1 ELSE 0 END AS bit) AS appointment_type_mapped,
  xform.fn_mdy(a.appt_start) AS appointment_date,
  CONVERT(varchar(5), a.appt_start, 108) AS start_time,
  COALESCE(NULLIF(a.duration, 0), DATEDIFF(MINUTE, a.appt_start, a.appt_stop), a.appt_type_duration) AS duration,
  xform.fn_notes(a.notes, 4000) AS notes,
  pt.record_number_category, pt.client_record_number,
  'N' AS show_notes_on_schedule,
  CAST(CASE WHEN a.appt_start >= CAST('$(TODAY)' AS date) THEN 1 ELSE 0 END AS bit) AS is_future,   -- future vs history file
  a.provider_id AS provider_id_src, a.appt_start AS appt_start_src
INTO xform.appointment
FROM src.appointment a
LEFT JOIN xform.patient pt ON pt.patient_profile_id = a.patient_profile_id
LEFT JOIN ref.crosswalk xd ON xd.xw = 'department' AND xd.pm_value = LTRIM(RTRIM(a.facility_name))
LEFT JOIN ref.crosswalk xp ON xp.xw = 'provider'   AND xp.pm_value = LTRIM(RTRIM(a.provider_name))
LEFT JOIN ref.crosswalk xt ON xt.xw = 'appt_type'  AND xt.pm_value = LTRIM(RTRIM(a.appt_type_name))
CROSS APPLY (SELECT CASE WHEN ISNULL(a.appt_kind, 0) <> 1 THEN 'not a patient appointment'
                         WHEN ISNULL(a.canceled, 0) <> 0 THEN 'canceled'
                         WHEN a.appt_start < CAST('$(FROM_DATE)' AS date) THEN 'before cut-off date'
                         WHEN pt.patient_profile_id IS NULL THEN 'patient not found'
                         WHEN pt.include_flag = 0 THEN 'patient excluded: ' + pt.exclude_reason END AS reason) x;

ALTER TABLE xform.appointment ADD CONSTRAINT pk_xform_appointment PRIMARY KEY (appointments_id);
UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM xform.appointment) WHERE run_id = $(RUN_ID) AND step = '32_xform_appointment';
