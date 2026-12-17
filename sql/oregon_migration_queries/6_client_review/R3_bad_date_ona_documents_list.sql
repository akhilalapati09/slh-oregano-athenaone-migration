/* R3_bad_date_ona_documents_list.sql - for the PRACTICE to run on ONA0067 (SQL Developer, F5). athenaFlow.   READ-ONLY.
   Mapping sheet #12 (ONA IT 12/09): the list of patients whose ONA documents have a date athena cannot use, for the ONA reviewer to
   decide what to do with them (correct the date in athenaFlow before the final pull, or accept the rule we apply).
   Rows: every document an ONA user OWNS or SIGNED (home location NA or a direct child of NA, as report Q6), on a patient
   linked to the PM system, whose date is missing, the empty value 01/01/1960, before 1960, or in the future (as Q8 / Q26).
   Columns: PM patient ID, EHR chart ID, the document ID users see in athenaFlow, the date as stored, the issue, type,
   status, whether an ONA user owns / signed it, and the date it was created in athenaFlow.
   OUTPUT IS PATIENT DATA (IDs): keep it on ONA0067 - do not email or copy it out. Counts: report Q26.
   NOTE: no ampersand character anywhere in this file (SQL Developer would prompt for a substitution value). */
WITH link AS (
  SELECT e.INTERNALID AS pid, MIN(TRIM(e.EXTERNALID)) AS pm_patient_id
    FROM ML.EXTID e
   WHERE e.EXTERNALSPACE = 1488220451000640
   GROUP BY e.INTERNALID),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (
  SELECT u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na))
SELECT /*csv*/ k.pm_patient_id AS "PM patient ID", p.PATIENTID AS "EHR chart ID",
       d.VISDOCID AS "Document ID (athenaFlow)",
       CASE WHEN d.CLINICALDATE IS NOT NULL
            THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'MM/DD/YYYY') END AS "Document date as stored",
       CASE WHEN d.CLINICALDATE IS NULL THEN 'no date' WHEN d.CLINICALDATE = 0 THEN 'dated 01/01/1960 (empty value)'
            WHEN d.CLINICALDATE < 0 THEN 'dated before 1960' ELSE 'dated in the future' END AS "Date issue",
       NVL(t.DESCRIPTION, 'type ' || d.DOCTYPE) AS "Document type",
       CASE NVL(d.STATUS, '-') WHEN 'S' THEN 'signed' WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold'
            WHEN 'A' THEN 'in progress' ELSE 'status ' || NVL(d.STATUS, '-') END AS "Status",
       CASE WHEN ow.PVID IS NOT NULL AND sg.PVID IS NOT NULL THEN 'owner and signer'
            WHEN ow.PVID IS NOT NULL THEN 'owner' ELSE 'signer' END AS "ONA user is",
       TO_CHAR(d.DB_CREATE_DATE, 'MM/DD/YYYY') AS "Created in athenaFlow"
  FROM ML.DOCUMENT d
  JOIN link k             ON k.pid = d.PID
  JOIN ML.PERSON p        ON p.PID = d.PID
  LEFT JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
  LEFT JOIN ona ow        ON ow.PVID = d.USRID
  LEFT JOIN ona sg        ON sg.PVID = d.PUBUSER
 WHERE (ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL)
   AND (d.CLINICALDATE IS NULL OR d.CLINICALDATE <= 0
        OR d.CLINICALDATE > (SYSDATE - DATE '1960-01-01') * 86400000000)
 ORDER BY "Date issue", "Document type", k.pm_patient_id;
