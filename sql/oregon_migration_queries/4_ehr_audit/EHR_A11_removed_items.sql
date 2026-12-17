/* EHR_A11_removed_items.sql - are removed / stopped problems, medications and allergies in the extract?
   READ-ONLY, counts + code values only (no patient data).
   WHY: we agreed to migrate stopped items too (README D1, D2) and read only current rows (XID = 1e35). A9 found many removed
   rows (CHANGE 0) but A10 found almost none among the current rows. Query A: do history rows have a newer row (XID = its ID)?
   A removed row WITHOUT one is in no current row, so it is not extracted. Query B: the stop reason of current rows, which sits on
   the row before. Query C: do the removed rows without a newer row have the same item as a current row of the same patient?
   Scope: PM-linked patients. Heavy: self-joins of MEDICATE and PROBLEM - run outside clinic hours. */

-- Query A. History rows: is there a newer row, and is it the current one?
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ x.list_name, x.change_code, x.stop_reason, x.next_row, COUNT(*) AS history_rows,
       COUNT(DISTINCT x.pid) AS patients
  FROM (
  SELECT 'PROBLEM' AS list_name, h.CHANGE AS change_code, NVL(h.STOPREASON, '<blank>') AS stop_reason, h.PID AS pid,
         CASE WHEN n.SPRID IS NULL THEN 'no newer row' WHEN n.XID = 1e35 THEN 'newer row is current'
              ELSE 'newer row is history' END AS next_row
    FROM ML.PROBLEM h JOIN pats p ON p.pid = h.PID
    LEFT JOIN ML.PROBLEM n ON n.SPRID = h.XID AND n.PID = h.PID
   WHERE h.XID <> 1e35
  UNION ALL
  SELECT 'MEDICATION' AS list_name, h.CHANGE AS change_code, NVL(h.STOPREASON, '<blank>') AS stop_reason, h.PID AS pid,
         CASE WHEN n.MID IS NULL THEN 'no newer row' WHEN n.XID = 1e35 THEN 'newer row is current'
              ELSE 'newer row is history' END AS next_row
    FROM ML.MEDICATE h JOIN pats p ON p.pid = h.PID
    LEFT JOIN ML.MEDICATE n ON n.MID = h.XID AND n.PID = h.PID
   WHERE h.XID <> 1e35
  UNION ALL
  SELECT 'ALLERGY' AS list_name, h.CHANGE AS change_code, NVL(h.STOPREASON, '<blank>') AS stop_reason, h.PID AS pid,
         CASE WHEN n.AID IS NULL THEN 'no newer row' WHEN n.XID = 1e35 THEN 'newer row is current'
              ELSE 'newer row is history' END AS next_row
    FROM ML.ALLERGY h JOIN pats p ON p.pid = h.PID
    LEFT JOIN ML.ALLERGY n ON n.AID = h.XID AND n.PID = h.PID
   WHERE h.XID <> 1e35) x
 GROUP BY x.list_name, x.change_code, x.stop_reason, x.next_row
 ORDER BY x.list_name, history_rows DESC;

