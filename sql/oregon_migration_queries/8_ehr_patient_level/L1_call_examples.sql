-- athenaFlow PATIENT-LEVEL report (agent 3.7.0+, folder 8_ehr_patient_level): returns MRNs and document ids, so the agent
-- uploads it with the patient data (sync/extracts/) and query_pack_tool saves it only under oregon_work. READ ONLY.
-- L1: real example charts for the ONA call of 12/18/2026 (Sam opens them in athenaFlow), a few rows per case:
--   #3  other practices' signed documents with a signed addendum (Append, DOCUMENT.XID = main SDID) by an ONA user
--   D5  ONA documents that are typed text only (no attached file), dated 2025 or later, two per type
--   #13 ONA-owned documents not signed (unsigned / on hold), two per type and status
-- No names, DOB, SSN, address or phone: the MRN is enough to open the chart.
WITH pats AS (SELECT /*+ MATERIALIZE */ e.INTERNALID AS pid, MIN(TRIM(e.EXTERNALID)) AS pm_id FROM ML.EXTID e
               WHERE e.EXTERNALSPACE = 1488220451000640 GROUP BY e.INTERNALID),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
         WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
appt AS (SELECT DTID FROM ML.DOCTYPES WHERE LOWER(ABBR) = 'append'),
since2025 AS (SELECT (DATE '2025-01-01' - DATE '1960-01-01') * 86400000000 AS v FROM DUAL),
a AS (
  SELECT '#3 Ken appends' AS question, d.PID, d.SDID, ad.SDID AS related_id, d.DOCTYPE, d.STATUS, d.CLINICALDATE, d.USRID,
         ROW_NUMBER() OVER (PARTITION BY d.DOCTYPE ORDER BY d.CLINICALDATE DESC) AS rn
    FROM ML.DOCUMENT d
    JOIN ML.DOCUMENT ad ON ad.XID = d.SDID AND ad.PID = d.PID AND ad.DOCTYPE IN (SELECT DTID FROM appt) AND ad.STATUS = 'S'
   WHERE d.PID IN (SELECT pid FROM pats) AND d.STATUS = 'S'
     AND ad.USRID IN (SELECT PVID FROM ona)
     AND NOT EXISTS (SELECT 1 FROM ona o WHERE o.PVID = d.USRID)
     AND NOT EXISTS (SELECT 1 FROM ona o WHERE o.PVID = d.PUBUSER)
     AND d.DOCTYPE NOT IN (SELECT DTID FROM appt)),
t AS (
  SELECT 'D5 typed note' AS question, d.PID, d.SDID, CAST(NULL AS NUMBER) AS related_id, d.DOCTYPE, d.STATUS, d.CLINICALDATE,
         d.USRID, ROW_NUMBER() OVER (PARTITION BY d.DOCTYPE ORDER BY d.CLINICALDATE DESC) AS rn
    FROM ML.DOCUMENT d
   WHERE d.PID IN (SELECT pid FROM pats) AND d.STATUS = 'S'
     AND d.CLINICALDATE >= (SELECT v FROM since2025)
     AND d.DOCTYPE IN (SELECT DTID FROM ML.DOCTYPES WHERE DESCRIPTION IN ('Phone Note', 'Rx Refill', 'Internal Other', 'Lab Report',
                                                                          'Letter', 'Telehealth', 'Internal Correspondence'))
     AND (d.USRID IN (SELECT PVID FROM ona) OR d.PUBUSER IN (SELECT PVID FROM ona))
     AND NOT EXISTS (SELECT 1 FROM ML.EXTREFERENCES x WHERE x.DOCID = d.SDID)),
u AS (
  SELECT '#13 not signed' AS question, d.PID, d.SDID, CAST(NULL AS NUMBER) AS related_id, d.DOCTYPE, d.STATUS, d.CLINICALDATE,
         d.USRID, ROW_NUMBER() OVER (PARTITION BY d.DOCTYPE, d.STATUS ORDER BY d.CLINICALDATE DESC) AS rn
    FROM ML.DOCUMENT d
   WHERE d.PID IN (SELECT pid FROM pats) AND d.STATUS IN ('U', 'H')
     AND d.USRID IN (SELECT PVID FROM ona)
     AND d.DOCTYPE IN (SELECT DTID FROM ML.DOCTYPES WHERE DESCRIPTION IN ('Outside Medical Records', 'Imaging Report', 'Lab Report',
                                                                          'Phone Note', 'Prior Authorization', 'Internal Other'))),
x AS (SELECT * FROM a WHERE rn <= 2 UNION ALL SELECT * FROM t WHERE rn <= 2 UNION ALL SELECT * FROM u WHERE rn <= 2)
SELECT x.question, p.PATIENTID AS ehr_mrn, pt.pm_id AS pm_patient_id,
       CASE WHEN x.CLINICALDATE BETWEEN 0 AND 3153600000000000
            THEN TO_CHAR(DATE '1960-01-01' + x.CLINICALDATE / 86400000000, 'MM/DD/YYYY') END AS document_date,
       dt.DESCRIPTION AS document_type,
       CASE NVL(x.STATUS, '-') WHEN 'S' THEN 'signed' WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold' ELSE x.STATUS END AS status,
       TO_CHAR(x.SDID) AS document_id, TO_CHAR(x.related_id) AS addendum_id, l.NAME AS owner_home_location
  FROM x
  JOIN ML.PERSON p ON p.PID = x.PID
  JOIN pats pt ON pt.pid = x.PID
  JOIN ML.DOCTYPES dt ON dt.DTID = x.DOCTYPE
  LEFT JOIN ML.USR us ON us.PVID = x.USRID
  LEFT JOIN ML.LOCREG l ON l.LOCID = us.HOMELOCATION
 ORDER BY x.question, dt.DESCRIPTION
