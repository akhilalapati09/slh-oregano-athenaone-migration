/* =====================================================================================================
   PM_E04_included_patient_ids.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)   READ ONLY.   CONTAINS IDs.
   The patient list for the clinical extract (ehr_bridge/clinical_extract.py --ids-file): every PM PatientId the
   PM migration includes. Same inclusion rule as PM_E01 / the ETL (etl/sql/30_xform_patient.sql):
   status not 'Obsolete%' and pstatus <> 'O'.

   RUN : SSMS -> connect to the PM database -> run -> right-click grid -> "Save Results As..." -> pm_ids.txt
         (or Results to Text). Copy the file to ONA0067 through the client-approved channel, e.g. C:\oregon_extract\.
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read; never blocks live PM users

IF OBJECT_ID('dbo.PatientProfile') IS NULL
    THROW 50001, 'Wrong database: connect to the PM database (athenaPractice, dbo.PatientProfile) and run again.', 1;

SELECT LTRIM(RTRIM(pp.PatientId)) AS PatientId
  FROM dbo.PatientProfile pp
  LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
 WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%'
   AND ISNULL(pp.pstatus, 'A') <> 'O'
   AND NULLIF(LTRIM(RTRIM(pp.PatientId)), '') IS NOT NULL
 ORDER BY pp.PatientProfileId;
