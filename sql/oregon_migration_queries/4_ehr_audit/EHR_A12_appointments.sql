/* EHR_A12_appointments.sql - whose are the appointments in the EHR?   READ-ONLY, counts and names only.
   WHY: the appointment file comes from PM. The EHR also holds appointments of our patients (2026-11-25: 11,981 future,
   all from an interface, PM copy 4,982). The EHR is shared, so our patients can have another practice's appointments.
   Query A: future scheduled appointments by appointment book, its location and its user's home location. Query B: the same by
   month, and how many were created since the PM copy was taken.
   Query C / D: which interface fills them and on which ID space; shape of the external ID.
   Reading: a book of our practice whose total is close to PM_A4 R3 = the same schedule; other books are not ours.
   Scope: PM-linked patients. Status 0 = scheduled (dictionary; EHR_A12 run shows 0-3 only). Oracle 11g syntax. */

-- Query A. Future scheduled appointments by book.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
sched AS (
  SELECT t.PID, t.APPTDATE, t.EXTAPPTID, t.DB_CREATE_DATE, TO_NUMBER(REGEXP_SUBSTR(t.BOOKLIST, '-?[0-9]+')) AS book_id
    FROM ML.APPT t JOIN pats p ON p.pid = t.PID
   WHERE t.APPTDATE >= TRUNC(SYSDATE) AND t.APPTSTATUS = 0)
SELECT /*csv*/ NVL(b.NAME, '<no book>') AS book, b.BOOKTYPE AS book_type, bl.NAME AS book_location, ul.NAME AS user_home_location,
       COUNT(*) AS future_scheduled, COUNT(DISTINCT a.PID) AS patients, COUNT(a.EXTAPPTID) AS from_interface,
       MIN(LENGTH(a.EXTAPPTID)) AS ext_id_min_length, MAX(LENGTH(a.EXTAPPTID)) AS ext_id_max_length,
       SUM(CASE WHEN REGEXP_LIKE(a.EXTAPPTID, '^[0-9]+$') THEN 1 ELSE 0 END) AS ext_id_digits_only,
       TO_CHAR(MIN(a.APPTDATE), 'MM/DD/YYYY') AS first_date, TO_CHAR(MAX(a.APPTDATE), 'MM/DD/YYYY') AS last_date
  FROM sched a
  LEFT JOIN ML.BOOK b    ON b.ID = a.book_id
  LEFT JOIN ML.LOCREG bl ON bl.LOCID = b.LOCID
  LEFT JOIN ML.USR u     ON u.PVID = b.USERID
  LEFT JOIN ML.LOCREG ul ON ul.LOCID = u.HOMELOCATION
 GROUP BY NVL(b.NAME, '<no book>'), b.BOOKTYPE, bl.NAME, ul.NAME
 ORDER BY future_scheduled DESC;

-- Query B. Future scheduled appointments per month and user home location; created on / after 11/15/2026 = after the PM backup.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
sched AS (
  SELECT t.PID, t.APPTDATE, t.DB_CREATE_DATE, TO_NUMBER(REGEXP_SUBSTR(t.BOOKLIST, '-?[0-9]+')) AS book_id
    FROM ML.APPT t JOIN pats p ON p.pid = t.PID
   WHERE t.APPTDATE >= TRUNC(SYSDATE) AND t.APPTSTATUS = 0)
SELECT /*csv*/ TO_CHAR(a.APPTDATE, 'YYYY-MM') AS appt_month, NVL(ul.NAME, '<no user>') AS user_home_location,
       COUNT(*) AS future_scheduled, SUM(CASE WHEN a.DB_CREATE_DATE >= DATE '2026-11-15' THEN 1 ELSE 0 END) AS created_since_11_15
  FROM sched a
  LEFT JOIN ML.BOOK b    ON b.ID = a.book_id
  LEFT JOIN ML.USR u     ON u.PVID = b.USERID
  LEFT JOIN ML.LOCREG ul ON ul.LOCID = u.HOMELOCATION
 GROUP BY TO_CHAR(a.APPTDATE, 'YYYY-MM'), NVL(ul.NAME, '<no user>')
 ORDER BY appt_month, future_scheduled DESC;

-- Query C. LinkLogic import relationships for demographics (8) and appointments (18) and the ID space each one matches patients on.
SELECT /*csv*/ t.TASKCLASS AS task_class, q.NAME AS relationship, t.DESCRIPTION AS task_description,
       TO_CHAR(t.EXTIDSPACE) AS id_space, s.DESCRIPTION AS id_space_name, COUNT(*) AS task_types
  FROM ML.L3TASKTYPE t
  LEFT JOIN ML.L3QUALIFIER q ON q.QUALID = t.QUALIFIER
  LEFT JOIN ML.EXTIDSPACE s  ON s.EXTERNALSPACE = t.EXTIDSPACE
 WHERE t.TASKCLASS IN (8, 18)
 GROUP BY t.TASKCLASS, q.NAME, t.DESCRIPTION, TO_CHAR(t.EXTIDSPACE), s.DESCRIPTION
 ORDER BY t.TASKCLASS, relationship;

-- Query D. Shape of the external appointment ID (numbers shown as #) by the book user's home location (11 or more patients).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(ul.NAME, '<no user>') AS user_home_location,
       NVL(REGEXP_REPLACE(t.EXTAPPTID, '[0-9]+', '#'), '<blank>') AS ext_id_shape,
       MIN(LENGTH(t.EXTAPPTID)) AS min_length, MAX(LENGTH(t.EXTAPPTID)) AS max_length,
       COUNT(*) AS future_scheduled, COUNT(DISTINCT t.PID) AS patients
  FROM ML.APPT t JOIN pats p ON p.pid = t.PID
  LEFT JOIN ML.BOOK b    ON b.ID = TO_NUMBER(REGEXP_SUBSTR(t.BOOKLIST, '-?[0-9]+'))
  LEFT JOIN ML.USR u     ON u.PVID = b.USERID
  LEFT JOIN ML.LOCREG ul ON ul.LOCID = u.HOMELOCATION
 WHERE t.APPTDATE >= TRUNC(SYSDATE) AND t.APPTSTATUS = 0
 GROUP BY NVL(ul.NAME, '<no user>'), NVL(REGEXP_REPLACE(t.EXTAPPTID, '[0-9]+', '#'), '<blank>')
HAVING COUNT(DISTINCT t.PID) >= 11
 ORDER BY future_scheduled DESC;
