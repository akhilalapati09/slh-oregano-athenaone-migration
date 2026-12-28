-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q39) is the report id.
-- Q39 (user 12/28): IN WHAT FORMAT is the typed text of the ONA documents that move stored? Same scope as Q23 (owner OR
-- signer is an ONA user, signed, migrated type, not confidential). For every such document with text in ML.DOCDATA, the
-- first stored chunk tells the format: RTF ('{\rtf'), HTML, XML, other (plain text). The PDF builder reads RTF and plain
-- text; anything else is a gap. Also by DOCUMENT.MIMETYPE, the number of 2,000-character chunks (largest note), and the
-- documents that move with NO text and NO file (Q23 'nothing', 6,098 on 12/08) by type and mimetype - to explain them.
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
first AS (SELECT /*+ MATERIALIZE */ SDID, MIN(DDID) AS ddid, COUNT(*) AS chunks
            FROM ML.DOCDATA GROUP BY SDID),
moving AS (
  SELECT /*+ MATERIALIZE */ d.SDID, NVL(m.doc_type, 'type ' || d.DOCTYPE) AS doc_type, NVL(TRIM(d.MIMETYPE), '(blank)') AS mimetype,
         CASE WHEN NVL(xf.n, 0) - NVL(xf.web, 0) > 0 THEN 'with file' ELSE 'no file' END AS has_file
    FROM ML.DOCUMENT d
    JOIN pats p       ON p.pid = d.PID
    LEFT JOIN ona ow  ON ow.PVID = d.USRID
    LEFT JOIN ona sg  ON sg.PVID = d.PUBUSER
    LEFT JOIN dmap m  ON m.DTID = d.DOCTYPE
    LEFT JOIN xf      ON xf.DOCID = d.SDID
   WHERE (ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL) AND d.STATUS = 'S' AND NVL(d.CONFTYPE, 0) = 0
     AND m.category NOT IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND'))
SELECT /*csv*/ mv.doc_type AS document_type, mv.has_file, mv.mimetype,
       CASE WHEN f.SDID IS NULL THEN 'no text'
            WHEN SUBSTR(LTRIM(dd.DATA), 1, 5) = '{' || CHR(92) || 'rtf' THEN 'RTF'
            WHEN UPPER(SUBSTR(LTRIM(dd.DATA), 1, 5)) IN ('<HTML', '<!DOC') THEN 'HTML'
            WHEN SUBSTR(LTRIM(dd.DATA), 1, 5) = '<?xml' THEN 'XML'
            WHEN LTRIM(dd.DATA) IS NULL THEN 'empty text'
            ELSE 'plain text' END AS text_format,
       COUNT(*) AS documents, MAX(f.chunks) AS max_chunks,
       SUM(CASE WHEN f.chunks > 50 THEN 1 ELSE 0 END) AS over_50_chunks
  FROM moving mv
  LEFT JOIN first f     ON f.SDID = mv.SDID
  LEFT JOIN ML.DOCDATA dd ON dd.DDID = f.ddid
 GROUP BY mv.doc_type, mv.has_file, mv.mimetype,
       CASE WHEN f.SDID IS NULL THEN 'no text'
            WHEN SUBSTR(LTRIM(dd.DATA), 1, 5) = '{' || CHR(92) || 'rtf' THEN 'RTF'
            WHEN UPPER(SUBSTR(LTRIM(dd.DATA), 1, 5)) IN ('<HTML', '<!DOC') THEN 'HTML'
            WHEN SUBSTR(LTRIM(dd.DATA), 1, 5) = '<?xml' THEN 'XML'
            WHEN LTRIM(dd.DATA) IS NULL THEN 'empty text'
            ELSE 'plain text' END
 ORDER BY documents DESC;
