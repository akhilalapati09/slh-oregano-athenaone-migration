/* EHR_S10_document_text_and_audit_trail.sql - SEGMENT 10: DOCUMENT TEXT (the content that becomes the athena document PDF).     READ-ONLY.
   athena target : the PDF behind 'Document Link' in segment 09 (one PDF per included document).
   Source        : ML.DOCDATA (signed text, 2000-character chunks) for the document and its addenda.
   Rules         : R1 one document per call (:sdid = src_document_id from segment 09, include_flag Y).
                   R2 text = the document's chunks in DDID order, then each signed addendum ('Append', DOCUMENT.XID =
                      this SDID) in clinical-date order, each starting with an 'Addendum <date>' heading in the PDF.
                   R3 format by content, not by the MIMETYPE label (27% of 'text/rtf' rows are plain text):
                      starts with '{\rtf' -> RTF converted to text (striprtf, as in Allscripts); otherwise kept as is.
                   R4 size guard: documents over 50 chunks (~100 KB text; p99 is 9 chunks) are flagged for review.
   Query C to F  : signatures, print header, file imports and insurance for the encounter PDF (agent 3.1.0 / 3.3.0, see below).
   Query B       : audit trail of the document (who created, edited, appended, signed it and when) from ML.DOCCONTB -
                   kept with the extract log as evidence of authorship; not sent to athena.
   HOW TO RUN    : F5 on ONA0067, enter :sdid. OUTPUT IS PHI (note text) - review on ONA0067 only. */

-- Query A. Text chunks of one document and its addenda.
WITH parts AS (
  SELECT d.SDID, 0 AS part_no, d.CLINICALDATE FROM ML.DOCUMENT d WHERE d.SDID = :sdid
  UNION ALL
  SELECT a.SDID, 1, a.CLINICALDATE FROM ML.DOCUMENT a WHERE a.XID = :sdid AND a.STATUS = 'S')
SELECT /*csv*/
  :sdid                                                          AS document_id,
  p.part_no                                                      AS is_addendum,
  p.SDID                                                         AS part_document_id,
  TO_CHAR(DATE '1960-01-01' + p.CLINICALDATE / 86400000000, 'MM/DD/YYYY HH24:MI') AS part_date,
  ROW_NUMBER() OVER (PARTITION BY p.SDID ORDER BY dd.DDID)       AS chunk_no,
  COUNT(*) OVER (PARTITION BY p.SDID)                            AS chunks,
  CASE WHEN COUNT(*) OVER (PARTITION BY p.SDID) > 50 THEN 'Y' ELSE 'N' END AS oversize_flag,
  dd.DATA                                                        AS chunk_text
FROM parts p
JOIN ML.DOCDATA dd ON dd.SDID = p.SDID
ORDER BY p.part_no, p.CLINICALDATE, p.SDID, dd.DDID;

-- Query B. Contribution / signature trail of the same document and its addenda.
SELECT /*csv*/
  c.SDID                                                         AS part_document_id,
  TO_CHAR(c.CONTB_TIME, 'MM/DD/YYYY HH24:MI')                    AS contribution_time,
  CASE c.CONTB_ACTION  -- DOCCONTB.CONTB_ACTION domain, athenaFlow 25.0 data dictionary
    WHEN 0 THEN 'Created' WHEN 1 THEN 'Edited' WHEN 2 THEN 'Contributed' WHEN 3 THEN 'Appended'
    WHEN 4 THEN 'Changed properties' WHEN 5 THEN 'Merged transcription text' WHEN 6 THEN 'Initial signature'
    WHEN 7 THEN 'Final signature' WHEN 8 THEN 'Additional signature' WHEN 9 THEN 'Committed clinical list changes'
    WHEN 10 THEN 'Replaced document' WHEN 11 THEN 'Imported from clinical messaging'
    WHEN 12 THEN 'Added unsigned clinical data' WHEN 13 THEN 'Changed unsigned clinical data'
    WHEN 14 THEN 'Removed unsigned clinical data' WHEN 15 THEN 'Discarded unsigned clinical data'
    WHEN 16 THEN 'Changed signed clinical data' WHEN 17 THEN 'Removed signed clinical data'
    WHEN 18 THEN 'Moved clinical data to another chart (filed in error)' WHEN 19 THEN 'Added free text block'
    WHEN 20 THEN 'Changed free text block' WHEN 21 THEN 'Removed free text block' WHEN 22 THEN 'Moved free text block'
    WHEN 23 THEN 'Merged free text blocks' WHEN 24 THEN 'Modified form doc template symbol'
    WHEN 25 THEN 'Inserted form component' WHEN 26 THEN 'Inserted text component'
    WHEN 27 THEN 'Inserted evaluated MEL expression' WHEN 28 THEN 'Removed form component'
    ELSE 'Action ' || c.CONTB_ACTION END AS action,
  c.USERNAME                                                     AS user_name_at_the_time,
  c.DATA_DESC                                                    AS data_type,     -- Obs, Prb, Med, All, Txt, ...
  c.NOTES                                                        AS notes
