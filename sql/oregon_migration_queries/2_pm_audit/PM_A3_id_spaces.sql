/* =====================================================================================================
   PM_A3_id_spaces.sql  -  PM database (athenaPractice 25.0, SQL Server, dbo)   READ ONLY.   COUNTS ONLY, NO PHI.
   Which external ID spaces does the PM database know, and how many of the migrated patients have an ID in each?

   WHY : the clinical extract finds a patient's EHR chart through ONE ID space (1488220451000640). Compare this list with
         the EHR's own list (4_ehr_audit/EHR_A1_external_id_spaces.sql) to confirm that no space holding the practice's
         patients is missed. A space is added to the extract only when the client confirms it is the practice's: this EHR
         is shared, and the same ID in another space can be another person.
   RUN : SSMS -> connect to the PM database (live, read-only, or the restored copy) -> run the whole file (F5) -> 3 grids.
         Running it anywhere else stops at the first line with 'Wrong database ...'. 'No ID space tables' = this PM database
         has no EXTID / EXTIDSPACE table, so the EHR list (A1) is the only list.
   id_space is text on purpose: Excel rounds a 16-digit number. Do not open and re-save the results in Excel.
   SOURCE TABLES : EXTIDSPACE (spaces), EXTID (one ID per patient per space; INTERNALID = PatientProfile.PId),
                   PatientProfile, MedLists (patient status).
   RULES : patient included = status not 'Obsolete%' and pstatus <> 'O' (as PM_A1).
   ===================================================================================================== */
SET NOCOUNT ON;
SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED;   -- reporting read; never blocks live PM users

IF OBJECT_ID('dbo.PatientProfile') IS NULL OR OBJECT_ID('dbo.MedLists') IS NULL
    THROW 50001, 'Wrong database: connect to the PM database (athenaPractice, dbo.PatientProfile) and run again.', 1;
IF OBJECT_ID('dbo.EXTID') IS NULL OR OBJECT_ID('dbo.EXTIDSPACE') IS NULL
    THROW 50002, 'No ID space tables: this PM database has no dbo.EXTID / dbo.EXTIDSPACE.', 1;

-- N1. Every ID space: rows, patients, migrated patients, and migrated patients whose ID in the space = their PM PatientId.
SELECT CAST(COALESCE(s.EXTERNALSPACE, x.EXTERNALSPACE) AS varchar(20))               AS id_space,
       COALESCE(s.DESCRIPTION, '<space not in EXTIDSPACE>')                          AS description,
       ISNULL(x.id_rows, 0)                                                          AS id_rows,
       ISNULL(x.pm_patients, 0)                                                      AS pm_patients,
       ISNULL(x.included_patients, 0)                                                AS included_patients,
       ISNULL(x.id_equals_patientid, 0)                                              AS included_id_equals_patientid,
       CASE WHEN COALESCE(s.EXTERNALSPACE, x.EXTERNALSPACE) = 1488220451000640
            THEN 'USED BY THE EXTRACT' ELSE '' END                                   AS note
  FROM dbo.EXTIDSPACE s
  FULL JOIN (SELECT e.EXTERNALSPACE, COUNT(*) AS id_rows, COUNT(DISTINCT pp.PatientProfileId) AS pm_patients,
                    COUNT(DISTINCT CASE WHEN inc.included = 1 THEN pp.PatientProfileId END) AS included_patients,
                    COUNT(DISTINCT CASE WHEN inc.included = 1 AND LTRIM(RTRIM(e.EXTERNALID)) = LTRIM(RTRIM(pp.PatientId))
                                        THEN pp.PatientProfileId END) AS id_equals_patientid
               FROM dbo.EXTID e
               LEFT JOIN dbo.PatientProfile pp ON pp.PId = e.INTERNALID
               LEFT JOIN dbo.MedLists st       ON st.MedListsId = pp.PatientStatusMId
              CROSS APPLY (SELECT CASE WHEN pp.PatientProfileId IS NULL THEN 0
                                       WHEN ISNULL(st.Description, '') LIKE 'Obsolete%' OR ISNULL(pp.pstatus, 'A') = 'O'
                                       THEN 0 ELSE 1 END AS included) inc
              GROUP BY e.EXTERNALSPACE) x ON x.EXTERNALSPACE = s.EXTERNALSPACE
 ORDER BY included_patients DESC, id_rows DESC;

-- N2. Migrated patients: covered by the extract's space, only by another space, or by none.
SELECT CASE WHEN c.in_ours = 1 THEN '1 has an ID in the space the extract uses'
            WHEN c.spaces > 0 THEN '2 ONLY in other spaces (possibly missed)'
            ELSE '3 no external ID at all' END                                       AS coverage,
       COUNT(*)                                                                      AS included_patients
  FROM dbo.PatientProfile pp
  LEFT JOIN dbo.MedLists st ON st.MedListsId = pp.PatientStatusMId
 CROSS APPLY (SELECT COUNT(DISTINCT e.EXTERNALSPACE) AS spaces,
                     ISNULL(MAX(CASE WHEN e.EXTERNALSPACE = 1488220451000640 THEN 1 ELSE 0 END), 0) AS in_ours
                FROM dbo.EXTID e WHERE e.INTERNALID = pp.PId) c
 WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
 GROUP BY CASE WHEN c.in_ours = 1 THEN '1 has an ID in the space the extract uses'
               WHEN c.spaces > 0 THEN '2 ONLY in other spaces (possibly missed)'
               ELSE '3 no external ID at all' END
 ORDER BY coverage;

-- N3. Where the patients of N2 line 2 are: the other spaces they have an ID in.
SELECT CAST(e.EXTERNALSPACE AS varchar(20))                                          AS id_space,
       COALESCE(s.DESCRIPTION, '<space not in EXTIDSPACE>')                          AS description,
       COUNT(DISTINCT pp.PatientProfileId)                                           AS included_patients_only_in_other_spaces
  FROM dbo.PatientProfile pp
  JOIN dbo.EXTID e           ON e.INTERNALID = pp.PId
  LEFT JOIN dbo.EXTIDSPACE s ON s.EXTERNALSPACE = e.EXTERNALSPACE
  LEFT JOIN dbo.MedLists st  ON st.MedListsId = pp.PatientStatusMId
 WHERE ISNULL(st.Description, '') NOT LIKE 'Obsolete%' AND ISNULL(pp.pstatus, 'A') <> 'O'
   AND NOT EXISTS (SELECT 1 FROM dbo.EXTID o WHERE o.INTERNALID = pp.PId AND o.EXTERNALSPACE = 1488220451000640)
 GROUP BY e.EXTERNALSPACE, s.DESCRIPTION
 ORDER BY included_patients_only_in_other_spaces DESC;
