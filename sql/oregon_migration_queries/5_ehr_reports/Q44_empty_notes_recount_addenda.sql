-- athenaFlow COUNTS-ONLY report (5_ehr_reports, no patient identifiers). READ ONLY.
-- Q44 (#38 recount, 12/31): L6 showed that some 'empty' notes keep their text / files in a SIGNED ADDENDUM (Append
-- document whose XID is the note) - athenaFlow shows them as one document, and the migration moves them (the addendum's
-- files follow the parent, the note PDF prints its signed addenda). Signed ONA documents that move with no text of their
-- own (no DOCDATA text, no DOCDATA2) by document type: truly empty vs content in an addendum, and on charts whose name
-- says TEST.
WITH pats AS (SELECT /*+ MATERIALIZE */ e.INTERNALID AS pid, MIN(TRIM(e.EXTERNALID)) AS pm_id FROM ML.EXTID e
               WHERE e.EXTERNALSPACE = 1488220451000640 GROUP BY e.INTERNALID),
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
d2 AS (SELECT /*+ MATERIALIZE */ DISTINCT SDID FROM ML.DOCDATA2),
img AS (SELECT /*+ MATERIALIZE */ SDID, COUNT(*) AS n FROM ML.DOCIMAGES GROUP BY SDID),
testp AS (SELECT /*+ MATERIALIZE */ PID FROM ML.PERSON   -- a chart whose name says TEST (Ken 12/30: test charts are ignored)
            WHERE UPPER(LASTNAME) LIKE '%TEST%' OR UPPER(FIRSTNAME) LIKE '%TEST%' OR UPPER(MIDDLENAME) LIKE '%TEST%'),
ex AS (
  SELECT NVL(m.doc_type, 'type ' || d.DOCTYPE) AS doc_type, d.SDID, CASE WHEN t.PID IS NULL THEN 0 ELSE 1 END AS test_chart,
         NVL(xf.n, 0) - NVL(xf.web, 0) AS files, NVL(img.n, 0) AS images
    FROM ML.DOCUMENT d
    JOIN pats p       ON p.pid = d.PID
    LEFT JOIN ona ow  ON ow.PVID = d.USRID
    LEFT JOIN ona sg  ON sg.PVID = d.PUBUSER
    LEFT JOIN dmap m  ON m.DTID = d.DOCTYPE
    LEFT JOIN xf      ON xf.DOCID = d.SDID
    LEFT JOIN first f ON f.SDID = d.SDID
    LEFT JOIN ML.DOCDATA dd ON dd.DDID = f.ddid
    LEFT JOIN d2      ON d2.SDID = d.SDID
    LEFT JOIN img     ON img.SDID = d.SDID
    LEFT JOIN testp t ON t.PID = d.PID
   WHERE (ow.PVID IS NOT NULL OR sg.PVID IS NOT NULL) AND d.STATUS = 'S' AND NVL(d.CONFTYPE, 0) = 0
     AND m.category NOT IN ('DROP', 'SKIP', 'UNMAPPED', 'APPEND')
     AND d2.SDID IS NULL AND (f.SDID IS NULL OR LTRIM(dd.DATA) IS NULL)),
adds AS (SELECT /*+ MATERIALIZE */ a.XID AS parent,
                MAX(CASE WHEN EXISTS (SELECT 1 FROM ML.DOCDATA t WHERE t.SDID = a.SDID AND LTRIM(t.DATA) IS NOT NULL)
                         THEN 1 ELSE 0 END) AS has_text,
                MAX(CASE WHEN EXISTS (SELECT 1 FROM ML.EXTREFERENCES x WHERE x.DOCID = a.SDID) THEN 1 ELSE 0 END) AS has_file
           FROM ML.DOCUMENT a JOIN dmap am ON am.DTID = a.DOCTYPE
          WHERE am.category = 'APPEND' AND a.STATUS = 'S' AND a.XID IN (SELECT SDID FROM ex)
          GROUP BY a.XID),
cls AS (SELECT e.doc_type, e.test_chart,
               CASE WHEN e.files > 0 OR e.images > 0 THEN 'own file or image'
                    WHEN NVL(a.has_text, 0) = 1 OR NVL(a.has_file, 0) = 1 THEN 'content in signed addendum'
                    ELSE 'truly empty' END AS kind
          FROM ex e LEFT JOIN adds a ON a.parent = e.SDID)
SELECT /*csv*/ doc_type AS document_type,
       SUM(CASE WHEN kind = 'truly empty' AND test_chart = 0 THEN 1 ELSE 0 END) AS truly_empty,
       SUM(CASE WHEN kind = 'content in signed addendum' AND test_chart = 0 THEN 1 ELSE 0 END) AS content_in_addendum,
       SUM(CASE WHEN kind = 'own file or image' AND test_chart = 0 THEN 1 ELSE 0 END) AS own_file_or_image,
       SUM(test_chart) AS on_test_named_charts,
       COUNT(*) AS total
  FROM cls GROUP BY doc_type ORDER BY total DESC, doc_type;
