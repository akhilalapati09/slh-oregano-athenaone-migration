/* EHR_A0_access_check.sql - can the read-only login read every table the segments and audits use?   READ-ONLY, no patient data.
   The preflight (ehr_bridge/preflight.py) proved 18 tables; these are the extra ones used by segments 01, 07, 10 and the
   audits. Run each line with F5 (Run Script): each prints one count; an ORA-00942 / ORA-01031 means the client must
   grant SELECT on that table to ONASMARTLINKS (read-only grant). */
SELECT /*csv*/ 'MASTERDIAGNOSIS' AS tbl, COUNT(*) AS readable FROM ML.MASTERDIAGNOSIS WHERE ROWNUM <= 1;
SELECT /*csv*/ 'FAMILYHEALTHHISTORY' AS tbl, COUNT(*) AS readable FROM ML.FAMILYHEALTHHISTORY WHERE ROWNUM <= 1;
SELECT /*csv*/ 'FHXRELATIONSHIP' AS tbl, COUNT(*) AS readable FROM ML.FHXRELATIONSHIP WHERE ROWNUM <= 1;
SELECT /*csv*/ 'DOCCONTB' AS tbl, COUNT(*) AS readable FROM ML.DOCCONTB WHERE ROWNUM <= 1;
SELECT /*csv*/ 'ML_MERGEAUDIT' AS tbl, COUNT(*) AS readable FROM ML.ML_MERGEAUDIT WHERE ROWNUM <= 1;
