/* EHR_S12_embedded_images.sql - SEGMENT 12: IMAGES STORED INSIDE THE DATABASE (ML.DOCIMAGES), pasted into notes. READ-ONLY.
   athena target : Document import, ONE ROW PER IMAGE, in the S11 layout (the parent note's S09 / S11 attributes), so the
                   same verify / build / rejects steps read it. The sync agent (extract_ehr_images, 2.7.0) reads each
                   included image's bytes one at a time (by src_image_id), copies them AS THEY ARE to S3
                   (<PM patient id>/<SDID>_image_<PIC_ID>.<ext>, ext from the first bytes) - no conversion.
   Why           : ONA IT #7 (12/08) - 32k images / 9.7 GB "seems high, real images or links?"; user 12/08: move them to the
                   patient's S3 folder.
   Source        : ML.DOCIMAGES (IMAGE = the picture, IMAGE_SZ = its size, TITLE) -> ML.DOCUMENT (the note) -> as S11.
   Rules         : exactly S11's (identical text from the WITH clause to the joins - a test enforces it), the note in place
                   of the file's parent document: R1 status, R2 clinical date, R3 dmap category, R5 department, R6 internal
                   notes, R7 ownership (owner OR signer in the ona user list; R7b #37 ADDENDUM), F4 addendum notes follow their parent, F6
                   confidential held by the index build. The image bytes are NOT selected here (metadata only).
                   I1 src_extref_id = PIC_ID (the image id; also src_image_id); src_file_ref = 'DOCIMAGES:<PIC_ID>' (no
                      path); src_file_extension blank - the agent sets it from the bytes.
                   I2 src_image_bytes = IMAGE_SZ (the database's size, checked against the bytes read);
                      src_image_title = the title given when the image was pasted (PHI possible: S3 only).
   User list     : the ona CTE placeholder PVID IN (NULL), bound by clinical_extract.py / the sync agent as in S11.
   NOTE          : no ampersand character anywhere in this file: it is written as CHR(38).
   HOW TO RUN    : F5 on ONA0067, enter one PM PatientId for :pm_patient_id. OUTPUT IS PHI - review on ONA0067 only. */
WITH ona AS (  -- the practice's users (document owners / signers). IN (NULL) = no list: the extract runner binds the
               -- client's user list here (etl/ref/oregano/ona_user_pvids.csv). Not -1: users -1, -2, -3 are real.
  SELECT PVID FROM ML.USR WHERE PVID IN (NULL)),
onaset AS (SELECT COUNT(*) AS n FROM ona),
link AS (
  SELECT p.PID, p.PATIENTID AS ehr_mrn, TRIM(e.EXTERNALID) AS pm_patient_id, p.PSTATUS, p.ISPATIENT,
         p.LASTNAME, p.FIRSTNAME, p.MIDDLENAME, p.DATEOFBIRTH, p.SEX,
         SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) OVER (PARTITION BY TRIM(e.EXTERNALID)) AS live_charts
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) = :pm_patient_id),
pat AS (SELECT * FROM link WHERE ISPATIENT = 'Y' AND (NVL(PSTATUS, 'A') <> 'O' OR live_charts = 0)),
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
           WHEN dt.DESCRIPTION IN ('Phone Note', 'Secure Message', 'Rx Cancel')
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
           WHEN dt.DESCRIPTION IN ('Preload', 'ezAccess', 'WCE', 'CHADIS', 'Photographs', 'Pharmacy Responses')
             THEN 'SKIP'
           WHEN dt.DESCRIPTION IS NULL THEN 'SKIP'
           ELSE 'UNMAPPED' END AS category
    FROM ML.DOCTYPES dt),
