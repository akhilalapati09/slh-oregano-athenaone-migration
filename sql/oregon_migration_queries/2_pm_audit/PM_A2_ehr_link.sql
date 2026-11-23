/* =====================================================================================================
   PM_A2_ehr_link.sql  -  MIGRATION database oregano_migration (migration box, after an ETL run)   READ ONLY.  COUNTS ONLY.
   NOT for the PM database: it reads the ETL's working tables. PM-only facility counts are in PM_A1_facility_scope.sql.

   RUN : migration box -> monitor app > SQL tab (or TablePlus / SSMS) connected to oregano_migration -> run the whole file.
         Running it anywhere else stops at the first line with 'Wrong database ...'.
   SOURCE TABLES : xform.patient (PM patients + inclusion rule), xform.client_record_number (EHR link = record_seq 2),
                   ref.ehr_mrn (EHR crosswalk: PM PatientId -> EHR chart, from the EHR external-ID space).
   ===================================================================================================== */
SET NOCOUNT ON;

IF OBJECT_ID('xform.patient') IS NULL OR OBJECT_ID('xform.client_record_number') IS NULL OR OBJECT_ID('ref.ehr_mrn') IS NULL
    THROW 50001, 'Wrong database: connect to oregano_migration on the migration box (after an ETL run) and run again.', 1;

-- L1. Included PM patients per home facility and their EHR chart link.
SELECT ISNULL(p.primary_department_src, '<no facility>')                             AS pm_facility,
       COUNT(*)                                                                      AS included_patients,
       SUM(CASE WHEN c.include_flag = 1 THEN 1 ELSE 0 END)                           AS with_one_ehr_chart,
       SUM(CASE WHEN c.exclude_reason = 'no EHR chart linked' THEN 1 ELSE 0 END)     AS no_ehr_chart,
       SUM(CASE WHEN c.exclude_reason LIKE 'linked to %' THEN 1 ELSE 0 END)          AS two_plus_ehr_charts_review
  FROM xform.patient p
  LEFT JOIN xform.client_record_number c ON c.patient_profile_id = p.patient_profile_id AND c.record_seq = 2
 WHERE p.include_flag = 1
 GROUP BY ISNULL(p.primary_department_src, '<no facility>')
 ORDER BY included_patients DESC;

-- L2. EHR crosswalk vs PM: every PM PatientId the EHR knows must be a PM patient; included ones are the extract scope.
SELECT 'EHR-linked PM PatientIds' AS measure, COUNT(DISTINCT LTRIM(RTRIM(pm_patient_id))) AS value FROM ref.ehr_mrn
UNION ALL
SELECT 'EHR-linked PM PatientIds NOT found in PM (orphans - never extracted)', COUNT(DISTINCT LTRIM(RTRIM(k.pm_patient_id)))
  FROM ref.ehr_mrn k
 WHERE NOT EXISTS (SELECT 1 FROM xform.patient p WHERE LTRIM(RTRIM(p.client_record_number)) = LTRIM(RTRIM(k.pm_patient_id)))
UNION ALL
SELECT 'EHR-linked PM patients excluded in PM (e.g. obsolete - never extracted)', COUNT(DISTINCT p.patient_profile_id)
  FROM xform.patient p JOIN ref.ehr_mrn k ON LTRIM(RTRIM(k.pm_patient_id)) = LTRIM(RTRIM(p.client_record_number))
 WHERE p.include_flag = 0
UNION ALL
SELECT 'CLINICAL EXTRACT SCOPE: included PM patients with exactly one EHR chart', COUNT(*)
  FROM xform.client_record_number WHERE record_seq = 2 AND include_flag = 1;
