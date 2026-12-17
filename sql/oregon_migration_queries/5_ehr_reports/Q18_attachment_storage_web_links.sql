-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q18) is the report id.
-- Q18 (ONA IT #6). Where the practice's patients' attached files point: web link, network file share or a PC's own drive,
-- with the web site / share (never the rest of the address or the file name, which can hold a patient name), the document
-- type and whether the document itself would move (rules as Q15). A web link has no file to copy: athena cannot load it.
-- CHR(92) is the backslash character; '/' in a network path counts as a backslash.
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
refs AS (
  SELECT x.DOCID, d.PID, d.STATUS, d.CONFTYPE, d.DOCTYPE, d.USRID, d.PUBUSER, d.CLINICALDATE,
         REGEXP_REPLACE(TRIM(x.MONIKER), '://[^/@]*@', '://') AS ref_web, REPLACE(TRIM(x.MONIKER), '/', CHR(92)) AS ref_path
    FROM ML.EXTREFERENCES x JOIN ML.DOCUMENT d ON d.SDID = x.DOCID JOIN pats p ON p.pid = d.PID)
SELECT /*csv*/ CASE WHEN ref_web IS NULL THEN 'no reference'
                    WHEN REGEXP_LIKE(ref_web, '^[A-Za-z]{2,}://') THEN 'web link'
                    WHEN SUBSTR(ref_path, 1, 2) = CHR(92) || CHR(92) THEN 'network file share'
                    WHEN SUBSTR(ref_path, 2, 1) = ':' THEN 'local drive of a PC'
                    ELSE 'other' END AS storage_kind,
       CASE WHEN ref_web IS NULL THEN '<no reference>'
                    WHEN REGEXP_LIKE(ref_web, '^[A-Za-z]{2,}://')
                      THEN LOWER(NVL(REGEXP_SUBSTR(ref_web, '^[A-Za-z]{2,}://[A-Za-z0-9.:_-]+'), '<web address>'))
                    WHEN SUBSTR(ref_path, 1, 2) = CHR(92) || CHR(92) AND INSTR(ref_path, CHR(92), 1, 4) > 0
                      THEN UPPER(SUBSTR(ref_path, 1, INSTR(ref_path, CHR(92), 1, 4) - 1))
                    WHEN SUBSTR(ref_path, 1, 2) = CHR(92) || CHR(92) AND INSTR(ref_path, CHR(92), 1, 3) > 0
                      THEN UPPER(SUBSTR(ref_path, 1, INSTR(ref_path, CHR(92), 1, 3) - 1))
                    WHEN SUBSTR(ref_path, 2, 1) = ':' THEN UPPER(SUBSTR(ref_path, 1, 2)) || ' (local drive)'
                    ELSE '<other shape>' END AS web_site_or_share,
       NVL(m.doc_type, 'type ' || d.DOCTYPE) AS document_type,
       CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END AS document_result,
       COUNT(*) AS attached_files, COUNT(DISTINCT d.DOCID) AS documents, COUNT(DISTINCT d.PID) AS patients,
       MIN(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000
                THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS first_year,
       MAX(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000
                THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS last_year
  FROM refs d
  LEFT JOIN ona ow  ON ow.PVID = d.USRID
  LEFT JOIN ona sg  ON sg.PVID = d.PUBUSER
  LEFT JOIN dmap m  ON m.DTID = d.DOCTYPE
 GROUP BY CASE WHEN ref_web IS NULL THEN 'no reference'
                    WHEN REGEXP_LIKE(ref_web, '^[A-Za-z]{2,}://') THEN 'web link'
                    WHEN SUBSTR(ref_path, 1, 2) = CHR(92) || CHR(92) THEN 'network file share'
                    WHEN SUBSTR(ref_path, 2, 1) = ':' THEN 'local drive of a PC'
                    ELSE 'other' END,
          CASE WHEN ref_web IS NULL THEN '<no reference>'
                    WHEN REGEXP_LIKE(ref_web, '^[A-Za-z]{2,}://')
                      THEN LOWER(NVL(REGEXP_SUBSTR(ref_web, '^[A-Za-z]{2,}://[A-Za-z0-9.:_-]+'), '<web address>'))
                    WHEN SUBSTR(ref_path, 1, 2) = CHR(92) || CHR(92) AND INSTR(ref_path, CHR(92), 1, 4) > 0
                      THEN UPPER(SUBSTR(ref_path, 1, INSTR(ref_path, CHR(92), 1, 4) - 1))
                    WHEN SUBSTR(ref_path, 1, 2) = CHR(92) || CHR(92) AND INSTR(ref_path, CHR(92), 1, 3) > 0
                      THEN UPPER(SUBSTR(ref_path, 1, INSTR(ref_path, CHR(92), 1, 3) - 1))
                    WHEN SUBSTR(ref_path, 2, 1) = ':' THEN UPPER(SUBSTR(ref_path, 1, 2)) || ' (local drive)'
                    ELSE '<other shape>' END,
          NVL(m.doc_type, 'type ' || d.DOCTYPE),
          CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END
 ORDER BY attached_files DESC;