-- Query B. Current rows by the stop reason recorded on the row before ('<blank>' = no reason, or no row before).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ x.list_name, x.is_active, x.prior_stop_reason, COUNT(DISTINCT x.row_id) AS current_rows,
       COUNT(DISTINCT x.pid) AS patients
  FROM (
  SELECT 'PROBLEM' AS list_name, c.SPRID AS row_id, c.PID AS pid, NVL(h.STOPREASON, '<blank>') AS prior_stop_reason,
         CASE WHEN c.STOPDATE IS NULL OR c.STOPDATE > SYSDATE THEN 1 ELSE 0 END AS is_active
    FROM ML.PROBLEM c JOIN pats p ON p.pid = c.PID
    LEFT JOIN ML.PROBLEM h ON h.XID = c.SPRID AND h.PID = c.PID
   WHERE c.XID = 1e35 AND c.CHANGE NOT IN (10, 11, 12)
  UNION ALL
  SELECT 'MEDICATION' AS list_name, c.MID AS row_id, c.PID AS pid, NVL(h.STOPREASON, '<blank>') AS prior_stop_reason,
         CASE WHEN c.STOPDATE IS NULL OR c.STOPDATE > SYSDATE THEN 1 ELSE 0 END AS is_active
    FROM ML.MEDICATE c JOIN pats p ON p.pid = c.PID
    LEFT JOIN ML.MEDICATE h ON h.XID = c.MID AND h.PID = c.PID
   WHERE c.XID = 1e35 AND c.CHANGE NOT IN (10, 11, 12)
  UNION ALL
  SELECT 'ALLERGY' AS list_name, c.AID AS row_id, c.PID AS pid, NVL(h.STOPREASON, '<blank>') AS prior_stop_reason,
         CASE WHEN c.STOPDATE IS NULL OR c.STOPDATE > SYSDATE THEN 1 ELSE 0 END AS is_active
    FROM ML.ALLERGY c JOIN pats p ON p.pid = c.PID
    LEFT JOIN ML.ALLERGY h ON h.XID = c.AID AND h.PID = c.PID
   WHERE c.XID = 1e35 AND c.CHANGE NOT IN (10, 11, 12)) x
 GROUP BY x.list_name, x.is_active, x.prior_stop_reason
 ORDER BY x.list_name, current_rows DESC;

-- Query C. Removed rows without a newer row: does the patient still have the same item (same name) as a current row?
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ x.list_name, x.stop_reason, x.same_item_current, COUNT(*) AS removed_rows, COUNT(DISTINCT x.pid) AS patients
  FROM (
  SELECT 'PROBLEM' AS list_name, NVL(h.STOPREASON, '<blank>') AS stop_reason, h.PID AS pid,
         CASE WHEN EXISTS (SELECT 1 FROM ML.PROBLEM k WHERE k.PID = h.PID AND k.XID = 1e35
                          AND UPPER(TRIM(k.DESCRIPTION)) = UPPER(TRIM(h.DESCRIPTION))) THEN 'Y' ELSE 'N' END AS same_item_current
    FROM ML.PROBLEM h JOIN pats p ON p.pid = h.PID
   WHERE h.XID <> 1e35 AND h.CHANGE = 0
     AND NOT EXISTS (SELECT 1 FROM ML.PROBLEM n WHERE n.SPRID = h.XID AND n.PID = h.PID)
  UNION ALL
  SELECT 'MEDICATION' AS list_name, NVL(h.STOPREASON, '<blank>') AS stop_reason, h.PID AS pid,
         CASE WHEN EXISTS (SELECT 1 FROM ML.MEDICATE k WHERE k.PID = h.PID AND k.XID = 1e35
                          AND UPPER(TRIM(k.DESCRIPTION)) = UPPER(TRIM(h.DESCRIPTION))) THEN 'Y' ELSE 'N' END AS same_item_current
    FROM ML.MEDICATE h JOIN pats p ON p.pid = h.PID
   WHERE h.XID <> 1e35 AND h.CHANGE = 0
     AND NOT EXISTS (SELECT 1 FROM ML.MEDICATE n WHERE n.MID = h.XID AND n.PID = h.PID)
  UNION ALL
  SELECT 'ALLERGY' AS list_name, NVL(h.STOPREASON, '<blank>') AS stop_reason, h.PID AS pid,
         CASE WHEN EXISTS (SELECT 1 FROM ML.ALLERGY k WHERE k.PID = h.PID AND k.XID = 1e35
                          AND UPPER(TRIM(k.NAME)) = UPPER(TRIM(h.NAME))) THEN 'Y' ELSE 'N' END AS same_item_current
    FROM ML.ALLERGY h JOIN pats p ON p.pid = h.PID
   WHERE h.XID <> 1e35 AND h.CHANGE = 0
     AND NOT EXISTS (SELECT 1 FROM ML.ALLERGY n WHERE n.AID = h.XID AND n.PID = h.PID)) x
 GROUP BY x.list_name, x.stop_reason, x.same_item_current
 ORDER BY x.list_name, removed_rows DESC;
