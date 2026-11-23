/* ehr_access_check.sql - run in SQL Developer on the EHR connection (cpoemr) when queries fail with
   ORA-00942 "table or view does not exist" or ORA-01031 "insufficient privileges". READ-ONLY, no patient data.
   Run as a script (F5) and send back the output. */

-- 1. Who am I connected as, and which schema do unqualified names resolve to
SELECT USER AS my_login, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') AS current_schema,
       SYS_CONTEXT('USERENV', 'DB_NAME') AS db_name FROM dual;

-- 2. Can I see the EHR tables at all? (the EHR tables live in schema ML)
SELECT owner, table_name FROM all_tables WHERE table_name IN ('PERSON', 'EXTID', 'EXTIDSPACE', 'DOCUMENT') ORDER BY owner;

-- 3. Are there views / synonyms I can use instead (reporting views such as VPERSON, VCDS_PATIENTPROFILE)
SELECT owner, object_name, object_type FROM all_objects
 WHERE object_name IN ('PERSON', 'EXTID', 'EXTIDSPACE', 'VPERSON', 'VCDS_PATIENTPROFILE', 'FHIR_PATIENTVIEW', 'FHIRR4_PATIENTVIEW')
 ORDER BY object_name, owner;

-- 4. Which schemas I can read anything from, and how many objects in each
SELECT owner, COUNT(*) AS objects FROM all_objects WHERE object_type IN ('TABLE', 'VIEW') GROUP BY owner ORDER BY objects DESC;

-- 5. My roles and privileges (shows whether I have read access granted)
SELECT 'role' AS kind, granted_role AS name FROM user_role_privs
UNION ALL SELECT 'system priv', privilege FROM user_sys_privs
UNION ALL SELECT 'table priv', owner || '.' || table_name || ' ' || privilege FROM user_tab_privs
 WHERE table_name IN ('PERSON', 'EXTID', 'EXTIDSPACE', 'VPERSON', 'VCDS_PATIENTPROFILE');

-- 6. If step 2 shows ML.PERSON, this should now work (count only):
SELECT COUNT(*) AS ehr_patients FROM ML.PERSON WHERE ISPATIENT = 'Y';
