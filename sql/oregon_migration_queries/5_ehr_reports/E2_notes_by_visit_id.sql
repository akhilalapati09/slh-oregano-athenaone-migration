-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (E2) is the report id.
-- E2. Signed notes by type: visit ID filled, shape of the visit ID (digits shown as #), linked to an appointment.
--     PM visit ticket numbers look like ###### (6 digits) - if visit IDs here look the same, they may be PM tickets.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(t.DESCRIPTION, '<no type>') AS note_type,
       NVL(REGEXP_REPLACE(TRIM(d.VISITID), '[0-9]', '#'), '<blank>') AS visit_id_shape,
       CASE WHEN EXISTS (SELECT 1 FROM ML.APPT a WHERE a.DOCID = d.SDID) THEN 'Y' ELSE 'N' END AS linked_to_appointment,
       COUNT(*) AS notes, COUNT(DISTINCT d.PID) AS patients
  FROM ML.DOCUMENT d
  JOIN pats p             ON p.pid = d.PID
  LEFT JOIN ML.DOCTYPES t ON t.DTID = d.DOCTYPE
 WHERE d.STATUS = 'S'
 GROUP BY NVL(t.DESCRIPTION, '<no type>'), NVL(REGEXP_REPLACE(TRIM(d.VISITID), '[0-9]', '#'), '<blank>'),
          CASE WHEN EXISTS (SELECT 1 FROM ML.APPT a WHERE a.DOCID = d.SDID) THEN 'Y' ELSE 'N' END
HAVING COUNT(*) >= 11
 ORDER BY notes DESC;
