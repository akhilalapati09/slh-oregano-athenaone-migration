-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q20) is the report id.
-- Q20 (ONA IT #7). The same images as Q19 by year the image was stored, size band and the stored compression setting
-- (DOCIMAGES.FORMAT), whole database split by whose they are. Sizes in bytes of the stored (compressed) picture.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (  -- the practice's users, as Q6 / etl/ref/oregano/ona_user_pvids.csv: home location NA or a direct child of NA
  SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na))
SELECT /*csv*/ CASE WHEN p.pid IS NULL THEN 'other practices'' patients'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'practice patient, not ONA''s'
            ELSE 'practice patient, ONA document' END AS whose,
       NVL(TO_CHAR(i.DB_CREATE_DATE, 'YYYY'), '<blank>') AS year_stored, CASE WHEN NVL(i.IMAGE_SZ, 0) = 0 THEN '0 - no bytes'
            WHEN i.IMAGE_SZ < 102400 THEN '1 - under 100 KB'
            WHEN i.IMAGE_SZ < 1048576 THEN '2 - 100 KB to 1 MB'
            WHEN i.IMAGE_SZ < 5242880 THEN '3 - 1 to 5 MB'
            ELSE '4 - 5 MB or more' END AS size_band,
       NVL(TO_CHAR(i.FORMAT), '<blank>') AS stored_format_setting,
       COUNT(*) AS images, COUNT(DISTINCT i.SDID) AS notes, ROUND(SUM(NVL(i.IMAGE_SZ, 0)) / 1048576) AS image_mb
  FROM ML.DOCIMAGES i
  LEFT JOIN pats p      ON p.pid = i.PID
  LEFT JOIN ML.DOCUMENT d ON d.SDID = i.SDID
  LEFT JOIN ona ow      ON ow.PVID = d.USRID
  LEFT JOIN ona sg      ON sg.PVID = d.PUBUSER
 GROUP BY CASE WHEN p.pid IS NULL THEN 'other practices'' patients'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'practice patient, not ONA''s'
            ELSE 'practice patient, ONA document' END,
          NVL(TO_CHAR(i.DB_CREATE_DATE, 'YYYY'), '<blank>'), CASE WHEN NVL(i.IMAGE_SZ, 0) = 0 THEN '0 - no bytes'
            WHEN i.IMAGE_SZ < 102400 THEN '1 - under 100 KB'
            WHEN i.IMAGE_SZ < 1048576 THEN '2 - 100 KB to 1 MB'
            WHEN i.IMAGE_SZ < 5242880 THEN '3 - 1 to 5 MB'
            ELSE '4 - 5 MB or more' END, NVL(TO_CHAR(i.FORMAT), '<blank>')
 ORDER BY 1, 2, 3, 4;
