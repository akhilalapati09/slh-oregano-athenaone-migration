-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q15) is the report id.
-- Q15 (ONA IT #2, #3). Every document of the practice's patients (PM-linked charts), by document type, athenaOne category,
-- who it belongs to (ONA user as owner and / or signer, or neither) and the migration result - the same rules, in the
-- same order, as the document extract (EHR_S11). Attached files: rows in ML.EXTREFERENCES (one document can have
-- several); web_link_files: those that are web addresses, not files. ona_users: size of the ONA user list (expect 400).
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
            FROM ML.EXTREFERENCES GROUP BY DOCID)
SELECT /*csv*/ NVL(m.doc_type, 'type ' || d.DOCTYPE) AS document_type,
       CASE WHEN m.category IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN '-' ELSE NVL(m.category, '-') END AS athena_category,
       CASE WHEN ow.PVID IS NOT NULL AND sg.PVID IS NOT NULL THEN 'owner and signer'
            WHEN ow.PVID IS NOT NULL THEN 'owner only' WHEN sg.PVID IS NOT NULL THEN 'signer only'
            ELSE 'neither (other practice)' END AS ona_user_role,
       CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END AS migration_result,
       COUNT(*) AS documents, COUNT(DISTINCT d.PID) AS patients,
       SUM(CASE WHEN xf.n > 0 THEN 1 ELSE 0 END) AS documents_with_file, NVL(SUM(xf.n), 0) AS attached_files,
       NVL(SUM(xf.web), 0) AS web_link_files,
       MIN(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000
                THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS first_year,
       MAX(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000
                THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS last_year,
       (SELECT COUNT(*) FROM ona) AS ona_users
  FROM ML.DOCUMENT d
  JOIN pats p       ON p.pid = d.PID
  LEFT JOIN ona ow  ON ow.PVID = d.USRID
  LEFT JOIN ona sg  ON sg.PVID = d.PUBUSER
  LEFT JOIN dmap m  ON m.DTID = d.DOCTYPE
  LEFT JOIN xf      ON xf.DOCID = d.SDID
 GROUP BY NVL(m.doc_type, 'type ' || d.DOCTYPE),
          CASE WHEN m.category IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN '-' ELSE NVL(m.category, '-') END,
          CASE WHEN ow.PVID IS NOT NULL AND sg.PVID IS NOT NULL THEN 'owner and signer'
            WHEN ow.PVID IS NOT NULL THEN 'owner only' WHEN sg.PVID IS NOT NULL THEN 'signer only'
            ELSE 'neither (other practice)' END,
          CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END
 ORDER BY documents DESC;
