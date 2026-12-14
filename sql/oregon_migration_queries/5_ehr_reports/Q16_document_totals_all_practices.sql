-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q16) is the report id.
-- Q16 (ONA IT #3: 'seems low'). The whole athenaFlow database, so the totals can be compared: every document, split by
-- whether the chart is one of the practice's patients (PM-linked) and whether an ONA user owns or signed it, signed or
-- not. The documents that can move are the ones on a practice patient AND owned / signed by ONA (Q15 has the rest).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (  -- the practice's users, as Q6 / etl/ref/oregano/ona_user_pvids.csv: home location NA or a direct child of NA
  SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
xf AS (SELECT /*+ MATERIALIZE */ DOCID, COUNT(*) AS n,
                 SUM(CASE WHEN REGEXP_LIKE(TRIM(MONIKER), '^[A-Za-z]{2,}://') THEN 1 ELSE 0 END) AS web
            FROM ML.EXTREFERENCES GROUP BY DOCID)
SELECT /*csv*/ CASE WHEN p.pid IS NOT NULL THEN 'Y' ELSE 'N' END AS practice_patient_chart,
       CASE WHEN ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL THEN 'Y' ELSE 'N' END AS ona_owner_or_signer,
       CASE WHEN d.STATUS = 'S' THEN 'signed' ELSE 'not signed' END AS signed,
       COUNT(*) AS documents, COUNT(DISTINCT d.PID) AS charts,
       SUM(CASE WHEN xf.n > 0 THEN 1 ELSE 0 END) AS documents_with_file, NVL(SUM(xf.n), 0) AS attached_files,
       SUM(CASE WHEN NVL(xf.n, 0) = 0 THEN 1 ELSE 0 END) AS documents_text_only
  FROM ML.DOCUMENT d
  LEFT JOIN pats p   ON p.pid = d.PID
  LEFT JOIN ona ow   ON ow.PVID = d.USRID
  LEFT JOIN ona sg   ON sg.PVID = d.PUBUSER
  LEFT JOIN xf       ON xf.DOCID = d.SDID
 GROUP BY CASE WHEN p.pid IS NOT NULL THEN 'Y' ELSE 'N' END,
          CASE WHEN ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL THEN 'Y' ELSE 'N' END,
          CASE WHEN d.STATUS = 'S' THEN 'signed' ELSE 'not signed' END
 ORDER BY 1 DESC, 2 DESC, 3;
