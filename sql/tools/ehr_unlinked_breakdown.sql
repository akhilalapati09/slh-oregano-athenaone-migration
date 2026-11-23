/* ehr_unlinked_breakdown.sql - WHY do some EHR charts have no PM PatientId?          READ-ONLY, counts only (no names, no IDs).
   Run on ONA0067 in SQL Developer (connection cpoemr), F5. Oracle 11g syntax.
   Every EHR chart (ML.PERSON) with NO ID in our PM ID space (1488220451000640, "MIK-NEUROLOGY"), grouped by the facts that
   explain it:
     ispatient      N = not a patient at all (provider, contact, guarantor-only record) -> not migrated, nothing to fix
     pstatus        O = obsolete/merged duplicate (the surviving chart holds the link); X deceased; I inactive
     home_location  a location that is not one of this practice's = another practice sharing the EHR
     other_id_space carries an ID from another PM / interface ID space instead = another practice or an old system
     looks_like_test name starts TEST / ZZ / XX or contains DO NOT USE = test or training chart
     has_signed_docs N = empty shell chart (no clinical documents)
   Rows with ispatient Y, pstatus A, one of OUR locations, no other ID space, real documents = the client must explain them
   (registered in the EHR only / PM link missing). */
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
oth AS (SELECT /*+ MATERIALIZE */ INTERNALID AS pid, MIN(EXTERNALSPACE) AS other_space
          FROM ML.EXTID WHERE EXTERNALSPACE <> 1488220451000640 GROUP BY INTERNALID),
dsum AS (SELECT /*+ MATERIALIZE */ PID AS pid, MAX(DB_CREATE_DATE) AS last_doc
           FROM ML.DOCUMENT WHERE STATUS = 'S' GROUP BY PID)
SELECT /*csv*/
       NVL(pr.ISPATIENT, '-')                                                     AS ispatient,
       NVL(pr.PSTATUS, 'A')                                                       AS pstatus,
       NVL(l.NAME, '<no home location>')                                          AS home_location,
       CASE WHEN o.pid IS NULL THEN '<none>' ELSE NVL(s.DESCRIPTION, '<unnamed space>') END AS other_id_space,
       CASE WHEN UPPER(pr.LASTNAME) LIKE 'TEST%' OR UPPER(pr.LASTNAME) LIKE 'ZZ%' OR UPPER(pr.LASTNAME) LIKE 'XX%'
                 OR UPPER(pr.LASTNAME) LIKE '%DO NOT USE%' THEN 'Y' ELSE 'N' END AS looks_like_test,
       CASE WHEN d.pid IS NULL THEN 'N' ELSE 'Y' END                              AS has_signed_docs,
       COUNT(*)                                                                   AS charts,
       TO_CHAR(MIN(pr.DB_CREATE_DATE), 'YYYY')                                    AS first_created,
       TO_CHAR(MAX(pr.DB_CREATE_DATE), 'YYYY')                                    AS last_created,
       TO_CHAR(MAX(d.last_doc), 'YYYY')                                           AS last_document_year
  FROM ML.PERSON pr
  LEFT JOIN pats p           ON p.pid = pr.PID
  LEFT JOIN oth o            ON o.pid = pr.PID
  LEFT JOIN ML.EXTIDSPACE s  ON s.EXTERNALSPACE = o.other_space
  LEFT JOIN dsum d           ON d.pid = pr.PID
  LEFT JOIN ML.LOCREG l      ON l.LOCID = pr.HOMELOCATION
 WHERE p.pid IS NULL
 GROUP BY NVL(pr.ISPATIENT, '-'), NVL(pr.PSTATUS, 'A'), NVL(l.NAME, '<no home location>'),
          CASE WHEN o.pid IS NULL THEN '<none>' ELSE NVL(s.DESCRIPTION, '<unnamed space>') END,
          CASE WHEN UPPER(pr.LASTNAME) LIKE 'TEST%' OR UPPER(pr.LASTNAME) LIKE 'ZZ%' OR UPPER(pr.LASTNAME) LIKE 'XX%'
                    OR UPPER(pr.LASTNAME) LIKE '%DO NOT USE%' THEN 'Y' ELSE 'N' END,
          CASE WHEN d.pid IS NULL THEN 'N' ELSE 'Y' END
 ORDER BY charts DESC;
