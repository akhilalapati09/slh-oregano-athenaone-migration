-- PM (athenaPractice, SQL Server) PATIENT-LEVEL report (folder 9_pm_patient_level, agent PmSource.report patient_level):
-- returns PM patient ids, so the agent uploads it with the patient data and query_pack_tool saves it only under oregon_work.
-- READ ONLY. M1 (client answer #39, 12/28 call: "Send examples"): the PM stored files (dbo.PatientProfileAttachment) that are
-- e-mail (.msg) or web pages (.html / .htm) - athena's Documents import takes PDF / images only. One row per file so Sam can
-- open the chart in athenaPractice. No names, DOB, address, phone and no file name (it can hold a patient name): the
-- extension, size, created date and attachment id are enough to find the file on the chart.
SELECT LTRIM(RTRIM(pp.PatientId)) AS pm_patient_id, a.PatientProfileAttachmentId AS attachment_id,
       LOWER(RIGHT(a.Name, CHARINDEX('.', REVERSE(a.Name)) - 1)) AS file_extension,
       ISNULL(a.Type, '<blank>') AS attachment_type, CONVERT(varchar(10), a.Created, 101) AS created_date,
       CAST(ISNULL(DATALENGTH(a.Data), 0) / 1024.0 AS DECIMAL(12, 1)) AS size_kb,
       CASE WHEN ISNULL(s.Description, '') LIKE 'Obsolete%' OR ISNULL(pp.pstatus, 'A') = 'O' THEN 'N' ELSE 'Y' END
         AS patient_migrates
  FROM dbo.PatientProfileAttachment a
  JOIN dbo.PatientProfile pp ON pp.PatientProfileId = a.PatientProfileId
  LEFT JOIN dbo.MedLists s   ON s.MedListsId = pp.PatientStatusMId
 WHERE CHARINDEX('.', REVERSE(a.Name)) BETWEEN 2 AND 6
   AND LOWER(RIGHT(a.Name, CHARINDEX('.', REVERSE(a.Name)) - 1)) IN ('msg', 'html', 'htm')
 ORDER BY file_extension, a.Created DESC;
