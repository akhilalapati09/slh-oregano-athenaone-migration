/* 36_xform_crn - PROCESSING for Clientrecordnumber: the athena CRN import has ONE category/number pair per row, so each
   patient gets TWO rows (record_seq), each filling an athena custom field (Gear > Practice Manager > Custom Fields):
     1 = $(RECORD_CATEGORY)     <- PM PatientId (same value and category as the match key in the other files)  R-OLD-PM-ID
     2 = $(EHR_RECORD_CATEGORY) <- athenaFlow EHR chart MRN                                                      R-EHR-MRN
   Rules:
     - both rows need the patient to be included in Demographicsmatch;
     - row 2: EHR charts linked to the PM PatientId come from ref.ehr_mrn; charts the EHR marks obsolete (PSTATUS O =
       duplicate) are ignored when the patient also has a non-obsolete chart; exactly one distinct MRN left -> included,
       none -> 'no EHR chart linked', more than one -> left out for review.
   athena blanks a CRN that is missing from a later CRN import, so every run sends both rows for every included patient. */
DROP TABLE IF EXISTS xform.client_record_number;
GO  -- own batch: otherwise the statements below compile against an old table layout still present and fail (Msg 207)

SELECT m.pm_patient_id, m.ehr_mrn, m.ehr_status,
       CASE WHEN m.ehr_status = 'O' AND EXISTS (SELECT 1 FROM ref.ehr_mrn k WHERE k.pm_patient_id = m.pm_patient_id
                                                  AND ISNULL(k.ehr_status, '') <> 'O') THEN 0 ELSE 1 END AS usable
  INTO #link
  FROM (SELECT DISTINCT LTRIM(RTRIM(pm_patient_id)) AS pm_patient_id, LTRIM(RTRIM(ehr_mrn)) AS ehr_mrn, ehr_status
          FROM ref.ehr_mrn) m;

SELECT pm_patient_id, COUNT(DISTINCT ehr_mrn) AS charts, MIN(ehr_mrn) AS ehr_mrn, MIN(ehr_status) AS ehr_status
  INTO #pick
  FROM #link WHERE usable = 1 GROUP BY pm_patient_id;
CREATE CLUSTERED INDEX ix ON #pick (pm_patient_id);

SELECT
  pt.patient_profile_id, s.record_seq,
  CAST(CASE WHEN x.reason IS NULL THEN 1 ELSE 0 END AS bit) AS include_flag, x.reason AS exclude_reason,
  pt.last_name, pt.first_name, pt.middle_name, pt.legal_sex, pt.dob, pt.ssn, pt.address, pt.address_line_2,
  pt.city, pt.state, pt.zip, pt.home_phone, pt.work_phone, pt.mobile_phone,
  pt.client_record_number AS pm_patient_id,
  ISNULL(k.charts, 0) AS ehr_charts,
  k.ehr_status AS ehr_status,
  CASE WHEN k.charts = 1 THEN k.ehr_mrn END AS ehr_mrn,
  CAST(CASE s.record_seq WHEN 1 THEN '$(RECORD_CATEGORY)' ELSE '$(EHR_RECORD_CATEGORY)' END AS varchar(50))
    AS record_number_category,
  CASE s.record_seq WHEN 1 THEN NULLIF(LTRIM(RTRIM(pt.client_record_number)), '')
                    ELSE CASE WHEN k.charts = 1 THEN k.ehr_mrn END END AS record_number
INTO xform.client_record_number
FROM xform.patient pt
CROSS JOIN (VALUES (1), (2)) s (record_seq)
LEFT JOIN #pick k ON k.pm_patient_id = LTRIM(RTRIM(pt.client_record_number))
CROSS APPLY (SELECT CASE WHEN pt.include_flag = 0 THEN 'patient excluded: ' + pt.exclude_reason
                         WHEN s.record_seq = 1 AND NULLIF(LTRIM(pt.client_record_number), '') IS NULL
                           THEN 'no PM PatientId'
                         WHEN s.record_seq = 1 THEN NULL
                         WHEN k.pm_patient_id IS NULL THEN 'no EHR chart linked'
                         WHEN k.charts > 1 THEN 'linked to ' + CAST(k.charts AS varchar(10)) + ' EHR charts - review'
                    END AS reason) x;

ALTER TABLE xform.client_record_number ALTER COLUMN record_seq int NOT NULL;
ALTER TABLE xform.client_record_number ADD CONSTRAINT pk_xform_crn PRIMARY KEY (patient_profile_id, record_seq);

-- Demographicsmatch pair 2 (Record Number Category 2 / Client Record Number 2 = Legacy EHR ID): the same value as CRN
-- row 2, so both files always agree. Blank (category too) when the patient has no single usable EHR chart.
IF COL_LENGTH('xform.patient', 'ehr_record_number') IS NULL
  ALTER TABLE xform.patient ADD ehr_record_category varchar(50) NULL, ehr_record_number varchar(50) NULL;
GO  -- own batch: the UPDATE below must compile after the columns exist
UPDATE pt
   SET ehr_record_category = CASE WHEN c.record_number IS NOT NULL THEN c.record_number_category END,
       ehr_record_number   = c.record_number
  FROM xform.patient pt
  LEFT JOIN xform.client_record_number c
    ON c.patient_profile_id = pt.patient_profile_id AND c.record_seq = 2 AND c.include_flag = 1;

-- rule statistics (runs after 35_issues, so appended here)
INSERT etl.rule_stat (run_id, entity, field, rule_id, outcome, records)
SELECT $(RUN_ID), 'crn', '(record)', CASE c.record_seq WHEN 1 THEN 'R-OLD-PM-ID' ELSE 'R-EHR-MRN' END, o.outcome, COUNT(*)
  FROM xform.client_record_number c
 CROSS APPLY (SELECT CASE WHEN c.exclude_reason LIKE 'linked to %' THEN 'linked to 2+ EHR charts - review'
                          ELSE COALESCE(c.exclude_reason, 'included') END AS outcome) o
 GROUP BY c.record_seq, o.outcome;
UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM xform.client_record_number)
 WHERE run_id = $(RUN_ID) AND step = '36_xform_crn';
