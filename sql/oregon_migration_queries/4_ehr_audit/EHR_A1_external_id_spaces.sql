/* EHR_A1_external_id_spaces.sql - which external systems (PM interfaces, labs, HIEs) have patient IDs in this EHR, and how many of OUR
   patients (linked to the PM ID space MIK-NEUROLOGY) also carry an ID from each.            READ-ONLY, counts only.
   WHY: a second PM-type ID space = another practice / billing system sharing this EHR. Our patients who also appear there
   are shared patients: their chart may hold notes from that other practice (handled by the location allowlist, A2) and
   the client must confirm our ID space is the right and only one for this practice (README D12).
   Heavy: one pass over EXTID. */
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
agg AS (
  SELECT e.EXTERNALSPACE, COUNT(DISTINCT e.INTERNALID) AS persons,
         COUNT(DISTINCT CASE WHEN p.pid IS NOT NULL THEN e.INTERNALID END) AS our_patients_also_here
    FROM ML.EXTID e LEFT JOIN pats p ON p.pid = e.INTERNALID
   GROUP BY e.EXTERNALSPACE)
SELECT /*csv*/ a.EXTERNALSPACE AS id_space, NVL(s.DESCRIPTION, '<no description>') AS description,
       s.UNIQUEIDS AS ids_unique, a.persons, a.our_patients_also_here,
       CASE WHEN a.EXTERNALSPACE = 1488220451000640 THEN 'OUR PM ID SPACE' END AS note
  FROM agg a LEFT JOIN ML.EXTIDSPACE s ON s.EXTERNALSPACE = a.EXTERNALSPACE
 ORDER BY a.persons DESC;
