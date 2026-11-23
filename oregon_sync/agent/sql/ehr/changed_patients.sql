/* changed_patients.sql - PM PatientIds whose athenaFlow EHR rows were created or updated at or after :since.        READ-ONLY.
   Used by  : oregon_sync/agent/sources/ehr.py EhrSource.changed_patients(since); the agent re-extracts these patients with
              the signed-off by-person segment queries. One statement, SELECT only, Oracle 11g syntax (no WITH, no 12c+).
   Bind     : :since = database server time 'YYYY-MM-DDTHH24:MI:SS' as returned by EhrSource.server_time() at the start of the
              previous run (validated in Python before it is sent), converted with an explicit format mask. The table
              columns are compared bare (no function around them) so an index on them can be used.
   Link     : as EHR_S00 - ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID, e.EXTERNALSPACE = 1488220451000640 (PM
              interface ID space), PM PatientId = TRIM(e.EXTERNALID). The S00 chart rules (ISPATIENT, obsolete duplicate
              charts) are not applied here: a superset is safe, the extract applies them.
   Shape    : the ten branches are combined with UNION (not UNION ALL), so the changed PIDs are de-duplicated before the
              EXTID / PERSON joins (one row per changed chart, not one per changed OBS / DOCUMENT row); the outer DISTINCT
              then folds several charts linked to the same PM PatientId.
   Columns  : checked in the athenaFlow data dictionary (etl/meta/emr_dictionary/columns.csv). All ten tables have all three:
                table                PID (patient link)          DB_CREATE_DATE      DB_UPDATED_DATE
                PERSON               NUMBER(38,0) (the key)      DATE                DATE
                APPT                 NUMBER(38,0) nullable       DATE                DATE
                DOCUMENT             NUMBER(38,0)                DATE                DATE
                PROBLEM              NUMBER(38,0)                DATE                DATE
                MEDICATE             NUMBER(38,0)                DATE                DATE
                ALLERGY              NUMBER(38,0)                DATE                DATE
                OBS                  NUMBER(38,0)                DATE                DATE
                ORDERS               NUMBER(38,0)                DATE                DATE
                IMMUNIZATION         NUMBER(19,0)                DATE                DATE
                FAMILYHEALTHHISTORY  NUMBER(38,0)                DATE                DATE
              EXTID: INTERNALID NUMBER(38,0) (= PERSON.PID), EXTERNALID VARCHAR2(20), EXTERNALSPACE NUMBER(38,0).
              Nullable per the dictionary: APPT.PID (rows without a patient drop out at the join) and both dates in every
              table except FAMILYHEALTHHISTORY and IMMUNIZATION (a row with both dates NULL is never seen as changed). */
SELECT DISTINCT TRIM(e.EXTERNALID) AS pm_patient_id
  FROM (SELECT PID FROM ML.PERSON WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                     OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.APPT WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                   OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.DOCUMENT WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                       OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.PROBLEM WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                      OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.MEDICATE WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                       OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.ALLERGY WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                      OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.OBS WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                  OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.ORDERS WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                     OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.IMMUNIZATION WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                           OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
        UNION
        SELECT PID FROM ML.FAMILYHEALTHHISTORY WHERE DB_CREATE_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
                                                  OR DB_UPDATED_DATE >= TO_DATE(:since, 'YYYY-MM-DD"T"HH24:MI:SS')
       ) chg
  JOIN ML.EXTID e  ON e.INTERNALID = chg.PID AND e.EXTERNALSPACE = 1488220451000640
  JOIN ML.PERSON p ON p.PID = e.INTERNALID
 WHERE TRIM(e.EXTERNALID) IS NOT NULL;
