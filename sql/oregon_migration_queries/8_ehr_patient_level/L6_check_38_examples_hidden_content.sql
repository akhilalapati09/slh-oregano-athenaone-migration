-- athenaFlow PATIENT-LEVEL report (agent 3.7.0+, folder 8_ehr_patient_level): returns MRNs, PM ids and document ids, so the
-- agent uploads it with the patient data (sync/extracts/) and query_pack_tool saves it only under oregon_work. READ ONLY.
-- L6 (Connie 12/30 on #38: one 'empty' L5 example - a Diagnostic Report Other - shows body text and 2 attachments in
-- athenaFlow): the SAME examples as L5 (same rules, newest two per type), each checked for content stored outside the
-- document itself: signed / unsigned addenda (Append documents whose XID is this document), their text (DOCDATA,
-- DOCDATA2) and files (EXTREFERENCES, incl. '<none>' placeholders), embedded images, and other versions of the document
-- (rows sharing its XID). Counts only per example plus the ids needed to match the L5 sheet. READ ONLY.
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
  SELECT '#38 empty note' AS question, d.PID, d.SDID, d.CLINICALDATE, NVL(m.doc_type, 'type ' || d.DOCTYPE) AS doc_type,
         NVL(xf.n, 0) - NVL(xf.web, 0) AS files, NVL(img.n, 0) AS images, NVL(xf.web, 0) AS web,
         ROW_NUMBER() OVER (PARTITION BY NVL(m.doc_type, 'type ' || d.DOCTYPE) ORDER BY d.CLINICALDATE DESC, d.SDID DESC) AS rn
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
     AND d2.SDID IS NULL AND (f.SDID IS NULL OR LTRIM(dd.DATA) IS NULL) AND t.PID IS NULL),
adds AS (SELECT /*+ MATERIALIZE */ a.XID AS parent, a.SDID, a.STATUS FROM ML.DOCUMENT a JOIN dmap am ON am.DTID = a.DOCTYPE
          WHERE am.category = 'APPEND' AND a.XID IN (SELECT SDID FROM ex WHERE rn <= 2)),
addx AS (SELECT ad.parent, COUNT(*) AS files,
                SUM(CASE WHEN TRIM(x.MONIKER) IS NULL OR UPPER(x.MONIKER) LIKE '%<NONE>%' THEN 1 ELSE 0 END) AS none_files
           FROM adds ad JOIN ML.EXTREFERENCES x ON x.DOCID = ad.SDID GROUP BY ad.parent),
addt AS (SELECT ad.parent, COUNT(DISTINCT dd.SDID) AS with_text FROM adds ad JOIN ML.DOCDATA dd ON dd.SDID = ad.SDID
          WHERE LTRIM(dd.DATA) IS NOT NULL GROUP BY ad.parent),
own AS (SELECT x.DOCID, COUNT(*) AS files,
               SUM(CASE WHEN TRIM(x.MONIKER) IS NULL OR UPPER(x.MONIKER) LIKE '%<NONE>%' THEN 1 ELSE 0 END) AS none_files
          FROM ML.EXTREFERENCES x WHERE x.DOCID IN (SELECT SDID FROM ex WHERE rn <= 2) GROUP BY x.DOCID),
vers AS (SELECT e.SDID, COUNT(*) AS other_versions FROM ex e JOIN ML.DOCUMENT v ON v.XID = e.SDID AND v.SDID <> e.SDID
           LEFT JOIN dmap vm ON vm.DTID = v.DOCTYPE WHERE e.rn <= 2 AND NVL(vm.category, '-') <> 'APPEND' GROUP BY e.SDID)
SELECT /*csv*/ x.question, pr.PATIENTID AS ehr_mrn, pt.pm_id AS pm_patient_id,
       CASE WHEN x.CLINICALDATE BETWEEN 0 AND 3153600000000000
            THEN TO_CHAR(DATE '1960-01-01' + x.CLINICALDATE / 86400000000, 'MM/DD/YYYY') END AS document_date,
       x.doc_type AS document_type, TO_CHAR(x.SDID) AS document_id,
       NVL(own.files, 0) AS own_files, NVL(own.none_files, 0) AS own_none_files, x.images AS embedded_images,
       (SELECT COUNT(*) FROM adds a WHERE a.parent = x.SDID) AS addenda,
       (SELECT COUNT(*) FROM adds a WHERE a.parent = x.SDID AND a.STATUS = 'S') AS addenda_signed,
       NVL(addt.with_text, 0) AS addenda_with_text, NVL(addx.files, 0) AS addenda_files,
       NVL(addx.none_files, 0) AS addenda_none_files, NVL(vers.other_versions, 0) AS other_versions
  FROM ex x
  JOIN ML.PERSON pr ON pr.PID = x.PID
  JOIN pats pt ON pt.pid = x.PID
  LEFT JOIN own  ON own.DOCID = x.SDID
  LEFT JOIN addt ON addt.parent = x.SDID
  LEFT JOIN addx ON addx.parent = x.SDID
  LEFT JOIN vers ON vers.SDID = x.SDID
 WHERE x.rn <= 2
 ORDER BY x.doc_type, document_date;
