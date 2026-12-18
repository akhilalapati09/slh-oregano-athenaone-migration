-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q37) is the report id.
-- Q37 (#3 reconcile, Ken 12/17: 2,182,566 = every document whose OWNER's home location starts with NA, any chart, any
-- status; 'na%' is the same location set as ours - Q32). Q24 by DOCUMENT TYPE: every document an ONA user owns or signed,
-- by type, status, ONA role, chart linked to a PM patient or not, and the migration result (same rules as Q24), so Ken's
-- total (rows with ona_user_role 'owner ...') can be tied to our 1,877,148 type by type.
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
    FROM ML.DOCTYPES dt)
SELECT /*csv*/ NVL(m.doc_type, 'type ' || d.DOCTYPE) AS document_type, NVL(m.category, 'SKIP') AS category,
       CASE NVL(d.STATUS, '-') WHEN 'S' THEN 'signed' WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold'
            WHEN 'A' THEN 'in progress' ELSE 'status ' || NVL(d.STATUS, '-') END AS status,
       CASE WHEN ow.PVID IS NOT NULL AND sg.PVID IS NOT NULL THEN 'owner and signer'
            WHEN ow.PVID IS NOT NULL THEN 'owner only' WHEN sg.PVID IS NOT NULL THEN 'signer only'
            ELSE 'neither (other practice)' END AS ona_user_role,
       CASE WHEN p.pid IS NOT NULL THEN 'Y' ELSE 'N' END AS pm_linked_chart,
       CASE WHEN p.pid IS NULL THEN 'not moved - chart not linked to a PM patient' ELSE
       CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END END AS migration_result,
       COUNT(*) AS documents
  FROM ML.DOCUMENT d
  LEFT JOIN pats p   ON p.pid = d.PID
  LEFT JOIN ona ow   ON ow.PVID = d.USRID
  LEFT JOIN ona sg   ON sg.PVID = d.PUBUSER
  LEFT JOIN dmap m   ON m.DTID = d.DOCTYPE
 WHERE ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL
 GROUP BY NVL(m.doc_type, 'type ' || d.DOCTYPE), NVL(m.category, 'SKIP'),
          CASE NVL(d.STATUS, '-') WHEN 'S' THEN 'signed' WHEN 'U' THEN 'unsigned' WHEN 'H' THEN 'on hold'
            WHEN 'A' THEN 'in progress' ELSE 'status ' || NVL(d.STATUS, '-') END,
          CASE WHEN ow.PVID IS NOT NULL AND sg.PVID IS NOT NULL THEN 'owner and signer'
            WHEN ow.PVID IS NOT NULL THEN 'owner only' WHEN sg.PVID IS NOT NULL THEN 'signer only'
            ELSE 'neither (other practice)' END,
          CASE WHEN p.pid IS NOT NULL THEN 'Y' ELSE 'N' END,
          CASE WHEN p.pid IS NULL THEN 'not moved - chart not linked to a PM patient' ELSE
       CASE WHEN NVL(d.STATUS, '-') <> 'S' THEN 'not moved - not signed (review list)'
            WHEN m.category = 'DROP' THEN 'not moved - system / superseded / error type'
            WHEN NVL(m.category, 'SKIP') = 'SKIP' THEN 'not moved - type not migrated (client decision)'
            WHEN m.category = 'APPEND' THEN 'addendum - moves with its main document when that moves'
            WHEN m.category = 'UNMAPPED' THEN 'not moved - type not mapped'
            WHEN ow.PVID IS NULL AND sg.PVID IS NULL THEN 'not moved - other practice (not owned or signed by ONA)'
            WHEN NVL(d.CONFTYPE, 0) <> 0 THEN 'held - confidential (decision #14)'
            ELSE 'moves' END END
 ORDER BY documents DESC;
