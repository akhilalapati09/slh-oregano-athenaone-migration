/* EHR_S06_social_history.sql - SEGMENT 06: SOCIAL HISTORY (smoking, alcohol, ...).                            READ-ONLY.
   athena target : Notesfield import, Section Name SOCIALHISTORY (Notesfield Specifications.xlsx) - one note per
                   recorded value (so the history over time is kept), shown in the athena chart's Social History section.
   Source        : ML.OBS -> ML.OBSHEAD.
   Rules         : R1 current row only: XID = 1e35 AND CHANGE NOT IN (10,11,12).
                   R2 EVERY recorded value per item per patient, any date (full history - README D1); one note each.
                   R3 items = the soc CTE list below: RAW PULL (user 12/03) - every social-history term of the Q4 run
                      2026-11-26 (tobacco, alcohol, drugs, caffeine, marital / education / occupation, exercise). The
                      ETL builder keeps the basics (athena_clinical.SOCIAL_BASICS, client 12/02). Sexual history and
                      abuse history are NOT pulled (never migrated - minimum necessary). Left out as not social
                      history: counseling / education given, OT fields, lab values, exercise vitals, family-history
                      items, pregnancy education, quality-measure flags. README D7.
                   R4 Notes = '<item description>: <value>', Note Date = observation date.
   HOW TO RUN    : Query A: F5, enter one PM PatientId for :pm_patient_id. OUTPUT IS PHI - review on ONA0067 only.
                   Query B: lookup table only (no patient data) - safe to share. */

-- Query A. Social history notes for one patient.
WITH link AS (
  SELECT p.PID, p.PATIENTID AS ehr_mrn, TRIM(e.EXTERNALID) AS pm_patient_id, p.PSTATUS, p.ISPATIENT,
         p.LASTNAME, p.FIRSTNAME, p.MIDDLENAME, p.DATEOFBIRTH, p.SEX,
         SUM(CASE WHEN NVL(p.PSTATUS, 'A') <> 'O' THEN 1 ELSE 0 END) OVER (PARTITION BY TRIM(e.EXTERNALID)) AS live_charts
    FROM ML.EXTID e JOIN ML.PERSON p ON p.PID = e.INTERNALID
   WHERE e.EXTERNALSPACE = 1488220451000640 AND TRIM(e.EXTERNALID) = :pm_patient_id),
pat AS (SELECT * FROM link WHERE ISPATIENT = 'Y' AND (NVL(PSTATUS, 'A') <> 'O' OR live_charts = 0)),
soc AS (SELECT h.HDID, h.NAME, NVL(h.DESCRIPTION, h.NAME) AS label FROM ML.OBSHEAD h WHERE h.NAME IN (
      'SMOK STATUS', 'PAS CIG SMOK', 'ORALTOBACUSE', 'CIGARET SMKG', 'SMOK YR ST', 'SMOK YR Q', 'CIGAR USE',
      'TOBACCO USE', 'SMOK HX PPD', 'PSTSMKPPD', 'VAPE_USE', 'WHEN QUIT', 'CURPPD', 'SMOK HX TOTA', 'CIGARPIPEUSE',
      '#YRSQUITSMKE', 'SMOKSTARTAGE', 'SMOKES', 'CIGARETTE/D', 'ORAL TOBAC/D', 'CIGS HX', '# YRS SMOKER', 'CIGARS WEEK',
      'OTHR TOB USE', 'LCSYRSTSMOKN',
      'AUDIT-CQ1', 'AUDIT-CQ2', 'ALCOHOL USE', 'ETOH 6PLUS', 'ETOH USE', 'CURETOHUSE', 'ALCOHOL COMM', 'ALCOHOL TYPE',
      'ALCOHOL FREQ', '#DRINKS/OCCS', 'PMHALCOHOLSM', 'ETOH ABUSE', 'EH ETOHCOMM', 'ALCOHLYRQUIT', 'ALCHHXCMT',
      'ETOH EYE OPN', 'ETOH CUTDOWN', 'ETOH GUILT', 'ETOH ANGER', 'CAGE SA Q#1', 'CAGE SA Q#2', 'CAGE SA#3', 'CAGE SA#4',
      'DRUG USE', 'DRUGOFCHOICE', 'DRUGFREQ', 'DRUGUSECOMM', 'ILLDRUGUSECM', 'DRUGUSEQTDAT', 'SUBSALCHIRSK', 'SUBSSCRN',
      'CRAFFT SCORE', 'CRAFFT_SCORE', 'CRAFFTQ1', 'CRAFFT12MOQ1', 'CRAFFT12MOQ2',
      'CAFF_AMT', 'CAFFEINE USE', 'CAFFNUSECOMM', 'CAFFEINETYPE',
      'MARITAL STAT', 'EDUCA LEVEL', 'OCCUPATION#1', 'OCCUPATION#2', 'OCC COMMENT',
      'EXERCISE', 'EXERCISE TYP', 'EXERCISEFREQ', 'EXERCISE TIM', 'REGEXERCISE')),
vals AS (
  SELECT o.PID, o.OBSDATE, o.OBSID, TRIM(o.OBSVALUE) AS val, s.NAME, s.label
    FROM ML.OBS o JOIN soc s ON s.HDID = o.HDID
   WHERE o.PID IN (SELECT PID FROM pat)
     AND o.XID = 1e35 AND o.CHANGE NOT IN (10, 11, 12)
     AND TRIM(o.OBSVALUE) IS NOT NULL)
SELECT /*csv*/
  'Legacy Patient ID' AS "Record Number Category 1", pat.pm_patient_id AS "Client Record Number 1",
  pat.LASTNAME AS "Last Name", pat.FIRSTNAME AS "First Name", TO_CHAR(pat.DATEOFBIRTH, 'MM/DD/YYYY') AS "DOB",
  pat.SEX AS "Legal Sex",
  'SOCIALHISTORY'                                                AS "Section Name",
  SUBSTR(l.label || ': ' || l.val, 1, 4000)                      AS "Notes",
  TO_CHAR(l.OBSDATE, 'MM/DD/YYYY')                               AS "Note Date",
  pat.ehr_mrn AS src_ehr_mrn, l.NAME AS src_obs_name, l.OBSID AS src_obs_id
FROM vals l JOIN pat ON pat.PID = l.PID
ORDER BY pat.ehr_mrn, l.NAME, l.OBSDATE, l.OBSID;

-- Query B. Candidate social-history items in this EMR (lookup table only, no patient data).
SELECT /*csv*/ h.HDID, h.NAME, h.DESCRIPTION, h.OBSTYPE
  FROM ML.OBSHEAD h
 WHERE REGEXP_LIKE(h.NAME || ' ' || h.DESCRIPTION,
                   'SMOK|TOBAC|CIGAR|VAP|ALCOH|ETOH|DRINK|DRUG USE|SUBSTANCE|EXERC|OCCUP|MARITAL|CAFF|SEXUAL', 'i')
 ORDER BY h.NAME;
