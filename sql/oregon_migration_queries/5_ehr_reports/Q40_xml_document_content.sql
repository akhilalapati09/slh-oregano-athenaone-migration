-- athenaFlow report query for the sync agent's signed query pack (oregon_sync/tools/query_pack_tool.py). READ ONLY.
-- Counts and names only - no patient data. One statement per file; the file name prefix (Q40) is the report id.
-- Q40 (user 12/28): WHERE IS THE CONTENT of the ONA documents that move but have no text in ML.DOCDATA and no attached file?
-- Q39 (12/28): 6,331 such documents, 6,272 of them MIMETYPE text/xml (results/reports: Progress Note - Exp, Imaging, Lab ...).
-- The data dictionary names ML.DOCDATA2: 'storing data for XML and other mime type documents like DOCDATA' (BLOB, SDID,
-- FORMATID -> DOCFORMAT, LINKID = appended segment). Per type and mimetype: how many have DOCDATA2 rows, the format, the
-- style sheet (DOCUMENT.XSLID -> XSLDATA.DESCRIPTION, the viewer's rendering) and the number of segments. No content is read
-- (the pack allows no package calls, so no DBMS_LOB: sizes and content checks come later, in the agent).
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
tx AS (SELECT /*+ MATERIALIZE */ DISTINCT SDID FROM ML.DOCDATA),
gap AS (
  SELECT /*+ MATERIALIZE */ d.SDID, NVL(m.doc_type, 'type ' || d.DOCTYPE) AS doc_type, NVL(TRIM(d.MIMETYPE), '(blank)') AS mimetype,
         d.XSLID
    FROM ML.DOCUMENT d
    JOIN pats p       ON p.pid = d.PID
    LEFT JOIN ona ow  ON ow.PVID = d.USRID
    LEFT JOIN ona sg  ON sg.PVID = d.PUBUSER
    LEFT JOIN dmap m  ON m.DTID = d.DOCTYPE
    LEFT JOIN xf      ON xf.DOCID = d.SDID
    LEFT JOIN tx t    ON t.SDID = d.SDID
   WHERE (ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL) AND d.STATUS = 'S' AND NVL(d.CONFTYPE, 0) = 0
     AND m.category NOT IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND')
     AND t.SDID IS NULL AND NVL(xf.n, 0) - NVL(xf.web, 0) = 0),
d2 AS (
  SELECT /*+ MATERIALIZE */ x.SDID, COUNT(*) AS segments, MIN(x.FORMATID) AS formatid,
         SUM(CASE WHEN NVL(x.LINKID, 0) <> 0 THEN 1 ELSE 0 END) AS appended
    FROM ML.DOCDATA2 x JOIN gap g ON g.SDID = x.SDID GROUP BY x.SDID)
SELECT /*csv*/ g.doc_type AS document_type, g.mimetype,
       CASE WHEN d2.SDID IS NULL THEN 'no DOCDATA2 row' ELSE 'in DOCDATA2' END AS docdata2,
       NVL(f.DESCRIPTION, CASE WHEN d2.SDID IS NULL THEN '-' ELSE 'format ' || d2.formatid END) AS format,
       CASE WHEN g.XSLID IS NULL OR g.XSLID = 0 THEN '(none)' ELSE NVL(xs.DESCRIPTION, 'style sheet ' || g.XSLID) END AS style_sheet,
       COUNT(*) AS documents, NVL(MAX(d2.segments), 0) AS max_segments,
       SUM(CASE WHEN d2.appended > 0 THEN 1 ELSE 0 END) AS with_appended_segments
  FROM gap g
  LEFT JOIN d2              ON d2.SDID = g.SDID
  LEFT JOIN ML.DOCFORMAT f  ON f.FORMATID = d2.formatid
  LEFT JOIN ML.XSLDATA xs   ON xs.XSLID = g.XSLID
 GROUP BY g.doc_type, g.mimetype, CASE WHEN d2.SDID IS NULL THEN 'no DOCDATA2 row' ELSE 'in DOCDATA2' END,
       NVL(f.DESCRIPTION, CASE WHEN d2.SDID IS NULL THEN '-' ELSE 'format ' || d2.formatid END),
       CASE WHEN g.XSLID IS NULL OR g.XSLID = 0 THEN '(none)' ELSE NVL(xs.DESCRIPTION, 'style sheet ' || g.XSLID) END
 ORDER BY documents DESC;
