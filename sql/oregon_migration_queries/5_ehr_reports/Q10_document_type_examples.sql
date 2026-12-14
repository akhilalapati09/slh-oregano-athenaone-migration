-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q10) is the report id.
-- Q10 (mapping sheet, ONA lead 11/29: "not sure what this is - need examples"). For the 4 document types the client could
-- not place, the most common document titles (SUMMARY) with how many signed documents carry each, whether they have an
-- attached file, and the years. Only titles used on 11 or more documents (a title on fewer could point to a person).
-- Single documents to open in the chart: 6_client_review/R2_document_type_examples.sql, run by the practice on ONA0067.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
docs AS (
  SELECT t.DESCRIPTION AS document_type, NVL(TRIM(d.SUMMARY), '<no title>') AS document_title, d.CLINICALDATE AS cd,
         CASE WHEN EXISTS (SELECT 1 FROM ML.EXTREFERENCES x WHERE x.DOCID = d.SDID) THEN 1 ELSE 0 END AS has_file
    FROM ML.DOCUMENT d
    JOIN pats p       ON p.pid = d.PID
    JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
   WHERE d.STATUS = 'S' AND t.DESCRIPTION IN ('External Other', 'Pharmacy Responses', 'Ancillary Report', 'PFT'))
SELECT /*csv*/ document_type, document_title, COUNT(*) AS documents, SUM(has_file) AS with_attached_file,
       MIN(CASE WHEN cd BETWEEN 0 AND 3153600000000000 THEN TO_CHAR(DATE '1960-01-01' + cd / 86400000000, 'YYYY') END) AS first_year,
       MAX(CASE WHEN cd BETWEEN 0 AND 3153600000000000 THEN TO_CHAR(DATE '1960-01-01' + cd / 86400000000, 'YYYY') END) AS last_year
  FROM docs
 GROUP BY document_type, document_title
HAVING COUNT(*) >= 11
 ORDER BY document_type, documents DESC;
