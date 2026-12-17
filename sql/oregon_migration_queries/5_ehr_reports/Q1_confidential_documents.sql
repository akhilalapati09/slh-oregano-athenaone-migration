-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q1) is the report id.
-- Q1 (D11). Confidential documents of the practice's patients, by confidentiality type and document type.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(c.DESCRIPTION, 'type ' || d.CONFTYPE) AS confidentiality_type, NVL(t.DESCRIPTION, '<no type>') AS document_type,
       COUNT(*) AS documents, COUNT(DISTINCT d.PID) AS patients,
       MIN(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000 THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS first_year,
       MAX(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000 THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS last_year
  FROM ML.DOCUMENT d
  JOIN pats p             ON p.pid = d.PID
  LEFT JOIN ML.CONFTYPES c ON c.CONFTYPEID = d.CONFTYPE
  LEFT JOIN ML.DOCTYPES t  ON t.DTID = d.DOCTYPE
 WHERE d.STATUS = 'S' AND NVL(d.CONFTYPE, 0) <> 0
 GROUP BY NVL(c.DESCRIPTION, 'type ' || d.CONFTYPE), NVL(t.DESCRIPTION, '<no type>')
 ORDER BY documents DESC;
