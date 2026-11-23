/* ehr_clinical_profile.sql - sizes the athenaFlow clinical data for the migration scope. READ-ONLY, counts only.
   Every result is a count, a code, a year or a masked shape - no patient values - safe to paste back.

   HOW TO RUN (SQL Developer on ONA0067, connection cpoemr):
     - Click inside ONE query (Q1..Q7) and press F5 (Run Script). Output appears in "Script Output" as comma-separated
       text because of the /*csv*/ hint - copy it from there (no column alignment problems, no lost separators).
     - Run one query at a time; each says roughly how heavy it is. Run the heavy ones outside clinic hours.

   WHY IT IS FASTER THAN THE FIRST VERSION
     - Our patients (EXTID space MIK-NEUROLOGY) are read once per query into a small materialized set (pats), then joined.
     - Aggregate first, then join lookup tables (DOCTYPES, OBSHEAD) on the small result, not on every row.
     - Format checks use SAMPLE (a random slice of blocks) instead of sorting millions of documents.
     - No PARALLEL hints on purpose: this is their live EHR.

   VERSIONING (from the athenaFlow data dictionary)
     - PROBLEM / MEDICATE / ALLERGY / OBS / ORDERS keep a change chain: the current row has XID = 1e35, older rows point to
       the newer one. CHANGE 10/11/12 = filed in error. So "current" below = XID = 1e35 AND CHANGE NOT IN (10,11,12).
     - DOCUMENT.XID on an Append document = SDID of the master document it is appended to. */


-- Q1. Document types for our patients (one row per type).                         Heavy: one pass over DOCUMENT.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
agg AS (
  SELECT d.DOCTYPE, COUNT(*) AS documents, COUNT(DISTINCT d.PID) AS patients,
         SUM(CASE WHEN d.STATUS = 'S' THEN 1 ELSE 0 END) AS signed,
         SUM(CASE WHEN d.MIMETYPE = 'text/rtf' THEN 1 ELSE 0 END) AS rtf,
         SUM(CASE WHEN d.XID IS NOT NULL AND d.XID <> 0 AND d.XID < 1e30 THEN 1 ELSE 0 END) AS appended_to_other
    FROM ML.DOCUMENT d JOIN pats p ON p.pid = d.PID
   GROUP BY d.DOCTYPE)
SELECT /*csv*/ NVL(dt.DESCRIPTION, '<type ' || a.DOCTYPE || '>') AS doc_type, a.DOCTYPE AS type_id,
       a.documents, a.patients, a.signed, a.rtf, a.appended_to_other
  FROM agg a LEFT JOIN ML.DOCTYPES dt ON dt.DTID = a.DOCTYPE
 ORDER BY a.documents DESC;


-- Q2. Note text size (ALREADY DONE: 9,939,786 docs, 20,502,922 chunks, 26,388 MB). Re-run only if the scope changes.
--     Heavy: full pass over DOCDATA. The per-document average is plain (the first version over-weighted big documents).
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
per_doc AS (
  SELECT dd.SDID, COUNT(*) AS n, SUM(LENGTH(dd.DATA)) AS chars
    FROM ML.DOCDATA dd
   WHERE dd.SDID IN (SELECT d.SDID FROM ML.DOCUMENT d JOIN pats p ON p.pid = d.PID)
   GROUP BY dd.SDID)
SELECT /*csv*/ COUNT(*) AS docs_with_text, SUM(n) AS chunks, ROUND(SUM(chars) / 1048576) AS text_mb,
       ROUND(AVG(n), 1) AS avg_chunks, ROUND(PERCENTILE_CONT(0.99) WITHIN GROUP (ORDER BY n)) AS p99_chunks, MAX(n) AS max_chunks
  FROM per_doc;


-- Q3. Text format of signed documents: RTF or not, and for non-RTF the SHAPE of the first 12 characters
--     (letters -> A, digits -> 9, whitespace -> _ ; punctuation kept). ~0.2% random sample.     Light: seconds to a minute.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
s AS (SELECT d.SDID, d.DOCTYPE FROM ML.DOCUMENT SAMPLE (0.2) d JOIN pats p ON p.pid = d.PID WHERE d.STATUS = 'S'),
first_chunk AS (
  SELECT s.DOCTYPE, LTRIM(dd.DATA, ' ' || CHR(9) || CHR(10) || CHR(13)) AS txt
    FROM s JOIN ML.DOCDATA dd
      ON dd.SDID = s.SDID AND dd.DDID = (SELECT MIN(x.DDID) FROM ML.DOCDATA x WHERE x.SDID = s.SDID))
