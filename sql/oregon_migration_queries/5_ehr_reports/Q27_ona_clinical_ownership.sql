-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. Each statement is one report: Q27A, Q27B (the file name prefix + A, B).
-- Q27 (ONA lead #28, 12/11: "what exclusion logic do we have in place to make sure we're only grabbing the right ones?").
-- athenaFlow is shared: most clinical rows on ONA patients' charts were entered by other practices. These two reports
-- give the ONA rule the same definition as documents (Q15 / Q6): an ONA user has home location NA or a direct child of NA;
-- an ONA location is NA or a direct child of NA.
-- Q27A: every location of care with its parent and whether it is ONA's - resolves names such as 'Florence Office' and
-- 'Roseburg Office' in our extract (src_entered_location). Names only.
WITH na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA')
SELECT l.LOCID AS locid, l.NAME AS location_name, l.ABBREVNAME AS abbrev, p.NAME AS parent_name,
       CASE WHEN l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na) THEN 'Y' ELSE 'N' END AS is_ona
  FROM ML.LOCREG l LEFT JOIN ML.LOCREG p ON p.LOCID = l.PARENTID
 ORDER BY is_ona DESC, l.NAME;
-- Q27B: clinical rows on PM-linked charts (same patient link as the extract S01-S04, current rows + removed rows) by area,
-- whether the note they were entered in is at an ONA location, and whether the entering user (PUBUSER; immunizations:
-- signer) is an ONA user. Tells how far the location rule and the user rule agree before we pick one.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
onaloc AS (SELECT /*+ MATERIALIZE */ LOCID FROM ML.LOCREG
            WHERE LOCID IN (SELECT LOCID FROM na) OR PARENTID IN (SELECT LOCID FROM na)),
onausr AS (SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
            WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
rows_ AS (
  SELECT 'problems' AS area, pr.SDID AS sdid, pr.PUBUSER AS usr FROM ML.PROBLEM pr
   WHERE pr.PID IN (SELECT pid FROM pats) AND (pr.XID = 1e35 OR pr.CHANGE = 0)
  UNION ALL
  SELECT 'medications', m.SDID, m.PUBUSER FROM ML.MEDICATE m
   WHERE m.PID IN (SELECT pid FROM pats) AND (m.XID = 1e35 OR m.CHANGE = 0)
  UNION ALL
  SELECT 'allergies', a.SDID, a.PUBUSER FROM ML.ALLERGY a
   WHERE a.PID IN (SELECT pid FROM pats) AND (a.XID = 1e35 OR a.CHANGE = 0)
  UNION ALL
  SELECT 'immunizations', i.SDID, i.SIGNEDBYPVID FROM ML.IMMUNIZATION i
   WHERE i.PID IN (SELECT pid FROM pats) AND NVL(i.INACTIVE, 'N') IN ('N', '0')),
flags AS (
  SELECT r.area,
         CASE WHEN ol.LOCID IS NOT NULL THEN 'Y' WHEN d.SDID IS NULL THEN '?' ELSE 'N' END AS ona_location,
         CASE WHEN ou.PVID IS NOT NULL THEN 'Y' ELSE 'N' END AS ona_user
    FROM rows_ r
    LEFT JOIN ML.DOCUMENT d ON d.SDID = r.sdid
    LEFT JOIN onaloc ol ON ol.LOCID = d.LOCOFCARE
    LEFT JOIN onausr ou ON ou.PVID = r.usr)
SELECT area, ona_location, ona_user, COUNT(*) AS item_rows
  FROM flags
 GROUP BY area, ona_location, ona_user
 ORDER BY area, ona_location DESC, ona_user DESC;
