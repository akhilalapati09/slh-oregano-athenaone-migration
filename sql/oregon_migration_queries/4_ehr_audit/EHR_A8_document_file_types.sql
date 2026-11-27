/* EHR_A8_document_file_types.sql - which DOCUMENT TYPES and FILE TYPES exist for OUR patients (PM-linked).
   READ-ONLY, counts + document type names + file extensions only (no patient data, no file names or paths).
   WHY: sizes the document migration - how many documents per type are plain note text (ML.DOCDATA), how many carry an
   attached file (scan, PDF, image - ML.EXTREFERENCES points at the file) or an embedded image (ML.DOCIMAGES).
   Each query stands alone: if the read-only login cannot read EXTREFERENCES or DOCIMAGES, Query B or C fails with
   ORA-00942 / ORA-01031 and the others still run (ask for a SELECT grant, as in EHR_A0).
   Heavy: full pass over DOCUMENT (all years). Run outside clinic hours. */

-- Query A. Document type x note format x status (signed S, unsigned U, on hold H, in progress A).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(dt.DESCRIPTION, 'type ' || d.DOCTYPE) AS document_type, NVL(d.MIMETYPE, '<blank>') AS note_format,
       NVL(d.STATUS, '<blank>') AS status, NVL(d.ORIGIN, '<blank>') AS origin,
       COUNT(*) AS documents, COUNT(DISTINCT d.PID) AS patients,
       SUM(CASE WHEN d.HASEXTREF = 1 THEN 1 ELSE 0 END) AS with_attached_file,
       TO_CHAR(DATE '1960-01-01' + MIN(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000 THEN d.CLINICALDATE END)
               / 86400000000, 'YYYY') AS first_year,
       TO_CHAR(DATE '1960-01-01' + MAX(CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000 THEN d.CLINICALDATE END)
               / 86400000000, 'YYYY') AS last_year
  FROM ML.DOCUMENT d JOIN pats p ON p.pid = d.PID
  LEFT JOIN ML.DOCTYPES dt ON dt.DTID = d.DOCTYPE
 GROUP BY NVL(dt.DESCRIPTION, 'type ' || d.DOCTYPE), NVL(d.MIMETYPE, '<blank>'), NVL(d.STATUS, '<blank>'),
          NVL(d.ORIGIN, '<blank>')
 ORDER BY documents DESC;

-- Query B. Attached files: document type x file extension x reference type (1 image, 2 sound, 3 text, 4 other).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(dt.DESCRIPTION, 'type ' || d.DOCTYPE) AS document_type,
       NVL(LOWER(REGEXP_SUBSTR(TRIM(x.MONIKER), '\.([A-Za-z0-9]{1,5})$', 1, 1, NULL, 1)), '<no extension>') AS file_extension,
       x.REFERENCETYPE AS reference_type,
       COUNT(*) AS attached_files, COUNT(DISTINCT x.DOCID) AS documents, COUNT(DISTINCT d.PID) AS patients
  FROM ML.EXTREFERENCES x
  JOIN ML.DOCUMENT d ON d.SDID = x.DOCID
  JOIN pats p ON p.pid = d.PID
  LEFT JOIN ML.DOCTYPES dt ON dt.DTID = d.DOCTYPE
 GROUP BY NVL(dt.DESCRIPTION, 'type ' || d.DOCTYPE),
          NVL(LOWER(REGEXP_SUBSTR(TRIM(x.MONIKER), '\.([A-Za-z0-9]{1,5})$', 1, 1, NULL, 1)), '<no extension>'), x.REFERENCETYPE
 ORDER BY attached_files DESC;

-- Query C. Images stored inside the database (attached to chart documents): document type, count and size.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ NVL(dt.DESCRIPTION, 'type ' || d.DOCTYPE) AS document_type,
       COUNT(*) AS images, COUNT(DISTINCT i.SDID) AS documents, COUNT(DISTINCT i.PID) AS patients,
       ROUND(SUM(NVL(i.IMAGE_SZ, 0)) / 1048576) AS image_mb
  FROM ML.DOCIMAGES i
  JOIN pats p ON p.pid = i.PID
  LEFT JOIN ML.DOCUMENT d ON d.SDID = i.SDID
  LEFT JOIN ML.DOCTYPES dt ON dt.DTID = d.DOCTYPE
 GROUP BY NVL(dt.DESCRIPTION, 'type ' || d.DOCTYPE)
 ORDER BY images DESC;

-- Query D. WHERE the attached files are stored: storage root of each file reference (server and share, drive, or web
-- server) - never the rest of the path or the file name, which can hold a patient name and date of birth. Web addresses
-- stop at the first character that is not part of a server name, '/' in a network path counts as a backslash, and a
-- drive's top folder is shown only for the standard Windows folders. CHR(92) is the backslash character.
-- A reference in a shape not listed here is shown only by its first 3 characters and its length.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
refs AS (
  SELECT x.DOCID, REGEXP_REPLACE(TRIM(x.MONIKER), '://[^/@]*@', '://') AS m0,
         REPLACE(TRIM(x.MONIKER), '/', CHR(92)) AS m, TO_CHAR(d.DB_CREATE_DATE, 'YYYY') AS yr
    FROM ML.EXTREFERENCES x
    JOIN ML.DOCUMENT d ON d.SDID = x.DOCID
    JOIN pats p ON p.pid = d.PID)
SELECT /*csv*/ r.storage_root, r.file_extension, COUNT(*) AS attached_files, COUNT(DISTINCT r.DOCID) AS documents,
       MIN(r.yr) AS first_year, MAX(r.yr) AS last_year
  FROM (SELECT DOCID, yr,
               CASE WHEN m IS NULL THEN '<no reference>'
                    WHEN REGEXP_LIKE(m0, '^[A-Za-z]{2,}://')
                      THEN LOWER(NVL(REGEXP_SUBSTR(m0, '^[A-Za-z]{2,}://[A-Za-z0-9.:_-]+'), '<web address>'))
                    WHEN SUBSTR(m, 1, 2) = CHR(92) || CHR(92) AND INSTR(m, CHR(92), 1, 4) > 0
                      THEN UPPER(SUBSTR(m, 1, INSTR(m, CHR(92), 1, 4) - 1))                  -- two backslashes, server, share
                    WHEN SUBSTR(m, 1, 2) = CHR(92) || CHR(92) AND INSTR(m, CHR(92), 1, 3) > 0
                      THEN UPPER(SUBSTR(m, 1, INSTR(m, CHR(92), 1, 3) - 1))                  -- two backslashes, server
                    WHEN UPPER(REGEXP_SUBSTR(m, '[^' || CHR(92) || ']+', 1, 2)) IN ('PROGRAM FILES', 'PROGRAM FILES (X86)',
                         'USERS', 'DOCUMENTS AND SETTINGS', 'WINDOWS') AND SUBSTR(m, 2, 2) = ':' || CHR(92)
                      THEN UPPER(SUBSTR(m, 1, INSTR(m, CHR(92), 1, 2) - 1))                  -- drive and Windows folder
                    WHEN SUBSTR(m, 2, 1) = ':' THEN UPPER(SUBSTR(m, 1, 2))                   -- drive only
                    ELSE '<starts with ' || SUBSTR(m, 1, 3) || ', ' || LENGTH(m) || ' characters>' END AS storage_root,
               NVL(LOWER(REGEXP_SUBSTR(m, '[.]([A-Za-z0-9]{1,5})$', 1, 1, NULL, 1)), '<no extension>') AS file_extension
          FROM refs) r
 GROUP BY r.storage_root, r.file_extension
 ORDER BY attached_files DESC;