SELECT /*csv*/ * FROM (
  SELECT CASE WHEN txt IS NULL THEN 'empty' WHEN txt LIKE '{\rtf%' THEN 'RTF' ELSE 'not RTF' END AS fmt,
         CASE WHEN txt IS NULL OR txt LIKE '{\rtf%' THEN NULL
              ELSE REGEXP_REPLACE(REGEXP_REPLACE(REGEXP_REPLACE(SUBSTR(txt, 1, 12), '[A-Za-z]', 'A'), '[0-9]', '9'),
                                  '[[:space:]]', '_') END AS starts_like,
         COUNT(*) AS documents, COUNT(DISTINCT DOCTYPE) AS doc_types
    FROM first_chunk
   GROUP BY CASE WHEN txt IS NULL THEN 'empty' WHEN txt LIKE '{\rtf%' THEN 'RTF' ELSE 'not RTF' END,
            CASE WHEN txt IS NULL OR txt LIKE '{\rtf%' THEN NULL
                 ELSE REGEXP_REPLACE(REGEXP_REPLACE(REGEXP_REPLACE(SUBSTR(txt, 1, 12), '[A-Za-z]', 'A'), '[0-9]', '9'),
                                     '[[:space:]]', '_') END
   ORDER BY documents DESC)
 WHERE ROWNUM <= 20;


-- Q3b. The non-RTF documents: which document types, and the template label they start with (the word before the first
--      ':' - e.g. a form heading). A label is shown only if 50+ sampled documents share it (template text, never an
--      individual value); everything else is '<other>'. Same ~0.2% sample idea.                  Light: seconds to a minute.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
s AS (SELECT d.SDID, d.DOCTYPE FROM ML.DOCUMENT SAMPLE (0.2) d JOIN pats p ON p.pid = d.PID WHERE d.STATUS = 'S'),
first_chunk AS (
  SELECT s.DOCTYPE, LTRIM(dd.DATA, ' ' || CHR(9) || CHR(10) || CHR(13)) AS txt
    FROM s JOIN ML.DOCDATA dd
      ON dd.SDID = s.SDID AND dd.DDID = (SELECT MIN(x.DDID) FROM ML.DOCDATA x WHERE x.SDID = s.SDID)),
non_rtf AS (
  SELECT DOCTYPE, REGEXP_SUBSTR(txt, '^([A-Za-z]{1,20}):', 1, 1, NULL, 1) AS label,
         CASE WHEN REGEXP_LIKE(SUBSTR(txt, 1, 12), '^[[:space:]]+$') THEN 'Y' ELSE 'N' END AS blank_start
    FROM first_chunk WHERE txt IS NOT NULL AND txt NOT LIKE '{\rtf%'),
labelled AS (
  SELECT n.DOCTYPE, n.blank_start,
         CASE WHEN COUNT(*) OVER (PARTITION BY n.label) >= 50 THEN NVL(n.label, '<no label>') ELSE '<other>' END AS label
    FROM non_rtf n)
SELECT /*csv*/ NVL(dt.DESCRIPTION, '<type ' || l.DOCTYPE || '>') AS doc_type, l.label, l.blank_start, COUNT(*) AS documents
  FROM labelled l LEFT JOIN ML.DOCTYPES dt ON dt.DTID = l.DOCTYPE
 GROUP BY dt.DESCRIPTION, l.DOCTYPE, l.label, l.blank_start
 ORDER BY documents DESC;


-- Q4. Structured clinical data: all rows vs CURRENT rows (active version, not filed in error).   Medium-heavy.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ 'PROBLEM' AS tbl, COUNT(*) AS all_rows,
       SUM(CASE WHEN t.XID = 1e35 AND t.CHANGE NOT IN (10, 11, 12) THEN 1 ELSE 0 END) AS current_rows,
       COUNT(DISTINCT t.PID) AS patients
  FROM ML.PROBLEM t JOIN pats p ON p.pid = t.PID
UNION ALL
SELECT 'MEDICATE', COUNT(*), SUM(CASE WHEN t.XID = 1e35 AND t.CHANGE NOT IN (10, 11, 12) THEN 1 ELSE 0 END), COUNT(DISTINCT t.PID)
  FROM ML.MEDICATE t JOIN pats p ON p.pid = t.PID
UNION ALL
SELECT 'ALLERGY', COUNT(*), SUM(CASE WHEN t.XID = 1e35 AND t.CHANGE NOT IN (10, 11, 12) THEN 1 ELSE 0 END), COUNT(DISTINCT t.PID)
  FROM ML.ALLERGY t JOIN pats p ON p.pid = t.PID
UNION ALL
SELECT 'ORDERS', COUNT(*), SUM(CASE WHEN t.XID = 1e35 AND t.CHANGE NOT IN (10, 11, 12) THEN 1 ELSE 0 END), COUNT(DISTINCT t.PID)
  FROM ML.ORDERS t JOIN pats p ON p.pid = t.PID
UNION ALL
SELECT 'OBS', COUNT(*), SUM(CASE WHEN t.XID = 1e35 AND t.CHANGE NOT IN (10, 11, 12) THEN 1 ELSE 0 END), COUNT(DISTINCT t.PID)
  FROM ML.OBS t JOIN pats p ON p.pid = t.PID;


