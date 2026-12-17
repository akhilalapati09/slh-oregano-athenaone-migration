-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q2) is the report id.
-- Q2 (D11). Restricted charts: patients marked sensitive or limited to named users, and their documents.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ CASE WHEN pr.SENSITIVECHART = 1 THEN 'Y' ELSE 'N' END AS sensitive_chart,
       CASE WHEN pr.USEREXCLUSIONTYPE = 1 THEN 'Y' ELSE 'N' END AS limited_to_named_users,
       COUNT(DISTINCT pr.PID) AS patients, COUNT(d.SDID) AS signed_documents
  FROM ML.PERSON pr
  JOIN pats p           ON p.pid = pr.PID
  LEFT JOIN ML.DOCUMENT d ON d.PID = pr.PID AND d.STATUS = 'S'
 WHERE pr.SENSITIVECHART = 1 OR pr.USEREXCLUSIONTYPE = 1
 GROUP BY CASE WHEN pr.SENSITIVECHART = 1 THEN 'Y' ELSE 'N' END, CASE WHEN pr.USEREXCLUSIONTYPE = 1 THEN 'Y' ELSE 'N' END;
