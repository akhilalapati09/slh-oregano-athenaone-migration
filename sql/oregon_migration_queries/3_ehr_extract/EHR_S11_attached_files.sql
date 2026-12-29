/* EHR_S11_attached_files.sql - SEGMENT 11: ATTACHED FILES of clinical documents (scans, PDFs, images).      READ-ONLY.
   athena target : Document import (Document Specifications.xlsx): ONE ROW PER ATTACHED FILE (ML.EXTREFERENCES), carrying
                   the parent document's S09 attributes. The sync agent (extract_documents) copies each accepted file AS IT
                   IS to S3; the index build sets 'Document Link' = s3://<bucket>/<key> (oregon_sync/controller/
                   athena_documents.py). One file referenced by two documents -> two rows, one S3 object.
   Source        : ML.EXTREFERENCES (file reference = MONIKER) -> ML.DOCUMENT (parent document) -> ML.DOCTYPES, ML.LOCREG,
                   ML.USR.
   Rules         : the parent document's rules are S09's, unchanged: R1 status, R2 clinical date, R3 the dmap category
                   mapping (identical text - a test enforces it), R5 department, R6 internal notes, R7 ownership (owner OR
                   signer in the ona user list; R7b #37: another practice's document with a signed ONA addendum ->
                   ADDENDUM). practice_owned / include_flag / exclude_reason are computed exactly as S09.
                   F1 src_file_ref = the file reference as stored (TRIM(MONIKER)): folder and file names (PHI). Only the
                      agent reads it (to find the file); it is never logged or sent in a message.
                   F2 src_file_extension = lower-case extension of the reference ('pdf'), blank when it has none.
                   F3 No conversion (user decision 2026-11-27): the agent checks format, size and page count against the
                      athena limits; a file athena does not accept is reported (and since 2.2.0 still shipped to S3).
                   F4 Attachments of an 'Append' document (addendum; client sheet #11 "added to the note" - a FILE cannot
                      be merged into another file without conversion, user 12/04): the file moves as its own document
                      and follows its PARENT (DOCUMENT.XID): the parent's category, Internal Note 'Addendum to <parent
                      type> <parent date> - <title>', migrated when the addendum is signed and the parent is signed, of a
                      migrated type and owned or signed by a practice user (the addendum's or the parent's owner /
                      signer). src_parent_document_id = the parent SDID. Every other file: flags exactly as S09.
                   F5 src_owner_pvid / src_signer_pvid = DOCUMENT.USRID / PUBUSER (user IDs, no names): lets the ETL list the
                      documents left out by the owner / signer rule by account (external_user_documents.csv, B3 / ESIG).
                   F6 src_confidentiality = DOCUMENT.CONFTYPE (as S09 / Q1): not 0 = confidential. athena cannot import a
                      confidential document (only a Confidential Chart Alert): the index build holds these rows out
                      (CONFIDENTIAL_HOLD) until the client decides; the file is still shipped to S3.
   User list     : the ona CTE placeholder PVID IN (NULL) means "no list" (practice_owned UNCONFIRMED, nothing excluded by
                   ownership). clinical_extract.py (and the sync agent) replace it with a BOUND list of the client's users
                   (etl/ref/oregano/ona_user_pvids.csv, --user-pvids): user IDs are never written into this file.
   NOTE          : no ampersand character anywhere in this file (SQL Developer / SQL*Plus read it as a substitution
                   variable and prompt for a value): it is written as CHR(38).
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
  pat.ehr_mrn AS src_ehr_mrn, d.SDID AS src_document_id, x.EXTREFID AS src_extref_id,
  x.MASTERDOCID AS src_master_document_id, x.REFERENCETYPE AS src_reference_type,
  TRIM(x.MONIKER) AS src_file_ref,                                                      -- PHI: folder and file name
  LOWER(REGEXP_SUBSTR(TRIM(x.MONIKER), '[.]([A-Za-z0-9]{1,5})$', 1, 1, NULL, 1)) AS src_file_extension,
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
  pd.SDID AS src_parent_document_id,                                                    -- addendum files only: the parent SDID
  SUBSTR(TRIM(x.DESCRIPTION), 1, 500) AS src_attachment_title                           -- the file's own name, e.g. NCV/EMG
FROM ML.EXTREFERENCES x
JOIN ML.DOCUMENT d ON d.SDID = x.DOCID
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
ORDER BY pat.ehr_mrn, d.CLINICALDATE, d.SDID, x.EXTREFID;
