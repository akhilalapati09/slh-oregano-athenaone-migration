-- athenaFlow report queries for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. Two statements: Q11A, Q11B.
-- Q11 (the ONA lead's Type mapping comments, read 12/04): the document title (SUMMARY) is what we put in athena's Internal
-- Note. Does it hold what she asked to make searchable?
--   Office Visit        - "visit type & date of visit" (we add the date; is the title the visit type?)
--   Imaging Report      - "the specific imaging type"
--   Prior Authorization - "insurance approval / denial and ideally the medication"
-- Signed documents of PM-linked patients (all practices on the shared athenaFlow, before the owner / signer rule).
-- Q11A: the most common titles per type (top 150, titles used on 11 or more documents: a rarer title could point to a person).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
titles AS (
  SELECT t.DESCRIPTION AS document_type, NVL(TRIM(d.SUMMARY), '<no title>') AS document_title, COUNT(*) AS documents
    FROM ML.DOCUMENT d
    JOIN pats p        ON p.pid = d.PID
    JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
   WHERE d.STATUS = 'S' AND t.DESCRIPTION IN ('Office Visit', 'Imaging Report', 'Prior Authorization')
   GROUP BY t.DESCRIPTION, NVL(TRIM(d.SUMMARY), '<no title>')
  HAVING COUNT(*) >= 11),
ranked AS (
  SELECT document_type, document_title, documents,
         ROW_NUMBER() OVER (PARTITION BY document_type ORDER BY documents DESC, document_title) AS rn
    FROM titles)
SELECT /*csv*/ document_type, rn AS title_rank, document_title, documents
  FROM ranked
 WHERE rn <= 150
 ORDER BY document_type, rn;

-- Q11B: per type - how many documents have no title, how many titles mention approval / denial, how many distinct titles.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ t.DESCRIPTION AS document_type, COUNT(*) AS documents,
       SUM(CASE WHEN TRIM(d.SUMMARY) IS NULL THEN 1 ELSE 0 END) AS no_title,
       SUM(CASE WHEN UPPER(d.SUMMARY) LIKE '%APPROV%' THEN 1 ELSE 0 END) AS mentions_approved,
       SUM(CASE WHEN UPPER(d.SUMMARY) LIKE '%DENI%' OR UPPER(d.SUMMARY) LIKE '%DENY%' THEN 1 ELSE 0 END) AS mentions_denied,
       COUNT(DISTINCT UPPER(TRIM(d.SUMMARY))) AS distinct_titles
  FROM ML.DOCUMENT d
  JOIN pats p        ON p.pid = d.PID
  JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
 WHERE d.STATUS = 'S' AND t.DESCRIPTION IN ('Office Visit', 'Imaging Report', 'Prior Authorization')
 GROUP BY t.DESCRIPTION
 ORDER BY t.DESCRIPTION;
