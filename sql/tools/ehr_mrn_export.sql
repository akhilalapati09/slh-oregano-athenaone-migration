/* ehr_mrn_export.sql - EHR MRN crosswalk export: PM PatientId -> athenaFlow EHR chart MRN. READ-ONLY.
   OUTPUT CONTAINS PATIENT IDENTIFIERS (PHI): never screenshot it or paste it into chat/email.

   Run on ONA0067 in SQL Developer, connection cpoemr (login ONASMARTLINKS), by typing this in a worksheet and pressing F5:
       @\\tsclient\C\Users\lovin\Akhil\Jobs\Oregano\sql\tools\ehr_mrn_export.sql
   (\\tsclient\C is your laptop's C: drive, shared through the RDP session.) It writes the file straight to the laptop:
       C:\Users\lovin\Akhil\Jobs\Oregano\Exports\ehr_mrn_crosswalk.csv
   and prints only the row count. Then, on the laptop:
       python etl/run_etl.py oregano --upload-ehr-mrn Exports/ehr_mrn_crosswalk.csv
   and delete the local file once the upload says "uploaded".

   Link: ML.EXTID rows in external ID space MIK-NEUROLOGY (EXTERNALSPACE 1488220451000640 = the PM interface) give the
   PM PatientId (EXTERNALID) for each EHR person (INTERNALID = ML.PERSON.PID); ML.PERSON.PATIENTID is the chart MRN.
   Verified for one patient (exact match, format 9999999). */
SET FEEDBACK OFF
SET TERMOUT OFF
SET SQLFORMAT CSV
SPOOL \\tsclient\C\Users\lovin\Akhil\Jobs\Oregano\Exports\ehr_mrn_crosswalk.csv
SELECT TRIM(e.EXTERNALID) AS pm_patient_id,
       p.PATIENTID        AS ehr_mrn,
       p.PSTATUS          AS ehr_status,
       CASE WHEN COUNT(*) OVER (PARTITION BY TRIM(e.EXTERNALID)) > 1 THEN 'Y' ELSE 'N' END AS pm_id_on_2plus_ehr_patients
  FROM ML.EXTID e
  JOIN ML.PERSON p ON p.PID = e.INTERNALID
 WHERE e.EXTERNALSPACE = 1488220451000640
   AND TRIM(e.EXTERNALID) IS NOT NULL
   AND p.PATIENTID IS NOT NULL
 ORDER BY 1, 2;
SPOOL OFF
SET SQLFORMAT
SET TERMOUT ON
SET FEEDBACK ON
SELECT COUNT(*) AS rows_exported
  FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
 WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) IS NOT NULL AND p.PATIENTID IS NOT NULL;