-- Q5. Signed documents per type per year (to choose a date window). Top 12 types only.          Heavy: one pass over DOCUMENT.
--     year_decoded assumes CLINICALDATE = microseconds since 1960-01-01 - check it matches visit years seen in charts;
--     db_year (row creation) is the fallback if it does not. Plain day arithmetic (86,400,000,000 us per day), no INTERVAL
--     (NUMTODSINTERVAL overflows: ORA-01873). Values outside 0..100 years give a NULL year instead of an error.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
docs AS (
  SELECT d.DOCTYPE, EXTRACT(YEAR FROM d.DB_CREATE_DATE) AS db_year,
         CASE WHEN d.CLINICALDATE BETWEEN 0 AND 3153600000000000
              THEN EXTRACT(YEAR FROM DATE '1960-01-01' + d.CLINICALDATE / 86400000000) END AS year_decoded
    FROM ML.DOCUMENT d JOIN pats p ON p.pid = d.PID
   WHERE d.STATUS = 'S'),
agg AS (
  SELECT DOCTYPE, year_decoded, db_year, COUNT(*) AS documents FROM docs GROUP BY DOCTYPE, year_decoded, db_year),
top_types AS (SELECT DOCTYPE FROM (SELECT DOCTYPE FROM agg GROUP BY DOCTYPE ORDER BY SUM(documents) DESC) WHERE ROWNUM <= 12)
SELECT /*csv*/ NVL(dt.DESCRIPTION, '<type ' || a.DOCTYPE || '>') AS doc_type, a.year_decoded, a.db_year, a.documents
  FROM agg a JOIN top_types t ON t.DOCTYPE = a.DOCTYPE LEFT JOIN ML.DOCTYPES dt ON dt.DTID = a.DOCTYPE
 ORDER BY 1, 2, 3;


-- Q6. Observations (OBS, 70M rows): top 40 observation types, current rows only, with year range and last-3-years count.
--     Tells us what OBS really is (vitals vs labs vs flowsheets) and how much a date window removes.   Heavy: one pass over OBS.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640),
agg AS (
  SELECT o.HDID, COUNT(*) AS n_rows, COUNT(DISTINCT o.PID) AS patients,
         MIN(EXTRACT(YEAR FROM o.OBSDATE)) AS first_year, MAX(EXTRACT(YEAR FROM o.OBSDATE)) AS last_year,
         SUM(CASE WHEN o.OBSDATE >= ADD_MONTHS(TRUNC(SYSDATE), -36) THEN 1 ELSE 0 END) AS last_3_years
    FROM ML.OBS o JOIN pats p ON p.pid = o.PID
   WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
   GROUP BY o.HDID),
top_obs AS (SELECT * FROM (SELECT * FROM agg ORDER BY n_rows DESC) WHERE ROWNUM <= 40)
SELECT /*csv*/ h.NAME AS obs_name, h.DESCRIPTION AS obs_description, h.OBSTYPE, h.LOINCCODE, h.UNIT,
       t.n_rows, t.patients, t.first_year, t.last_year, t.last_3_years
  FROM top_obs t LEFT JOIN ML.OBSHEAD h ON h.HDID = t.HDID
 ORDER BY t.n_rows DESC;


-- Q7. How much a date window removes, across everything (signed docs + current structured rows).   Heavy: run last.
--     Change the 36 (months) to try other windows.
WITH pats AS (SELECT /*+ MATERIALIZE */ DISTINCT INTERNALID AS pid FROM ML.EXTID WHERE EXTERNALSPACE = 1488220451000640)
SELECT /*csv*/ 'DOCUMENT (signed)' AS what, COUNT(*) AS all_rows,
       SUM(CASE WHEN d.DB_CREATE_DATE >= ADD_MONTHS(TRUNC(SYSDATE), -36) THEN 1 ELSE 0 END) AS in_window
  FROM ML.DOCUMENT d JOIN pats p ON p.pid = d.PID WHERE d.STATUS = 'S'
UNION ALL
SELECT 'OBS (current)', COUNT(*), SUM(CASE WHEN o.OBSDATE >= ADD_MONTHS(TRUNC(SYSDATE), -36) THEN 1 ELSE 0 END)
  FROM ML.OBS o JOIN pats p ON p.pid = o.PID WHERE o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
UNION ALL
SELECT 'ORDERS (current)', COUNT(*), SUM(CASE WHEN r.ORDERDATE >= ADD_MONTHS(TRUNC(SYSDATE), -36) THEN 1 ELSE 0 END)
  FROM ML.ORDERS r JOIN pats p ON p.pid = r.PID WHERE r.XID = 1e35 AND r.CHANGE NOT IN (10, 11, 12);
