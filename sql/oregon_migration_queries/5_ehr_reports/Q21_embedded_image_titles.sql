-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q21) is the report id.
-- Q21 (ONA IT #7). What the stored images are, from the title given when the image was pasted into the note (most common
-- titles, practice patients' ONA notes only). Only titles used on 11 or more images (a title on fewer could point to a
-- person), as Q10.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (  -- the practice's users, as Q6 / etl/ref/oregano/ona_user_pvids.csv: home location NA or a direct child of NA
  SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na))
SELECT /*csv*/ NVL(TRIM(i.TITLE), '<no title>') AS image_title, COUNT(*) AS images, COUNT(DISTINCT i.SDID) AS notes,
       ROUND(SUM(NVL(i.IMAGE_SZ, 0)) / 1048576) AS image_mb
  FROM ML.DOCIMAGES i
  JOIN pats p           ON p.pid = i.PID
  JOIN ML.DOCUMENT d    ON d.SDID = i.SDID
  LEFT JOIN ona ow      ON ow.PVID = d.USRID
  LEFT JOIN ona sg      ON sg.PVID = d.PUBUSER
 WHERE ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL
 GROUP BY NVL(TRIM(i.TITLE), '<no title>')
HAVING COUNT(*) >= 11
 ORDER BY images DESC;
