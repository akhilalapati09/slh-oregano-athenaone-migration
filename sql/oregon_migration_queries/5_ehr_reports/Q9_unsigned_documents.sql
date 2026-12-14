-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q9) is the report id.
-- Q9 (mapping sheet #13, ONA lead 11/29: "leave out and export a list for review"). Documents of the practice's patients
-- that are not signed - unsigned (U), on hold (H), in progress (A) - by document type, status and the owner's home
-- location. The patient-level review list is 6_client_review/R1_unsigned_documents_list.sql, run by the practice on
-- ONA0067 (it never leaves their system).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(t.DESCRIPTION, 'type ' || d.DOCTYPE) AS document_type,
       CASE NVL(d.STATUS, '-') WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold' WHEN 'A' THEN 'in progress'
            ELSE 'status ' || NVL(d.STATUS, '-') END AS status,
       NVL(l.NAME, '<no home location>') AS owner_home_location,
       COUNT(*) AS documents, COUNT(DISTINCT d.PID) AS patients,
       MIN(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000 THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS first_year,
       MAX(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000 THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS last_year
  FROM ML.DOCUMENT d
  JOIN pats p            ON p.pid = d.PID
  LEFT JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
  LEFT JOIN ML.USR u      ON u.PVID = d.USRID
  LEFT JOIN ML.LOCREG l   ON l.LOCID = u.HOMELOCATION
 WHERE NVL(d.STATUS, '-') <> 'S'
 GROUP BY NVL(t.DESCRIPTION, 'type ' || d.DOCTYPE),
          CASE NVL(d.STATUS, '-') WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold' WHEN 'A' THEN 'in progress'
               ELSE 'status ' || NVL(d.STATUS, '-') END,
          NVL(l.NAME, '<no home location>')
 ORDER BY documents DESC;
