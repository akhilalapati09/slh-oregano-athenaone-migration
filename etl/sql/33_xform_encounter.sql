/* 33_xform_encounter - PROCESSING for Encounter history. One row per PM visit (PatientVisit), included or not, with
   the reason. Included = the patient is included. Diagnoses (ICD, in ticket order) and procedures (CPT + modifiers +
   units, voided lines and their reversals left out) are listed in one field each, ';'-separated. */
DROP TABLE IF EXISTS xform.encounter;

SELECT d.patient_visit_id,
       LEFT(STRING_AGG(CAST(LTRIM(RTRIM(COALESCE(NULLIF(d.code, ''), d.icd9_code))) AS nvarchar(max)), '; ')
            WITHIN GROUP (ORDER BY d.list_order, d.visit_diag_id), 4000) AS codes,
       LEFT(STRING_AGG(CAST(xform.fn_text(d.description, 200) AS nvarchar(max)), '; ')
            WITHIN GROUP (ORDER BY d.list_order, d.visit_diag_id), 4000) AS descriptions,
       COUNT(*) AS n
  INTO #dx
  FROM src.visit_diag d
 WHERE NULLIF(LTRIM(RTRIM(COALESCE(NULLIF(d.code, ''), d.icd9_code))), '') IS NOT NULL
 GROUP BY d.patient_visit_id;
CREATE CLUSTERED INDEX ix ON #dx (patient_visit_id);

SELECT p.patient_visit_id,
       LEFT(STRING_AGG(CAST(LTRIM(RTRIM(COALESCE(NULLIF(p.cpt_code, ''), p.code)))
                            + ISNULL('-' + NULLIF(LTRIM(RTRIM(p.modifier1)), ''), '') + ISNULL('-' + NULLIF(LTRIM(RTRIM(p.modifier2)), ''), '')
                            + ISNULL('-' + NULLIF(LTRIM(RTRIM(p.modifier3)), ''), '') + ISNULL('-' + NULLIF(LTRIM(RTRIM(p.modifier4)), ''), '')
                            + CASE WHEN ISNULL(p.units, 1) <> 1 THEN ' x' + FORMAT(p.units, '0.##') ELSE '' END AS nvarchar(max)), '; ')
            WITHIN GROUP (ORDER BY p.list_order, p.visit_proc_id), 4000) AS codes,
       LEFT(STRING_AGG(CAST(xform.fn_text(p.description, 200) AS nvarchar(max)), '; ')
            WITHIN GROUP (ORDER BY p.list_order, p.visit_proc_id), 4000) AS descriptions,
       COUNT(*) AS n, SUM(p.total_fee) AS total_fee
  INTO #px
  FROM src.visit_proc p
 WHERE ISNULL(p.voided, 0) = 0 AND p.voided_parent_id IS NULL
   AND NULLIF(LTRIM(RTRIM(COALESCE(NULLIF(p.cpt_code, ''), p.code))), '') IS NOT NULL
 GROUP BY p.patient_visit_id;
CREATE CLUSTERED INDEX ix ON #px (patient_visit_id);

SELECT
  v.patient_visit_id, v.patient_profile_id,
  CAST(CASE WHEN x.reason IS NULL THEN 1 ELSE 0 END AS bit) AS include_flag, x.reason AS exclude_reason,
  pt.record_number_category, pt.client_record_number, pt.last_name, pt.first_name, pt.dob, pt.legal_sex,
  CAST(v.patient_visit_id AS varchar(20)) AS encounter_id,
  xform.fn_text(v.ticket_number, 50) AS ticket_number,
  xform.fn_mdy(v.visit_date) AS encounter_date,
  v.visit_date AS encounter_date_src,
  v.facility_name AS department_src,
  COALESCE(xd.athena_value, v.facility_name) AS department,
  CAST(CASE WHEN v.facility_name IS NULL OR xd.athena_value IS NOT NULL THEN 1 ELSE 0 END AS bit) AS department_mapped,
  v.doctor_id AS rendering_provider_id_src,
  v.doctor_name AS rendering_provider_src,
  COALESCE(xp.athena_value, v.doctor_name) AS rendering_provider,
  CAST(CASE WHEN v.doctor_name IS NULL OR xp.athena_value IS NOT NULL THEN 1 ELSE 0 END AS bit) AS rendering_provider_mapped,
  xform.fn_text(v.referring_name, 100) AS referring_provider,
  xform.fn_text(v.referring_npi, 10) AS referring_provider_npi,
  xform.fn_text(v.company_name, 100) AS billing_company,
  xform.fn_text(v.financial_class_desc, 100) AS financial_class,
  xform.fn_text(v.primary_carrier_name, 100) AS primary_insurance,
  dx.codes AS diagnosis_codes, dx.descriptions AS diagnosis_descriptions, ISNULL(dx.n, 0) AS diagnosis_count,
  px.codes AS procedure_codes, px.descriptions AS procedure_descriptions, ISNULL(px.n, 0) AS procedure_count,
  CAST(px.total_fee AS decimal(12, 2)) AS total_charges,
  xform.fn_text(v.description, 255) AS encounter_description
INTO xform.encounter
FROM src.visit v
LEFT JOIN xform.patient pt ON pt.patient_profile_id = v.patient_profile_id
LEFT JOIN #dx dx ON dx.patient_visit_id = v.patient_visit_id
LEFT JOIN #px px ON px.patient_visit_id = v.patient_visit_id
LEFT JOIN ref.crosswalk xd ON xd.xw = 'department' AND xd.pm_value = LTRIM(RTRIM(v.facility_name))
LEFT JOIN ref.crosswalk xp ON xp.xw = 'provider'   AND xp.pm_value = LTRIM(RTRIM(v.doctor_name))
CROSS APPLY (SELECT CASE WHEN pt.patient_profile_id IS NULL THEN 'patient not found'
                         WHEN pt.include_flag = 0 THEN 'patient excluded: ' + pt.exclude_reason END AS reason) x;

ALTER TABLE xform.encounter ADD CONSTRAINT pk_xform_encounter PRIMARY KEY (patient_visit_id);
UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM xform.encounter) WHERE run_id = $(RUN_ID) AND step = '33_xform_encounter';
