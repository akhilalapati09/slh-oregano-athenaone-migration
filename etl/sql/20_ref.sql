/* 20_ref - REFERENCE tables. The data comes from etl/ref/<client>/<crosswalk>.csv (one file per crosswalk), reloaded
   by the runner on every run (truncate + insert), so the CSV in git is always the source of truth. */
IF OBJECT_ID('ref.crosswalk') IS NULL
  CREATE TABLE ref.crosswalk (
    xw           varchar(40)    NOT NULL,   -- department | provider | appt_type | carrier_package | race | ethnicity |
                                            -- language | referral_source
    pm_value     nvarchar(400)  NOT NULL,   -- exactly as PM shows it (case-insensitive match, trimmed)
    athena_value nvarchar(400)  NULL,       -- empty = not decided yet (reported as 'unmapped')
    notes        nvarchar(400)  NULL,
    CONSTRAINT pk_ref_crosswalk PRIMARY KEY (xw, pm_value));
GO
-- lookup helper: the athena value for a PM value, or NULL when not mapped
CREATE OR ALTER FUNCTION xform.fn_xw(@xw varchar(40), @pm nvarchar(400)) RETURNS nvarchar(400) AS
BEGIN
  RETURN (SELECT NULLIF(LTRIM(RTRIM(athena_value)), N'') FROM ref.crosswalk
           WHERE xw = @xw AND pm_value = LTRIM(RTRIM(@pm)));
END;
GO
-- EHR MRN crosswalk: PM PatientId -> athenaFlow EHR chart MRN (ML.PERSON.PATIENTID), from the EHR's interface link
-- (ML.EXTID space MIK-NEUROLOGY). Reloaded by step 22 from s3://<shared>/<client>/inbound/ehr_mrn_crosswalk.csv.
-- Holds identifiers (PHI) - never exported except as the Client Record Number in clientrecordnumber.csv.
IF OBJECT_ID('ref.ehr_mrn') IS NULL
BEGIN
  CREATE TABLE ref.ehr_mrn (
    pm_patient_id varchar(20) NOT NULL,   -- PM PatientProfile.PatientId (EXTID.EXTERNALID)
    ehr_mrn       varchar(30) NOT NULL,   -- EHR PERSON.PATIENTID, the number shown on the chart
    ehr_status    char(1)     NULL);      -- EHR PERSON.PSTATUS: A active, I inactive, X deceased, O obsolete (duplicate)
  CREATE INDEX ix_ref_ehr_mrn ON ref.ehr_mrn (pm_patient_id);
END;
GO
