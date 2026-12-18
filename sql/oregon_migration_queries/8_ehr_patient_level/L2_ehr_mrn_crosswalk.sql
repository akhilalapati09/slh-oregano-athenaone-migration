-- athenaFlow PATIENT-LEVEL report (agent 3.7.0+, folder 8_ehr_patient_level): returns PM patient ids and chart MRNs, so the
-- agent uploads it with the patient data (sync/extracts/) and query_pack_tool saves it only under oregon_work. READ ONLY.
-- L2: the EHR MRN crosswalk for the Clientrecordnumber file (Legacy EHR ID), same rows as sql/tools/ehr_mrn_export.sql
-- (run by hand in SQL Developer until 12/18): every chart linked to a PM patient through external ID space MIK-NEUROLOGY
-- (EXTERNALSPACE 1488220451000640 = the PM interface). ~98k rows. Identifiers only - no names, DOB, address or phone.
SELECT /*csv*/ TRIM(e.EXTERNALID) AS pm_patient_id,
       p.PATIENTID        AS ehr_mrn,
       p.PSTATUS          AS ehr_status,
       CASE WHEN COUNT(*) OVER (PARTITION BY TRIM(e.EXTERNALID)) > 1 THEN 'Y' ELSE 'N' END AS pm_id_on_2plus_ehr_patients
  FROM ML.EXTID e
  JOIN ML.PERSON p ON p.PID = e.INTERNALID
 WHERE e.EXTERNALSPACE = 1488220451000640
   AND TRIM(e.EXTERNALID) IS NOT NULL
   AND p.PATIENTID IS NOT NULL
 ORDER BY 1, 2;