oadd AS (  -- #37 (client 12/28): a signed ONA addendum (Append) on another practice's document - "Bring both"
  SELECT DISTINCT a.XID AS SDID FROM ML.DOCUMENT a JOIN pat ON pat.PID = a.PID JOIN dmap am ON am.DTID = a.DOCTYPE
   WHERE a.STATUS = 'S' AND am.category = 'APPEND'
     AND (a.USRID IN (SELECT PVID FROM ona) OR a.PUBUSER IN (SELECT PVID FROM ona)))
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", pat.MIDDLENAME AS "Middle Name",
  TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB", pat.SEX AS "Legal Sex",
  l.NAME                                                         AS "Department",
  TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'MM/DD/YYYY HH24:MI') AS "Document Date/Time",
  CASE WHEN m.category = 'APPEND' THEN CASE WHEN pmap.category NOT IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN pmap.category END
  -- Document Category: External Other titled 'Friends and Family Release' -> Admin - HIPAA/Privacy (decision #15, 12/11)
       WHEN m.doc_type = 'External Other' AND UPPER(TRIM(d.SUMMARY)) = 'FRIENDS AND FAMILY RELEASE'
         THEN 'Admin - HIPAA/Privacy'
       WHEN m.category NOT IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN m.category END AS "Document Category",
  CAST(NULL AS VARCHAR2(200))                                    AS "Document Label",
  CASE WHEN m.category = 'APPEND' AND pd.SDID IS NOT NULL
       THEN SUBSTR('Addendum to ' || NVL(pmap.doc_type, 'type ' || pd.DOCTYPE)
                   || ' ' || TO_CHAR(DATE '1960-01-01' + pd.CLINICALDATE / 86400000000, 'MM/DD/YYYY')
                   || CASE WHEN d.SUMMARY IS NOT NULL THEN ' - ' || d.SUMMARY END, 1, 4000)
       ELSE SUBSTR(NVL(m.doc_type, 'type ' || d.DOCTYPE)
         || CASE WHEN m.doc_type = 'Office Visit'
                 THEN ' ' || TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'MM/DD/YYYY') END
         || CASE WHEN d.SUMMARY IS NOT NULL THEN ' - ' || d.SUMMARY END, 1, 4000) END
                                                                 AS "Internal Notes/Description",
  SUBSTR(TRIM(u.LASTNAME || ', ' || u.FIRSTNAME), 1, 4000)       AS "Notes",            -- responsible provider
  pat.ehr_mrn AS src_ehr_mrn, d.SDID AS src_document_id, x.PIC_ID AS src_extref_id,
  CAST(NULL AS NUMBER) AS src_master_document_id, CAST(NULL AS NUMBER) AS src_reference_type,
  'DOCIMAGES:' || x.PIC_ID AS src_file_ref,                                               -- no path: the bytes are in the row
  CAST(NULL AS VARCHAR2(5)) AS src_file_extension,                                        -- set by the agent from the bytes
  m.doc_type AS src_doc_type, d.STATUS AS src_status,
  CASE WHEN m.category = 'APPEND' THEN CASE WHEN os.n = 0 THEN 'UNCONFIRMED' WHEN COALESCE(ow.PVID, pow.PVID) IS NOT NULL AND COALESCE(sg.PVID, psg.PVID) IS NOT NULL THEN 'BOTH'
            WHEN COALESCE(ow.PVID, pow.PVID) IS NOT NULL THEN 'OWNER' WHEN COALESCE(sg.PVID, psg.PVID) IS NOT NULL THEN 'SIGNER' ELSE 'N' END
  ELSE CASE WHEN os.n = 0 THEN 'UNCONFIRMED' WHEN ow.PVID IS NOT NULL AND sg.PVID IS NOT NULL THEN 'BOTH'
       WHEN ow.PVID IS NOT NULL THEN 'OWNER' WHEN sg.PVID IS NOT NULL THEN 'SIGNER'
       WHEN ad.SDID IS NOT NULL THEN 'ADDENDUM' ELSE 'N' END END AS practice_owned,
  CASE WHEN m.category = 'APPEND' AND NVL(d.STATUS, '-') = 'S'
       THEN CASE WHEN pd.SDID IS NULL OR NVL(pd.STATUS, '-') <> 'S' THEN 'N'
                 WHEN NVL(pmap.category, 'SKIP') IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN 'N'
                 WHEN os.n > 0 AND ow.PVID IS NULL AND sg.PVID IS NULL AND pow.PVID IS NULL AND psg.PVID IS NULL THEN 'N' ELSE 'Y' END
  ELSE CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'N'
       WHEN NVL(m.category, 'SKIP') IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN 'N'
       WHEN os.n > 0 AND ow.PVID IS NULL AND sg.PVID IS NULL AND ad.SDID IS NULL THEN 'N' ELSE 'Y' END END             AS include_flag,
  CASE WHEN m.category = 'APPEND' AND NVL(d.STATUS, '-') = 'S'
       THEN CASE WHEN pd.SDID IS NULL THEN 'addendum - parent document not found'
                 WHEN NVL(pd.STATUS, '-') <> 'S' THEN 'addendum - parent document not signed'
                 WHEN NVL(pmap.category, 'SKIP') IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND')
                   THEN 'addendum - parent document type not migrated'
                 WHEN os.n > 0 AND ow.PVID IS NULL AND sg.PVID IS NULL AND pow.PVID IS NULL AND psg.PVID IS NULL THEN 'document not owned or signed by a practice user' END
  ELSE CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not signed (unsigned / on hold / in progress) - review'
       WHEN m.category = 'DROP' THEN 'system / superseded / error document type'
       WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'client decision: document type not migrated (mapping sheet 11/29)'
       WHEN m.category = 'APPEND' THEN 'addendum - added to parent'
       WHEN m.category = 'UNMAPPED' THEN 'document type not mapped'
       WHEN os.n > 0 AND ow.PVID IS NULL AND sg.PVID IS NULL AND ad.SDID IS NULL THEN 'document not owned or signed by a practice user' END END AS exclude_reason,
  d.USRID AS src_owner_pvid, d.PUBUSER AS src_signer_pvid,                             -- user IDs only (B3: who owns it)
  d.CONFTYPE AS src_confidentiality,                                                    -- ML.CONFTYPES id; 0 / blank = none
  pd.SDID AS src_parent_document_id,                                                    -- addendum notes only: the parent SDID
  SUBSTR(TRIM(x.TITLE), 1, 200) AS src_attachment_title,                                -- same column as S11: the image title
  x.PIC_ID AS src_image_id, x.IMAGE_SZ AS src_image_bytes, SUBSTR(TRIM(x.TITLE), 1, 200) AS src_image_title
FROM ML.DOCIMAGES x
JOIN ML.DOCUMENT d ON d.SDID = x.SDID
JOIN pat ON pat.PID = d.PID
CROSS JOIN onaset os
LEFT JOIN ona ow      ON ow.PVID = d.USRID
LEFT JOIN ona sg      ON sg.PVID = d.PUBUSER
LEFT JOIN oadd ad     ON ad.SDID = d.SDID
LEFT JOIN dmap m      ON m.DTID = d.DOCTYPE
LEFT JOIN ML.LOCREG l ON l.LOCID = d.LOCOFCARE
LEFT JOIN ML.USR u    ON u.PVID = d.USRID
LEFT JOIN ML.DOCUMENT pd ON pd.SDID = d.XID AND pd.PID = d.PID AND m.category = 'APPEND'   -- parent of an addendum
LEFT JOIN dmap pmap   ON pmap.DTID = pd.DOCTYPE
LEFT JOIN ona pow     ON pow.PVID = pd.USRID
LEFT JOIN ona psg     ON psg.PVID = pd.PUBUSER
ORDER BY pat.ehr_mrn, d.CLINICALDATE, d.SDID, x.PIC_ID;
