/* EHR_S09_documents_index.sql - SEGMENT 09: CLINICAL DOCUMENTS (visit notes, results, letters, consents, ...).        READ-ONLY.
   athena target : Document import (Document Specifications.xlsx): one row per document, the document itself is a PDF
                   at 'Document Link' (built by the extractor from segment 10's text - like the Allscripts encounter PDFs).
   Source        : ML.DOCUMENT -> ML.DOCTYPES (type), ML.LOCREG (location of care), ML.USR (responsible / signing user).
   Rules         : R1 every document, any status. Signed (S) -> migrated; unsigned (U), on hold (H), in progress (A)
                      -> listed with include_flag N for review (not a final record yet - README D9).
                   R2 any clinical date (full history - README D1). CLINICALDATE = microseconds since 01/01/1960.
                   R3 document type -> athena Document Category: the dmap CTE below is the ONE mapping (README section 4).
                      DROP types (system / superseded / error documents) are listed with include_flag N. Mapping per the
                      client's answers in our mapping workbook (11/29, read 12/04): SKIP = types the client does not
                      migrate (and types without a name, e.g. 'type 32') - include_flag N.
                   R4 'Append' documents (addenda) are not separate documents: their text is added to the parent note
                      (DOCUMENT.XID = parent SDID) by segment 10.
                   R5 Department = location of care name -> needs the same department crosswalk as the PM files.
                   R6 Internal Notes/Description = '<EMR document type> - <summary>' (searchable in athena); Office Visit adds the
                      visit date: 'Office Visit MM/DD/YYYY - <summary>' (client 11/29).
                   R7 OWNERSHIP (client feedback 2026-11-24): a document is the practice's when a practice user OWNS it
                      (DOCUMENT.USRID, the responsible user) or SIGNED it (DOCUMENT.PUBUSER). The ona CTE = the user
                      allowlist signed off from the EHR_A7 worksheet. Location of care is NOT used: the practice's
                      documents sit at several locations and other organizations share this EHR. A document neither
                      owned nor signed by a practice user -> include_flag N. practice_owned shows which condition
                      matched (OWNER / SIGNER / BOTH / N); until the allowlist is signed off it shows 'UNCONFIRMED'
                      and nothing is excluded (README D12).
                   R7b #37 (client 12/28 'If attached, keep attached. Bring both.'): another practice's signed document
                      that carries a signed ONA addendum moves too - practice_owned ADDENDUM (oadd CTE).
   Audit columns : src_signed_by / src_final_signature, src_origin (I internal / E external) + src_external_source /
                   src_external_doc_id (interface or C-CDA sender), src_confidentiality, src_visible_doc_id (the ID users
                   see in athenaFlow), src_db_created / src_db_updated, practice_owned.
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
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Legal Sex",
  l.NAME                                                         AS "Department",
  TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'MM/DD/YYYY HH24:MI') AS "Document Date/Time",
  -- Document Category: External Other titled 'Friends and Family Release' -> Admin - HIPAA/Privacy (decision #15, 12/11)
  CASE WHEN m.doc_type = 'External Other' AND UPPER(TRIM(d.SUMMARY)) = 'FRIENDS AND FAMILY RELEASE'
         THEN 'Admin - HIPAA/Privacy'
       WHEN m.category NOT IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN m.category END AS "Document Category",
  CAST(NULL AS VARCHAR2(200))                                    AS "Document Label",
  CAST(NULL AS VARCHAR2(400))                                    AS "Document Link",   -- set by the extractor (PDF in S3)
  SUBSTR(NVL(m.doc_type, 'type ' || d.DOCTYPE)
         || CASE WHEN m.doc_type = 'Office Visit'
                 THEN ' ' || TO_CHAR(DATE '1960-01-01' + d.CLINICALDATE / 86400000000, 'MM/DD/YYYY') END
         || CASE WHEN d.SUMMARY IS NOT NULL THEN ' - ' || d.SUMMARY END, 1, 4000)
                                                                 AS "Internal Notes/Description",
  SUBSTR(TRIM(u.LASTNAME || ', ' || u.FIRSTNAME), 1, 4000)       AS "Notes",            -- responsible provider
  'N'                                                            AS "Deleted Y/N",
  pat.ehr_mrn AS src_ehr_mrn, d.SDID AS src_document_id, m.doc_type AS src_doc_type, NVL(m.category, 'SKIP') AS src_category,
  d.STATUS AS src_status, d.MIMETYPE AS src_mimetype, d.LOCOFCARE AS src_location_id,
  (SELECT COUNT(*) FROM ML.DOCUMENT a WHERE a.XID = d.SDID AND a.PID = d.PID AND a.STATUS = 'S') AS src_addenda,
  TRIM(su.LASTNAME || ', ' || su.FIRSTNAME) AS src_signed_by, d.FINALSIGN AS src_final_signature,
  d.USRID AS src_owner_pvid, d.PUBUSER AS src_signer_pvid,   -- user IDs: matched to the client's user list (owner OR signer)
  d.ORIGIN AS src_origin, d.SOURCENAME AS src_external_source, d.EXTDOCID AS src_external_doc_id,
  d.CONFTYPE AS src_confidentiality, d.VISDOCID AS src_visible_doc_id,
  TO_CHAR(d.DB_CREATE_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_created,
  TO_CHAR(d.DB_UPDATED_DATE, 'MM/DD/YYYY HH24:MI') AS src_db_updated,
  CASE WHEN os.n = 0 THEN 'UNCONFIRMED' WHEN ow.PVID IS NOT NULL AND sg.PVID IS NOT NULL THEN 'BOTH'
       WHEN ow.PVID IS NOT NULL THEN 'OWNER' WHEN sg.PVID IS NOT NULL THEN 'SIGNER'
       WHEN ad.SDID IS NOT NULL THEN 'ADDENDUM' ELSE 'N' END AS practice_owned,
  CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'N'
       WHEN NVL(m.category, 'SKIP') IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND') THEN 'N'
       WHEN os.n > 0 AND ow.PVID IS NULL AND sg.PVID IS NULL AND ad.SDID IS NULL THEN 'N' ELSE 'Y' END             AS include_flag,
  CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not signed (unsigned / on hold / in progress) - review'
       WHEN m.category = 'DROP' THEN 'system / superseded / error document type'
       WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'client decision: document type not migrated (mapping sheet 11/29)'
       WHEN m.category = 'APPEND' THEN 'addendum - added to parent'
       WHEN m.category = 'UNMAPPED' THEN 'document type not mapped'
       WHEN os.n > 0 AND ow.PVID IS NULL AND sg.PVID IS NULL AND ad.SDID IS NULL THEN 'document not owned or signed by a practice user' END AS exclude_reason
FROM ML.DOCUMENT d
JOIN pat ON pat.PID = d.PID
CROSS JOIN onaset os
LEFT JOIN ona ow      ON ow.PVID = d.USRID
LEFT JOIN ona sg      ON sg.PVID = d.PUBUSER
LEFT JOIN oadd ad     ON ad.SDID = d.SDID
LEFT JOIN dmap m      ON m.DTID = d.DOCTYPE
LEFT JOIN ML.LOCREG l ON l.LOCID = d.LOCOFCARE
LEFT JOIN ML.USR u    ON u.PVID = d.USRID
LEFT JOIN ML.USR su   ON su.PVID = d.PUBUSER
ORDER BY pat.ehr_mrn, d.CLINICALDATE;
