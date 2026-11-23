/* 20_appt_clinical_link - PM appointment <-> EHR clinical entry links in the sync staging database $(STAGE_DB).
   Run by the operator on the box after every batch of the run is staged (controller `status`: batches_loaded=n/n). It is
   independent of the ETL (the ETL does not read stage.appt_clinical_link): before or after etl/run_etl.py, any time before
   the load is approved. The sa password is fetched on the box, never typed:
     sqlcmd -S localhost -U sa -C -b -d master -v STAGE_DB="oregano_stage" -i 20_appt_clinical_link.sql
   Rule (decided 2026-11-23 from a count-only probe of the live EHR: there is NO exact key between an EHR entry and a PM
   appointment). Same PM patient (dbo.PatientProfile.PatientId = the entry's Client Record Number 1; a PatientId on two
   profiles links nothing) and the same calendar day, counting only patient appointments (ApptKind = 1) that are not
   cancelled (Canceled 0 or NULL - the PM columns the ETL reads have no separate no-show status):
     exactly one such appointment                     -> link_rule 'same_day'
     two or more, and the entry's location equals the facility (DoctorFacility.ListName, trimmed, case-insensitive) of
     exactly one of them                              -> link_rule 'same_day_location'
     otherwise                                        -> no row: the entry stays patient-level (counted, never dropped)
   Linked segments (staging table ehr.<output name lower case>; columns = the signed-off query headers with every
   character other than A-Z a-z 0-9 _ turned into _):
     S01 ehr_s01_problems          record src_problem_id       through the note src_entered_in_document
     S02 ehr_s02_medications       record src_medication_id    through the note src_entered_in_document
     S03 ehr_s03_allergies         record src_allergy_id       through the note src_entered_in_document
     S04 ehr_s04_immunizations     record src_immunization_id  through the note src_entered_in_document
     S05 ehr_s05_vitals_a          record src_obs_id           through the note src_entered_in_document
     S06 ehr_s06_social_history_a  record src_obs_id           date Note_Date           location (none)
     S07 ehr_s07_family_history    record src_table:src_id     date Note_Date           location (none)
     S08 ehr_s08_surgical_history  record src_problem_id       date Surgery_Date        location (none)
     S09 ehr_s09_documents_index   record src_document_id      date Document_Date_Time  location Department
   "Through the note": an S01-S05 entry takes the date and location of the signed note it was entered in - the S09 row of
   the same patient whose src_document_id equals the entry's src_entered_in_document (its Document_Date_Time and
   Department). Neither the database create date (shared by bulk-converted rows, late for documentation entered later)
   nor the onset / start date (when the condition began) is the visit's date. No note id, or a note not in S09: the entry
   stays patient-level, counted as no_note.
   Skipped: EHR_S00_patient_scope (who is in scope, no clinical date), EHR_S05_vitals_B and EHR_S06_social_history_B
   (lookup tables, no patient), S10 (document text: not extracted).
   Dates are text 'MM/DD/YYYY' or 'MM/DD/YYYY HH24:MI' (Oracle TO_CHAR in the queries): the first 10 characters go through
   TRY_CONVERT(date, ..., 101); a blank date is counted as no_date, an unparseable one as unparseable_date - never an error.
   A segment table not staged yet counts zero rows. Idempotent: stage.appt_clinical_link is rebuilt (DELETE, then INSERT)
   in ONE transaction; the ehr tables are only read. Output: one count row per segment - no data values. */
SET NOCOUNT ON;
SET XACT_ABORT ON;
USE [$(STAGE_DB)];
GO

CREATE TABLE #entry (
    segment varchar(4) COLLATE DATABASE_DEFAULT NOT NULL,
    src_record_id nvarchar(200) COLLATE DATABASE_DEFAULT NULL,
    pm_patient_id nvarchar(200) COLLATE DATABASE_DEFAULT NULL,
    note_id nvarchar(200) COLLATE DATABASE_DEFAULT NULL,
    date_text nvarchar(200) COLLATE DATABASE_DEFAULT NULL,
    location nvarchar(400) COLLATE DATABASE_DEFAULT NULL,
    note_found bit NOT NULL DEFAULT 0
);

