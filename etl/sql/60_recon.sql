/* 60_recon - RECONCILIATION: every source row is accounted for (source = processed = included + excluded) and every
   included row reaches the output file. A mismatch fails the run. */
DELETE etl.recon WHERE run_id = $(RUN_ID);
INSERT etl.recon (run_id, entity, source_rows, included_rows, excluded_rows, output_rows, balanced)
SELECT $(RUN_ID), e.entity, e.src, e.inc, e.exc, e.outp,
       CASE WHEN e.src = e.inc + e.exc AND e.inc = e.outp THEN 1 ELSE 0 END
FROM (
  SELECT 'patient' AS entity, (SELECT COUNT(*) FROM src.patient) AS src,
         (SELECT COUNT(*) FROM xform.patient WHERE include_flag = 1) AS inc,
         (SELECT COUNT(*) FROM xform.patient WHERE include_flag = 0) AS exc,
         (SELECT COUNT(*) FROM out.demographicsmatch) AS outp
  UNION ALL
  SELECT 'policy', (SELECT COUNT(*) FROM src.policy),
         (SELECT COUNT(*) FROM xform.policy WHERE include_flag = 1), (SELECT COUNT(*) FROM xform.policy WHERE include_flag = 0),
         (SELECT COUNT(*) FROM out.patientinsurance)
  UNION ALL
  SELECT 'appointment', (SELECT COUNT(*) FROM src.appointment),
         (SELECT COUNT(*) FROM xform.appointment WHERE include_flag = 1),
         (SELECT COUNT(*) FROM xform.appointment WHERE include_flag = 0),
         (SELECT COUNT(*) FROM out.appointment_future) + (SELECT COUNT(*) FROM out.appointment_history)
  UNION ALL
  SELECT 'encounter', (SELECT COUNT(*) FROM src.visit),
         (SELECT COUNT(*) FROM xform.encounter WHERE include_flag = 1),
         (SELECT COUNT(*) FROM xform.encounter WHERE include_flag = 0), (SELECT COUNT(*) FROM out.encounter_history)
  UNION ALL
  SELECT 'provider', (SELECT COUNT(*) FROM xform.provider), (SELECT COUNT(*) FROM xform.provider), 0,
         (SELECT COUNT(*) FROM out.provider_worksheet)
  UNION ALL
  SELECT 'crn', 2 * (SELECT COUNT(*) FROM xform.patient),   -- 2 record numbers per patient (Legacy Patient ID, Legacy EHR ID)
         (SELECT COUNT(*) FROM xform.client_record_number WHERE include_flag = 1),
         (SELECT COUNT(*) FROM xform.client_record_number WHERE include_flag = 0), (SELECT COUNT(*) FROM out.clientrecordnumber)
) e;
UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM etl.recon WHERE run_id = $(RUN_ID)) WHERE run_id = $(RUN_ID) AND step = '60_recon';
IF EXISTS (SELECT 1 FROM etl.recon WHERE run_id = $(RUN_ID) AND balanced = 0)
  THROW 50060, 'Reconciliation does not balance - see etl.recon for this run.', 1;
