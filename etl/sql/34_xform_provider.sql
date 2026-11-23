/* 34_xform_provider - PROCESSING for the Provider worksheet. One row per PM provider in scope: every Doctor (type 1),
   Resource (6) and Other provider (7), plus any PM entry used as provider by an included patient, appointment or
   encounter. Usage counts show which providers matter; 'athena Provider' comes from the provider crosswalk (blank =
   still to map). The crosswalk key is the PM name (list_name), the same key the other files use. */
DROP TABLE IF EXISTS xform.provider;

SELECT u.provider_id, SUM(u.patients) AS patients, SUM(u.appts) AS appts, SUM(u.future) AS future,
       SUM(u.encounters) AS encounters, MAX(u.last_seen) AS last_seen
  INTO #use
  FROM (SELECT p.usual_provider_id AS provider_id, 1 AS patients, 0 AS appts, 0 AS future, 0 AS encounters,
               CAST(NULL AS datetime) AS last_seen
          FROM src.patient p JOIN xform.patient x ON x.patient_profile_id = p.patient_profile_id AND x.include_flag = 1
        UNION ALL
        SELECT a.provider_id_src, 0, 1, CAST(a.is_future AS int), 0, s.appt_start
          FROM xform.appointment a JOIN src.appointment s ON s.appointments_id = a.appointments_id
         WHERE a.include_flag = 1
        UNION ALL
        SELECT e.rendering_provider_id_src, 0, 0, 0, 1, e.encounter_date_src
          FROM xform.encounter e WHERE e.include_flag = 1) u
 WHERE u.provider_id IS NOT NULL
 GROUP BY u.provider_id;

SELECT
  p.provider_id,
  CAST(1 AS bit) AS include_flag,
  CAST(p.provider_id AS varchar(20)) AS pm_provider_id,
  p.type_desc AS provider_type,
  CASE WHEN ISNULL(p.inactive, 0) = 0 THEN 'Y' ELSE 'N' END AS active,
  LTRIM(RTRIM(p.list_name)) AS pm_name,
  xform.fn_text(p.last_name, 60) AS last_name, xform.fn_text(p.first_name, 35) AS first_name,
  xform.fn_text(p.middle_name, 25) AS middle_name, xform.fn_text(p.suffix, 10) AS suffix,
  xform.fn_text(p.npi, 10) AS npi,
  xform.fn_text(p.specialty_desc, 100) AS specialty,
  ISNULL(u.patients, 0) AS patients_usual_provider, ISNULL(u.appts, 0) AS appointments_all,
  ISNULL(u.future, 0) AS appointments_future, ISNULL(u.encounters, 0) AS encounters,
  xform.fn_mdy(u.last_seen) AS last_seen,
  NULLIF(LTRIM(RTRIM(xp.athena_value)), N'') AS athena_provider
INTO xform.provider
FROM src.provider p
LEFT JOIN #use u ON u.provider_id = p.provider_id
LEFT JOIN ref.crosswalk xp ON xp.xw = 'provider' AND xp.pm_value = LTRIM(RTRIM(p.list_name))
WHERE p.df_type IN (1, 6, 7) OR u.provider_id IS NOT NULL;

ALTER TABLE xform.provider ADD CONSTRAINT pk_xform_provider PRIMARY KEY (provider_id);
UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM xform.provider) WHERE run_id = $(RUN_ID) AND step = '34_xform_provider';