IF OBJECT_ID(N'ehr.ehr_s01_problems', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S01', src_problem_id, Client_Record_Number_1, src_entered_in_document, NULL, NULL
      FROM ehr.ehr_s01_problems;
IF OBJECT_ID(N'ehr.ehr_s02_medications', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S02', src_medication_id, Client_Record_Number_1, src_entered_in_document, NULL, NULL
      FROM ehr.ehr_s02_medications;
IF OBJECT_ID(N'ehr.ehr_s03_allergies', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S03', src_allergy_id, Client_Record_Number_1, src_entered_in_document, NULL, NULL
      FROM ehr.ehr_s03_allergies;
IF OBJECT_ID(N'ehr.ehr_s04_immunizations', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S04', src_immunization_id, Client_Record_Number_1, src_entered_in_document, NULL, NULL
      FROM ehr.ehr_s04_immunizations;
IF OBJECT_ID(N'ehr.ehr_s05_vitals_a', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S05', src_obs_id, Client_Record_Number_1, src_entered_in_document, NULL, NULL
      FROM ehr.ehr_s05_vitals_a;
IF OBJECT_ID(N'ehr.ehr_s06_social_history_a', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S06', src_obs_id, Client_Record_Number_1, NULL, Note_Date, NULL
      FROM ehr.ehr_s06_social_history_a;
IF OBJECT_ID(N'ehr.ehr_s07_family_history', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S07', CONCAT(src_table, N':', src_id), Client_Record_Number_1, NULL, Note_Date, NULL
      FROM ehr.ehr_s07_family_history;
IF OBJECT_ID(N'ehr.ehr_s08_surgical_history', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S08', src_problem_id, Client_Record_Number_1, NULL, Surgery_Date, NULL
      FROM ehr.ehr_s08_surgical_history;
IF OBJECT_ID(N'ehr.ehr_s09_documents_index', N'U') IS NOT NULL
    INSERT #entry (segment, src_record_id, pm_patient_id, note_id, date_text, location)
    SELECT 'S09', src_document_id, Client_Record_Number_1, NULL, Document_Date_Time, Department
      FROM ehr.ehr_s09_documents_index;

-- the notes (S09 documents) by patient and document id: their date/time and department
CREATE TABLE #note (
    pm_patient_id nvarchar(200) COLLATE DATABASE_DEFAULT NOT NULL,
    note_id nvarchar(200) COLLATE DATABASE_DEFAULT NOT NULL,
    date_text nvarchar(200) COLLATE DATABASE_DEFAULT NULL,
    location nvarchar(400) COLLATE DATABASE_DEFAULT NULL
);
INSERT #note (pm_patient_id, note_id, date_text, location)
SELECT LTRIM(RTRIM(pm_patient_id)), LTRIM(RTRIM(src_record_id)), MIN(date_text), MIN(location)
  FROM #entry
 WHERE segment = 'S09' AND NULLIF(LTRIM(RTRIM(src_record_id)), N'') IS NOT NULL AND pm_patient_id IS NOT NULL
 GROUP BY LTRIM(RTRIM(pm_patient_id)), LTRIM(RTRIM(src_record_id));

UPDATE e
   SET e.date_text = n.date_text, e.location = n.location, e.note_found = 1
  FROM #entry e
  JOIN #note n ON n.note_id = LTRIM(RTRIM(e.note_id)) AND n.pm_patient_id = LTRIM(RTRIM(e.pm_patient_id))
 WHERE e.segment IN ('S01', 'S02', 'S03', 'S04', 'S05');
GO

-- PM PatientId -> the one PatientProfileId carrying it
SELECT p.PatientId AS pm_patient_id, MIN(p.PatientProfileId) AS patient_profile_id
  INTO #patient
  FROM dbo.PatientProfile p
 WHERE p.PatientId IS NOT NULL
 GROUP BY p.PatientId
HAVING COUNT(*) = 1;

-- candidate appointments: patient appointments that are not cancelled, by profile and calendar day
SELECT a.AppointmentsId AS appointments_id, a.OwnerId AS patient_profile_id, CAST(a.ApptStart AS date) AS appt_date,
       UPPER(LTRIM(RTRIM(f.ListName))) AS facility
  INTO #appt
  FROM dbo.Appointments a
  LEFT JOIN dbo.DoctorFacility f ON f.DoctorFacilityId = a.FacilityId
 WHERE a.ApptKind = 1 AND ISNULL(a.Canceled, 0) = 0 AND a.ApptStart IS NOT NULL;
CREATE INDEX ix_appt ON #appt (patient_profile_id, appt_date);

SELECT e.segment, e.src_record_id, x.outcome,
       CASE x.outcome WHEN 'same_day' THEN c.day_id WHEN 'same_day_location' THEN c.location_id END AS appointments_id
  INTO #classified
  FROM #entry e
  LEFT JOIN #patient p ON p.pm_patient_id = LTRIM(RTRIM(e.pm_patient_id))
 CROSS APPLY (SELECT NULLIF(LTRIM(RTRIM(e.date_text)), N'') AS date_text,
                     UPPER(NULLIF(LTRIM(RTRIM(e.location)), N'')) AS location) n
 CROSS APPLY (SELECT TRY_CONVERT(date, LEFT(n.date_text, 10), 101) AS clinical_date) d
 OUTER APPLY (SELECT COUNT(*) AS day_count,
                     SUM(CASE WHEN a.facility = n.location THEN 1 ELSE 0 END) AS location_count,
                     MIN(a.appointments_id) AS day_id,
                     MIN(CASE WHEN a.facility = n.location THEN a.appointments_id END) AS location_id
                FROM #appt a
               WHERE a.patient_profile_id = p.patient_profile_id AND a.appt_date = d.clinical_date) c
 CROSS APPLY (SELECT CASE WHEN NULLIF(LTRIM(RTRIM(e.src_record_id)), N'') IS NULL THEN 'no_record_id'
                          WHEN e.segment IN ('S01', 'S02', 'S03', 'S04', 'S05') AND e.note_found = 0 THEN 'no_note'
                          WHEN n.date_text IS NULL THEN 'no_date'
                          WHEN d.clinical_date IS NULL THEN 'unparseable_date'
                          WHEN c.day_count = 0 THEN 'no_appointment'
                          WHEN c.day_count = 1 THEN 'same_day'
                          WHEN c.location_count = 1 THEN 'same_day_location'
                          ELSE 'ambiguous' END AS outcome) x;
GO

BEGIN TRANSACTION;
DELETE FROM stage.appt_clinical_link;
INSERT stage.appt_clinical_link (appointments_id, segment, src_record_id, link_rule)
SELECT appointments_id, segment, LTRIM(RTRIM(src_record_id)), outcome
  FROM #classified
 WHERE outcome IN ('same_day', 'same_day_location');
COMMIT TRANSACTION;
GO

-- counts per segment (rows = linked + ambiguous + no appointment + no note + no date + unparseable date + no record id)
SELECT s.segment,
       COUNT(c.segment) AS rows_in,
       SUM(CASE WHEN c.outcome = 'same_day' THEN 1 ELSE 0 END) AS linked_same_day,
       SUM(CASE WHEN c.outcome = 'same_day_location' THEN 1 ELSE 0 END) AS linked_same_day_location,
       SUM(CASE WHEN c.outcome = 'ambiguous' THEN 1 ELSE 0 END) AS ambiguous,
       SUM(CASE WHEN c.outcome = 'no_appointment' THEN 1 ELSE 0 END) AS no_appointment,
       SUM(CASE WHEN c.outcome = 'no_note' THEN 1 ELSE 0 END) AS no_note,
       SUM(CASE WHEN c.outcome = 'no_date' THEN 1 ELSE 0 END) AS no_date,
       SUM(CASE WHEN c.outcome = 'unparseable_date' THEN 1 ELSE 0 END) AS unparseable_date,
       SUM(CASE WHEN c.outcome = 'no_record_id' THEN 1 ELSE 0 END) AS no_record_id
  FROM (VALUES ('S01'), ('S02'), ('S03'), ('S04'), ('S05'), ('S06'), ('S07'), ('S08'), ('S09')) s (segment)
  LEFT JOIN #classified c ON c.segment = s.segment
 GROUP BY s.segment
 ORDER BY s.segment;
