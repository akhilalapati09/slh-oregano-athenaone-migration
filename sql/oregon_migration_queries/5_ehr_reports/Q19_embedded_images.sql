-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q19) is the report id.
-- Q19 (ONA IT #7: '32k images / 9.7 GB seems high - real images or links?'). Images stored INSIDE the database
-- (ML.DOCIMAGES: IMAGE = the picture's bytes, IMAGE_SZ = its size; THUMBNAIL = a small preview), for the whole database
-- split by whose they are, with the document type and result of the note they are pasted into. A link or file path
-- is stored in ML.EXTREFERENCES, not here: docs_also_with_file shows how many of these notes also have one.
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
xd AS (SELECT /*+ MATERIALIZE */ DISTINCT DOCID FROM ML.EXTREFERENCES)
SELECT /*csv*/ CASE WHEN p.pid IS NULL THEN 'other practices'' patients'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'practice patient, document not ONA''s'
            ELSE 'practice patient, ONA document' END AS whose,
       NVL(m.doc_type, CASE WHEN d.SDID IS NULL THEN '<note not found>' ELSE 'type ' || d.DOCTYPE END) AS document_type,
       CASE WHEN d.SDID IS NULL THEN '-' ELSE CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END END AS note_result,
       COUNT(*) AS images, COUNT(DISTINCT i.SDID) AS notes, COUNT(DISTINCT i.PID) AS charts,
       SUM(CASE WHEN NVL(i.IMAGE_SZ, 0) > 0 THEN 1 ELSE 0 END) AS images_with_bytes,
       SUM(CASE WHEN NVL(i.THUMB_SZ, 0) > 0 THEN 1 ELSE 0 END) AS images_with_thumbnail,
       ROUND(SUM(NVL(i.IMAGE_SZ, 0)) / 1048576) AS image_mb, ROUND(MAX(NVL(i.IMAGE_SZ, 0)) / 1024) AS largest_kb,
       COUNT(DISTINCT CASE WHEN xd.DOCID IS NOT NULL THEN i.SDID END) AS docs_also_with_file,
       MIN(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000
                THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS first_year,
       MAX(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000
                THEN TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'YYYY') END) AS last_year
  FROM ML.DOCIMAGES i
  LEFT JOIN pats p      ON p.pid = i.PID
  LEFT JOIN ML.DOCUMENT d ON d.SDID = i.SDID
  LEFT JOIN ona ow      ON ow.PVID = d.USRID
  LEFT JOIN ona sg      ON sg.PVID = d.PUBUSER
  LEFT JOIN dmap m      ON m.DTID = d.DOCTYPE
  LEFT JOIN xd          ON xd.DOCID = i.SDID
 GROUP BY CASE WHEN p.pid IS NULL THEN 'other practices'' patients'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'practice patient, document not ONA''s'
            ELSE 'practice patient, ONA document' END,
          NVL(m.doc_type, CASE WHEN d.SDID IS NULL THEN '<note not found>' ELSE 'type ' || d.DOCTYPE END),
          CASE WHEN d.SDID IS NULL THEN '-' ELSE CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END END
 ORDER BY images DESC;
