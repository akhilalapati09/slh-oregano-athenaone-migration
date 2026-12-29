-- athenaFlow PATIENT-LEVEL report (agent 3.7.0+, folder 8_ehr_patient_level): returns PM ids and document ids, so the agent
-- uploads it with the patient data (sync/extracts/) and query_pack_tool saves it only under oregon_work. READ ONLY.
-- L3 (user 12/29): five documents for the live sample of the XML documents whose content is in ML.DOCDATA2 (Q40: 6,267 of
-- the moving documents with no DOCDATA text and no file): the newest one of each of the four biggest types and one that
-- uses the CCD style sheet. Feeds documents_tool plan --note-text (pm_id, document_id). No names, DOB, address or phone.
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
tx AS (SELECT /*+ MATERIALIZE */ DISTINCT SDID FROM ML.DOCDATA),
gap AS (
  SELECT /*+ MATERIALIZE */ d.SDID, d.PID, d.CLINICALDATE, NVL(m.doc_type, 'type ' || d.DOCTYPE) AS doc_type, NVL(TRIM(d.MIMETYPE), '(blank)') AS mimetype,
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
    FROM ML.DOCDATA2 x JOIN gap g ON g.SDID = x.SDID GROUP BY x.SDID),
pick AS (
  SELECT g.SDID, g.PID, g.doc_type,
         CASE WHEN g.XSLID IS NULL OR g.XSLID = 0 THEN '(none)' ELSE NVL(xs.DESCRIPTION, 'style sheet ' || g.XSLID) END AS style_sheet,
         ROW_NUMBER() OVER (PARTITION BY CASE WHEN NVL(g.XSLID, 0) <> 0 AND UPPER(xs.DESCRIPTION) LIKE '%CCD%' THEN 'CCD' ELSE g.doc_type END
                            ORDER BY g.CLINICALDATE DESC, g.SDID DESC) AS rn,
         CASE WHEN NVL(g.XSLID, 0) <> 0 AND UPPER(xs.DESCRIPTION) LIKE '%CCD%' THEN 'CCD style sheet' ELSE g.doc_type END AS sample_group
    FROM gap g
    JOIN d2 ON d2.SDID = g.SDID
    LEFT JOIN ML.XSLDATA xs ON xs.XSLID = g.XSLID)
SELECT /*csv*/ pt.pm_id, TO_CHAR(k.SDID) AS document_id, k.sample_group, k.doc_type AS document_type, k.style_sheet
  FROM pick k
  JOIN pats pt ON pt.pid = k.PID
 WHERE k.rn = 1
   AND k.sample_group IN ('Progress Note - Exp', 'Imaging Report', 'Lab Report', 'Outside Medical Records', 'CCD style sheet')
 ORDER BY k.sample_group;
