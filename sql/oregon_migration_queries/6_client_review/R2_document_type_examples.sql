/* R2_document_type_examples.sql - for the PRACTICE to run on ONA0067 (SQL Developer, F5). athenaFlow.   READ-ONLY.
   Mapping sheet (ONA lead 11/29): "not sure what this is - need examples" for External Other, Pharmacy Responses,
   Ancillary Report and PFT. Lists the 10 most recent signed documents of each type, so you can open them in athenaFlow
   (search the patient by PM patient ID / chart ID, then the document ID) and tell us the athenaOne category.
   The most common titles of each type, with counts, are in report Q10.
   OUTPUT IS PATIENT DATA (IDs, titles): keep it on ONA0067 - do not email or copy it out.
   NOTE: no ampersand character anywhere in this file (SQL Developer would prompt for a substitution value). */
WITH link AS (
  SELECT e.INTERNALID AS pid, MIN(TRIM(e.EXTERNALID)) AS pm_patient_id
    FROM ML.EXTID e
   WHERE e.EXTERNALSPACE = 1488220451000640
   GROUP BY e.INTERNALID),
ranked AS (
  SELECT t.DESCRIPTION AS doc_type, d.PID, d.VISDOCID, d.CLINICALDATE, d.SUMMARY, d.SDID,
         ROW_NUMBER() OVER (PARTITION BY t.DESCRIPTION ORDER BY d.CLINICALDATE DESC, d.SDID DESC) AS rn
    FROM ML.DOCUMENT d
    JOIN link k        ON k.pid = d.PID
    JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
   WHERE d.STATUS = 'S' AND t.DESCRIPTION IN ('External Other', 'Pharmacy Responses', 'Ancillary Report', 'PFT')
     AND d.CLINICALDATE BETWEEN 0 AND (SYSDATE - DATE '1960-01-01') * 86400000000)
SELECT /*csv*/ r.doc_type AS "Document type", k.pm_patient_id AS "PM patient ID", p.PATIENTID AS "EHR chart ID",
       r.VISDOCID AS "Document ID (athenaFlow)",
       TO_CHAR(DATE '1960-01-01' + r.CLINICALDATE / 86400000000, 'MM/DD/YYYY') AS "Document date",
       r.SUMMARY AS "Title",
       (SELECT COUNT(*) FROM ML.EXTREFERENCES x WHERE x.DOCID = r.SDID) AS "Attached files"
  FROM ranked r
  JOIN link k      ON k.pid = r.PID
  JOIN ML.PERSON p ON p.PID = r.PID
 WHERE r.rn <= 10
 ORDER BY r.doc_type, r.rn;
