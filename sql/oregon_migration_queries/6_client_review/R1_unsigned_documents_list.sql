/* R1_unsigned_documents_list.sql - for the PRACTICE to run on ONA0067 (SQL Developer, F5). athenaFlow.   READ-ONLY.
   Mapping sheet #13 (ONA lead 11/29): documents that are not signed are left out of the migration; this is the list to
   review. Sign the ones that must migrate before the final document pull; the rest stay in athenaFlow.
   Rows: every document of a patient linked to the PM system whose status is not signed - unsigned (U), on hold (H),
   in progress (A). Columns: PM patient ID, EHR chart ID, the document ID users see in athenaFlow, date, type, status,
   owner (responsible user) and the owner's home location (filter on your own locations).
   OUTPUT IS PATIENT DATA (IDs): keep it on ONA0067 - do not email or copy it out. Counts by type: report Q9.
   NOTE: no ampersand character anywhere in this file (SQL Developer would prompt for a substitution value). */
WITH link AS (
  SELECT e.INTERNALID AS pid, MIN(TRIM(e.EXTERNALID)) AS pm_patient_id
    FROM ML.EXTID e
   WHERE e.EXTERNALSPACE = 1488220451000640
   GROUP BY e.INTERNALID)
SELECT /*csv*/ k.pm_patient_id AS "PM patient ID", p.PATIENTID AS "EHR chart ID",
       d.VISDOCID AS "Document ID (athenaFlow)",
       CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000
            THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'MM/DD/YYYY') END AS "Document date",
       NVL(t.DESCRIPTION, 'type ' || d.DOCTYPE) AS "Document type",
       CASE NVL(d.STATUS, '-') WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold' WHEN 'A' THEN 'in progress'
            ELSE 'status ' || NVL(d.STATUS, '-') END AS "Status",
       TRIM(u.LASTNAME || ', ' || u.FIRSTNAME) AS "Owner", NVL(l.NAME, '<no home location>') AS "Owner home location",
       TO_CHAR(d.DB_CREATE_DATE, 'MM/DD/YYYY') AS "Created"
  FROM ML.DOCUMENT d
  JOIN link k             ON k.pid = d.PID
  JOIN ML.PERSON p        ON p.PID = d.PID
  LEFT JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
  LEFT JOIN ML.USR u      ON u.PVID = d.USRID
  LEFT JOIN ML.LOCREG l   ON l.LOCID = u.HOMELOCATION
 WHERE NVL(d.STATUS, '-') <> 'S'
 ORDER BY "Owner home location", "Owner", d.CLINICALDATE;
