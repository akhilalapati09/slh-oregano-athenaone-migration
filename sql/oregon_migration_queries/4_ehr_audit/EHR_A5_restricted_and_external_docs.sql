/* EHR_A5_restricted_and_external_docs.sql - privacy and provenance profile of OUR patients' documents (all years).  READ-ONLY, counts only.
   WHY (audit): restricted charts and confidential documents need an explicit client decision before they are copied to a
   new system (README D13); external documents (labs, transcription, C-CDA from other providers) are listed by sender so
   the client can confirm they are part of the legal record to migrate (README D14).
   Heavy: one full pass over DOCUMENT (all years). */

-- Query A. Restricted charts among our patients.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ CASE WHEN pr.SENSITIVECHART = 1 THEN 'Y' ELSE 'N' END AS sensitive_chart,
       CASE WHEN pr.USEREXCLUSIONTYPE = 1 THEN 'Y' ELSE 'N' END AS restricted_user_access,
       COUNT(*) AS patients
  FROM ML.PERSON pr JOIN pats p ON p.pid = pr.PID
 GROUP BY CASE WHEN pr.SENSITIVECHART = 1 THEN 'Y' ELSE 'N' END, CASE WHEN pr.USEREXCLUSIONTYPE = 1 THEN 'Y' ELSE 'N' END
 ORDER BY 1, 2;

-- Query B. Our signed documents (all years) by origin, confidentiality type and external sender (top 100).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ * FROM (   -- ROWNUM, not FETCH FIRST: works on Oracle 11g too
SELECT CASE d.ORIGIN WHEN 'I' THEN 'Internal' WHEN 'E' THEN 'External' ELSE NVL(d.ORIGIN, '<blank>') END AS origin,
       d.CONFTYPE AS confidentiality_type,
       NVL(d.SOURCENAME, '<none>') AS external_sender,
       COUNT(*) AS documents, COUNT(DISTINCT d.PID) AS patients
  FROM ML.DOCUMENT d JOIN pats p ON p.pid = d.PID
 WHERE d.STATUS = 'S'
 GROUP BY CASE d.ORIGIN WHEN 'I' THEN 'Internal' WHEN 'E' THEN 'External' ELSE NVL(d.ORIGIN, '<blank>') END,
          d.CONFTYPE, NVL(d.SOURCENAME, '<none>')
 ORDER BY documents DESC)
 WHERE ROWNUM <= 100;
