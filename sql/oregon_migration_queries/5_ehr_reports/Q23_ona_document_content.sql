-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q23) is the report id.
-- Q23 (ONA IT cross-check, 12/08). ONA documents (owner OR signer is an ONA user) on the practice's patients, by document
-- type, migration result (Q15 / EHR_S11 rules) and WHAT CONTENT they hold:
--   file + note text / file only        -> the attached file(s) move as they are (S3 + document index)
--   note text only                      -> typed in athenaFlow: the text is in the database (ML.DOCDATA), no file
--   link only (no file, no text)        -> only a web address / viewer link: nothing athena can load
--   nothing (no file, no link, no text) -> empty entry: should be close to 0 - anything here is a gap to explain
-- real_files: attached files that are not web links; link_refs: those that are web addresses.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
na AS (SELECT LOCID FROM ML.LOCREG WHERE UPPER(TRIM(ABBREVNAME)) = 'NA' OR UPPER(TRIM(NAME)) = 'NA'),
ona AS (  -- the practice's users, as Q6 / etl/ref/oregano/ona_user_pvids.csv: home location NA or a direct child of NA
  SELECT /*+ MATERIALIZE */ u.PVID FROM ML.USR u JOIN ML.LOCREG l ON l.LOCID = u.HOMELOCATION
   WHERE l.LOCID IN (SELECT LOCID FROM na) OR l.PARENTID IN (SELECT LOCID FROM na)),
dmap AS (
  SELECT dt.DTID, dt.DESCRIPTION AS doc_type,
         CASE
           WHEN dt.DESCRIPTION IN ('Office Visit', 'Telehealth', 'Virtual Check In', 'Progress Note - Exp', 'Transcription',
                                   'Clinical Visit Summary')
             THEN 'Encounter Document - Progress Note'
           WHEN dt.DESCRIPTION IN ('Office Procedure', '6 Minute Walk')
             THEN 'Encounter Document - Procedure Documentation'
           WHEN dt.DESCRIPTION IN ('Clinic Consult')
             THEN 'Encounter Document - Progress Note'
           WHEN dt.DESCRIPTION IN ('Consult', 'Consultation Report')
             THEN 'Clinical Document - Consult Note'
           WHEN dt.DESCRIPTION IN ('Operative Report', 'Hospital Procedure Report')
             THEN 'Clinical Document - Operative Note'
           WHEN dt.DESCRIPTION IN ('Hospital Discharge Summary', 'Hospital Admission',
                                   'Hospital History ' || CHR(38) || ' Physical')
             THEN 'Clinical Document - Admission/Discharge Summary'
           WHEN dt.DESCRIPTION IN ('Emergency Report')
             THEN 'Clinical Document - Emergency/Urgent Care'
           WHEN dt.DESCRIPTION IN ('Hospital Progress Note', 'Home Care Report', 'Rehab Report', 'Social Work Report',
                                   'Cancer Care Alliance', 'External Other', 'Note to Chart', 'Care Plan',
                                   'Clinical Summary', 'Handout', 'Research Visit', 'Internal Correspondence',
                                   'External Correspondence', 'Rx Refill', 'Medical Letters')
             THEN 'Clinical Document'
           WHEN dt.DESCRIPTION IN ('Lab Report', 'Pathology Report', 'Cytology Report', 'Outside Lab Reports')
             THEN 'Lab Result'
           WHEN dt.DESCRIPTION IN ('Imaging Report', 'Imaging Document', 'Outside Imaging Reports', 'Diagnostic Report Other',
                                   'Vascular Studies', 'Echos', 'EKG Report', 'PFT', 'Sleep Studies', 'Sleep Lab',
                                   'Ancillary Report')
             THEN 'Imaging/Diagnostic Result'
           WHEN dt.DESCRIPTION IN ('Outside Medical Records')
             THEN 'Medical Record Document - Historical Medical Record'
           WHEN dt.DESCRIPTION IN ('Immunizations')
             THEN 'Medical Record Document - Vaccination Record'
           WHEN dt.DESCRIPTION IN ('Phone Note', 'Secure Message', 'Pharmacy Responses', 'Rx Cancel')
             THEN 'Phone Message'
           WHEN dt.DESCRIPTION IN ('Internal Other', 'Prior Authorization')
             THEN 'Admin'
           WHEN dt.DESCRIPTION IN ('Signed Consents', 'Medical Consents', 'Omnibus')
             THEN 'Admin - Consent'
           WHEN dt.DESCRIPTION IN ('Letter', 'Clinic Letter', 'Patient Education Correspondence', 'Patient Portal Eform',
                                   'Disability', 'Workers Comp')
             THEN 'Admin - Signed Forms ' || CHR(38) || ' Letters'
           WHEN dt.DESCRIPTION IN ('Append')
             THEN 'APPEND'
           WHEN dt.DESCRIPTION IN ('Clinical Lists Update', 'Replaced Document', 'Filed in Error', 'Registration Update',
                                   'ZZZ ERROR', 'zzDoNotUse', 'Printed EPCS', 'PCP - Referring Provider')
             THEN 'DROP'
           WHEN dt.DESCRIPTION IN ('Preload', 'ezAccess', 'WCE', 'CHADIS', 'Photographs')
             THEN 'SKIP'
           WHEN dt.DESCRIPTION IS NULL THEN 'SKIP'
           ELSE 'UNMAPPED' END AS category
    FROM ML.DOCTYPES dt),
