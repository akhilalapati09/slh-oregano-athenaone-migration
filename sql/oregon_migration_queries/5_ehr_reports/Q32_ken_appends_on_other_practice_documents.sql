-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q32) is the report id.
-- Q32 (ONA IT #3, Ken's Appends query of 12/17/2026). Documents owned by a user OUTSIDE Neurology that carry an addendum
-- ('Append', DOCUMENT.XID = main SDID) owned by a Neurology user. Three views, one row set:
--   ken_literal : Ken's own conditions (owner home location abbreviation 'na%' / not 'na%', any chart with an external ID)
--   ours        : our rules - PM-linked ONA charts, ONA users = home location NA or a child of NA, main document neither owned
--                 nor signed by an ONA user (so it does not move today), by main document type and both statuses
--   na_locations: the locations Ken's 'na%' matches, next to ours (is the location set the same?)
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
anyext AS (SELECT /*+ MATERIALIZE */ DISTINCT e.INTERNALID AS pid FROM ML.EXTID e JOIN ML.EXTIDSPACE es
            ON es.EXTERNALSPACE = e.EXTERNALSPACE),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
         WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
appt AS (SELECT DTID FROM ML.DOCTYPES WHERE LOWER(ABBR) = 'append'),
ken AS (
  SELECT d.SDID AS main_id, a.SDID AS append_id, d.PID AS pid
    FROM ML.DOCUMENT d
    JOIN ML.USR u ON u.PVID = d.USRID
    JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION AND NOT LOWER(l.ABBREVNAME) LIKE 'na%'
    JOIN ML.DOCUMENT a ON a.XID = d.SDID AND a.DOCTYPE IN (SELECT DTID FROM appt)
    JOIN ML.USR au ON au.PVID = a.USRID
    JOIN ML.LOCREG al ON al.LOCID = au.HOMELOCATION AND LOWER(al.ABBREVNAME) LIKE 'na%'
   WHERE a.PID IN (SELECT pid FROM anyext)),
ours AS (
  SELECT d.SDID AS main_id, a.SDID AS append_id, d.PID AS pid, dt.DESCRIPTION AS main_type,
         NVL(d.STATUS, '-') AS main_status, NVL(a.STATUS, '-') AS append_status,
         (SELECT COUNT(*) FROM ML.EXTREFERENCES x WHERE x.DOCID = d.SDID) AS main_files
    FROM ML.DOCUMENT d
    JOIN ML.DOCUMENT a ON a.XID = d.SDID AND a.PID = d.PID AND a.DOCTYPE IN (SELECT DTID FROM appt)
    JOIN ML.DOCTYPES dt ON dt.DTID = d.DOCTYPE
   WHERE d.PID IN (SELECT pid FROM pats)
     AND a.USRID IN (SELECT PVID FROM ona)
     AND NOT EXISTS (SELECT 1 FROM ona o WHERE o.PVID = d.USRID)
     AND NOT EXISTS (SELECT 1 FROM ona o WHERE o.PVID = d.PUBUSER)
     AND d.DOCTYPE NOT IN (SELECT DTID FROM appt))
SELECT 'ken_literal' AS view_name, '-' AS main_type, '-' AS main_status, '-' AS append_status,
       COUNT(DISTINCT main_id) AS main_documents, COUNT(DISTINCT append_id) AS appends, COUNT(DISTINCT pid) AS patients,
       0 AS main_documents_with_file
  FROM ken
UNION ALL
SELECT 'ours', main_type,
       CASE main_status WHEN 'S' THEN 'signed' WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold' ELSE 'status ' || main_status END,
       CASE append_status WHEN 'S' THEN 'signed' WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold' ELSE 'status ' || append_status END,
       COUNT(DISTINCT main_id), COUNT(DISTINCT append_id), COUNT(DISTINCT pid),
       COUNT(DISTINCT CASE WHEN main_files > 0 THEN main_id END)
  FROM ours
 GROUP BY main_type, main_status, append_status
UNION ALL
SELECT 'na_locations', l.ABBREVNAME, l.NAME,
       CASE WHEN l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na) THEN 'in our ONA set' ELSE 'NOT in our ONA set' END,
       0, 0, 0, 0
  FROM ML.LOCREG l
 WHERE LOWER(l.ABBREVNAME) LIKE 'na%'
