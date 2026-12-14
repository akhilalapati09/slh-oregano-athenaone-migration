-- Q6: ONA user list - users whose home location is NA or a direct child of NA (one level only, per the client 12/2).
-- READ-ONLY. Staff only, no patient data. Used to keep documents whose OWNER (DOCUMENT.USRID) or SIGNER (DOCUMENT.PUBUSER)
-- is one of these users (PVID). location_level shows why a user is in: NA itself or a child location of NA.
-- na_locations_found: how many locations are named / abbreviated NA (must be 1; more = ambiguous, check with the client).
-- Runs at night unless it is ticked as daytime in the pack.
WITH na AS (
  SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
locs AS (
  SELECT l.LOCID, 'NA' AS location_level FROM ML.LOCREG l WHERE l.LOCID IN (SELECT LOCID FROM na)
  UNION ALL
  SELECT l.LOCID, 'CHILD OF NA' FROM ML.LOCREG l
   WHERE l.PARENTID IN (SELECT LOCID FROM na) AND l.LOCID NOT IN (SELECT LOCID FROM na))
SELECT /*csv*/ u.PVID, u.LOGINNAME AS login_name, TRIM(u.LASTNAME || ', ' || u.FIRSTNAME) AS staff_name,
       hl.NAME AS home_location, hl.ABBREVNAME AS home_location_abbrev, lc.location_level,
       u.STATUS AS user_status, u.ISRESPPROV AS can_sign,
       (SELECT COUNT(*) FROM na) AS na_locations_found
  FROM ML.USR u
  JOIN locs lc ON lc.LOCID = u.HOMELOCATION
  LEFT JOIN ML.LOCREG hl ON hl.LOCID = u.HOMELOCATION
 ORDER BY lc.location_level, hl.NAME, staff_name