xf AS (SELECT /*+ MATERIALIZE */ DOCID, COUNT(*) AS n,
                 SUM(CASE WHEN REGEXP_LIKE(TRIM(MONIKER), '^[A-Za-z]{2,}://') THEN 1 ELSE 0 END) AS web
            FROM ML.EXTREFERENCES GROUP BY DOCID),
tx AS (SELECT /*+ MATERIALIZE */ DISTINCT SDID FROM ML.DOCDATA)
SELECT /*csv*/ NVL(m.doc_type, 'type ' || d.DOCTYPE) AS document_type,
       CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END AS migration_result,
       CASE WHEN NVL(xf.n, 0) - NVL(xf.web, 0) > 0 AND t.SDID IS NOT NULL THEN 'file + note text'
            WHEN NVL(xf.n, 0) - NVL(xf.web, 0) > 0 THEN 'file only'
            WHEN t.SDID IS NOT NULL THEN 'note text only'
            WHEN NVL(xf.web, 0) > 0 THEN 'link only (no file, no text)'
            ELSE 'nothing (no file, no link, no text)' END AS content,
       COUNT(*) AS documents,
       NVL(SUM(NVL(xf.n, 0) - NVL(xf.web, 0)), 0) AS real_files, NVL(SUM(xf.web), 0) AS link_refs
  FROM ML.DOCUMENT d
  JOIN pats p       ON p.pid = d.PID
  LEFT JOIN ona ow  ON ow.PVID = d.USRID
  LEFT JOIN ona sg  ON sg.PVID = d.PUBUSER
  LEFT JOIN dmap m  ON m.DTID = d.DOCTYPE
  LEFT JOIN xf      ON xf.DOCID = d.SDID
  LEFT JOIN tx t    ON t.SDID = d.SDID
 WHERE ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL
 GROUP BY NVL(m.doc_type, 'type ' || d.DOCTYPE),
       CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END,
       CASE WHEN NVL(xf.n, 0) - NVL(xf.web, 0) > 0 AND t.SDID IS NOT NULL THEN 'file + note text'
            WHEN NVL(xf.n, 0) - NVL(xf.web, 0) > 0 THEN 'file only'
            WHEN t.SDID IS NOT NULL THEN 'note text only'
            WHEN NVL(xf.web, 0) > 0 THEN 'link only (no file, no text)'
            ELSE 'nothing (no file, no link, no text)' END
 ORDER BY documents DESC;