FROM ML.DOCCONTB c
WHERE c.SDID = :sdid OR c.SDID IN (SELECT a.SDID FROM ML.DOCUMENT a WHERE a.XID = :sdid AND a.STATUS = 'S')
ORDER BY c.CONTB_TIME, c.CONTBID;

-- Query C (agent 3.1.0, Stage 3 encounter PDF). The signatures athenaFlow prints under a note ("Electronically Signed by
-- <name> on <date> at <time>"): initial (6), final (7) and additional (8) signatures of the document and its signed
-- addenda, in signing order, with the signer's name parts (ML.USR) as the print shows them.
SELECT /*csv*/
  c.SDID                                                         AS part_document_id,
  TO_CHAR(c.CONTB_TIME, 'MM/DD/YYYY HH24:MI:SS')                 AS sign_time,
  c.CONTB_ACTION                                                 AS sign_action,
  c.USERNAME                                                     AS user_name,     -- the name at signing: what the print shows
  c.NOTES                                                        AS sign_note,
  u.FIRSTNAME AS first_name, u.MIDDLENAME AS middle_name, u.LASTNAME AS last_name, u.SUFFIXSTRING AS name_suffix
FROM ML.DOCCONTB c
LEFT JOIN ML.USR u ON u.PVID = c.USRID
WHERE c.CONTB_ACTION IN (6, 7, 8)
  AND (c.SDID = :sdid OR c.SDID IN (SELECT a.SDID FROM ML.DOCUMENT a WHERE a.XID = :sdid AND a.STATUS = 'S'))
ORDER BY c.CONTB_TIME, c.CONTBID;

-- Query D (agent 3.1.0). The print header of the same document: the patient's home phone (ML.PERSON.ALTPHONE - 'for
-- patients, this is the home phone number', athenaFlow 25.0 data dictionary) and the owning provider's name parts.
SELECT /*csv*/
  p.ALTPHONE                                                     AS home_phone,
  p.WORKPHONE                                                    AS work_phone,
  p.MIDDLENAME                                                   AS patient_middle,
  u.FIRSTNAME AS first_name, u.MIDDLENAME AS middle_name, u.LASTNAME AS last_name, u.SUFFIXSTRING AS name_suffix
FROM ML.DOCUMENT d
JOIN ML.PERSON p   ON p.PID = d.PID
LEFT JOIN ML.USR u ON u.PVID = d.USRID
WHERE d.SDID = :sdid;

-- Query E (agent 3.3.0). The imports of the attached files: athenaFlow prints "Filed automatically (without signature) on
-- <date> at <time>" under each attachment block. The note is 'Attachment: <comment of the block>'.
SELECT /*csv*/
  TO_CHAR(c.CONTB_TIME, 'MM/DD/YYYY HH24:MI:SS')                 AS filed_time,
  c.NOTES                                                        AS filed_note
FROM ML.DOCCONTB c
WHERE c.SDID = :sdid AND c.CONTB_ACTION = 3 AND c.USERNAME = 'LinkLogic' AND c.NOTES LIKE 'Attachment:%'
ORDER BY c.CONTB_TIME, c.CONTBID;

-- Query F (agent 3.3.0). The insurance of the print header: the chart's primary plan. It differs from the PM carrier, so it is
-- read here (compared with 5 athenaFlow prints, 12/16). Name = the short name when there is one.
SELECT /*csv*/
  NVL(TRIM(b.ABBREVNAME), TRIM(b.NAME))                          AS plan_name,
  c.PLANCODE                                                     AS plan_code,
  i.GRPNO                                                        AS group_no
FROM ML.DOCUMENT d
JOIN ML.INSURANC i      ON i.PID = d.PID AND i.PSISTATE = 'P'
LEFT JOIN ML.INSURECO c ON c.INSPLANID = i.INSPLANID
LEFT JOIN ML.BUSINESS b ON b.BUSID = c.BUSID
WHERE d.SDID = :sdid;
