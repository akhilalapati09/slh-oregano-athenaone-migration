/* 30_xform_patient - PROCESSING for Demographicsmatch. One row per PM patient (included or not).
   For every field a rule changes: <field>_src = value as in PM, <field> = value sent to athena.
   Crosswalk fields: <field> = athena value when mapped, else the PM name (flagged in xform.issue as unmapped). */
DROP TABLE IF EXISTS xform.patient;

-- Pre-stage the one-to-many lookups once (set-based), instead of a lookup per patient: much faster on 100k patients.
DROP TABLE IF EXISTS #race, #eth, #contact;
SELECT patient_profile_id, MAX(CASE WHEN seq = 1 THEN race_desc END) AS r1, MAX(CASE WHEN seq = 2 THEN race_desc END) AS r2,
       MAX(CASE WHEN seq = 3 THEN race_desc END) AS r3
  INTO #race FROM src.patient_race WHERE seq <= 3 GROUP BY patient_profile_id;
CREATE CLUSTERED INDEX cx ON #race (patient_profile_id);
SELECT patient_profile_id, ethnicity_desc AS e1 INTO #eth FROM src.patient_ethnicity WHERE seq = 1;
CREATE CLUSTERED INDEX cx ON #eth (patient_profile_id);
-- contacts (P8/P9 live PM 12/11): PM never sets the guardian / emergency flags; Type 5 rows are the personal contacts.
-- Guardian: flagged, labelled Guardian, or a Parent / Mother / Father of a minor (under 18 on 11/30/2026).
-- Emergency contact: the first named contact (a 'Y' flag first), not the patient themself; an 'N' flag is skipped.
SELECT c.*, ROW_NUMBER() OVER (PARTITION BY c.patient_profile_id, c.role
                               ORDER BY c.flagged DESC, c.list_order, c.relationship_id DESC) AS rn
  INTO #contact
  FROM (SELECT pc.*, 'guardian' AS role, CASE WHEN pc.is_guardian = 'Y' THEN 1 ELSE 0 END AS flagged
          FROM src.patient_contact pc
          JOIN src.patient sp ON sp.patient_profile_id = pc.patient_profile_id
         WHERE (pc.is_guardian = 'Y' OR pc.relationship_desc LIKE '%Guardian%'
                OR (sp.birthdate > DATEADD(year, -18, '2026-11-30')
                    AND (pc.relationship_desc LIKE '%Parent%' OR pc.relationship_desc LIKE '%Mother%'
                         OR pc.relationship_desc LIKE '%Father%')))
           AND ISNULL(pc.is_guardian, '') <> 'N'
        UNION ALL
        SELECT pc.*, 'emergency', CASE WHEN pc.is_emergency_contact = 'Y' THEN 1 ELSE 0 END
          FROM src.patient_contact pc
         WHERE ISNULL(pc.is_emergency_contact, '') <> 'N' AND ISNULL(pc.relationship_desc, '') <> 'Patient'
           AND NULLIF(LTRIM(RTRIM(CONCAT(pc.first_name, pc.last_name))), '') IS NOT NULL) c;
DELETE #contact WHERE rn > 1;
CREATE CLUSTERED INDEX cx ON #contact (patient_profile_id, role);

SELECT
  p.patient_profile_id,
  CAST(CASE WHEN inc.reason IS NULL THEN 1 ELSE 0 END AS bit) AS include_flag, inc.reason AS exclude_reason,
  -- identity
  xform.fn_text(p.last_name, 60) AS last_name, xform.fn_text(p.first_name, 35) AS first_name,
  xform.fn_text(p.middle_name, 25) AS middle_name, xform.fn_text(p.suffix, 10) AS name_suffix,
  xform.fn_text(p.previous_last_name, 60) AS previous_last_name, xform.fn_text(p.previous_first_name, 60) AS previous_first_name,
  p.sex AS legal_sex_src, xform.fn_sex(p.sex) AS legal_sex,
  xform.fn_mdy(p.birthdate) AS dob,
  p.ssn AS ssn_src, xform.fn_ssn(p.ssn) AS ssn,
  -- address
  xform.fn_text(p.address1, 60) AS address, xform.fn_text(p.address2, 60) AS address_line_2, xform.fn_text(p.city, 30) AS city,
  p.state AS state_src, xform.fn_state(p.state) AS state, p.zip AS zip_src, xform.fn_zip(p.zip) AS zip,
  xform.fn_text(p.country, 50) AS country,
  -- phones, rule A (ONA lead 12/11): athena Mobile = PM home (else cell, else another number); athena Home = PM cell, else
  -- another non-work number; Work stays Work
  CASE WHEN ph.home IS NOT NULL THEN COALESCE(ph.mobile_src, ph.other_src) WHEN ph.mobile IS NOT NULL THEN ph.other_src END
    AS home_phone_src,
  CASE WHEN ph.home IS NOT NULL THEN COALESCE(ph.mobile, ph.other) WHEN ph.mobile IS NOT NULL THEN ph.other END AS home_phone,
  ph.work_src AS work_phone_src, ph.work AS work_phone,
  COALESCE(ph.home_src, ph.mobile_src, ph.other_src) AS mobile_phone_src,
  COALESCE(ph.home, ph.mobile, ph.other) AS mobile_phone,
  -- coded values (PM description -> athena valid value)
  p.contact_by_desc AS contact_preference_src,
  CASE WHEN p.contact_by_desc LIKE '%Portal%' THEN 'Portal'
       -- preference follows the number (rule A, user 12/11): PM home number is in athena Mobile; the cell is in Home when
       -- the patient also has a home number
       WHEN p.contact_by_desc LIKE '%Cell%' OR p.contact_by_desc LIKE '%Mobile%'
         THEN CASE WHEN ph.home IS NOT NULL AND ph.mobile IS NOT NULL THEN 'Home Phone' ELSE 'Mobile Phone' END
       WHEN p.contact_by_desc LIKE '%Work%' THEN 'Work Phone'
       WHEN p.contact_by_desc LIKE '%Home%' OR p.contact_by_desc = 'Phone' THEN 'Mobile Phone'
       WHEN p.contact_by_desc LIKE '%Mail%' AND p.contact_by_desc NOT LIKE '%E%mail%' THEN 'Mail' END AS contact_preference,
  p.sexual_orientation_desc AS sexual_orientation_src,
  CASE WHEN p.sexual_orientation_desc IN ('Something else, please describe', 'Bisexual', 'Lesbian, gay or homosexual',
                                          'Choose not to disclose', 'Straight or heterosexual', 'Don''t know')
       THEN p.sexual_orientation_desc END AS sexual_orientation,
  p.gender_identity_desc AS gender_identity_src,
  CASE WHEN p.gender_identity_desc IN ('Identifies as Male', 'Identifies as Female', 'Transgender Male/Female-to-Male (FTM)',
                                       'Transgender Female/Male-to-Female (MTF)', 'Non-binary gender identity',
                                       'Gender non-conforming (neither exclusively male nor female)',
                                       'Additional gender category / other, please specify', 'Choose not to disclose', 'Unknown')
       THEN p.gender_identity_desc END AS gender_identity,
  -- ONA lead 12/09: Centricity copies the first name into Nickname -> athena showed 'First (First) Last';
  -- a preferred name equal to the first name (ignoring case / spaces) is left blank.
  CASE WHEN UPPER(LTRIM(RTRIM(p.nickname))) = UPPER(LTRIM(RTRIM(p.first_name))) THEN NULL
       ELSE xform.fn_text(p.nickname, 35) END AS first_name_used,
  p.pronoun_desc AS preferred_pronouns_src,
  CASE WHEN p.pronoun_desc LIKE 'he/him%' THEN 'he/him' WHEN p.pronoun_desc LIKE 'she/her%' THEN 'she/her'
       WHEN p.pronoun_desc LIKE 'they/them%' THEN 'they/them' END AS preferred_pronouns,
  -- crosswalk fields
  p.facility_name AS primary_department_src,
  COALESCE(xd.athena_value, p.facility_name) AS primary_department,
  CAST(CASE WHEN p.facility_name IS NULL OR xd.athena_value IS NOT NULL THEN 1 ELSE 0 END AS bit) AS primary_department_mapped,
  xform.fn_mdy(p.created) AS registration_date,
  p.usual_provider_name AS usual_provider_src,
  COALESCE(xp.athena_value, p.usual_provider_name) AS usual_provider,
  CAST(CASE WHEN p.usual_provider_name IS NULL OR xp.athena_value IS NOT NULL THEN 1 ELSE 0 END AS bit) AS usual_provider_mapped,
  -- no PM value: Race / Ethnicity 1 / Primary Language -> 'Patient Declined', Marital Status -> 'U' (athena UNKNOWN)
  COALESCE(rc.r1, p.race_desc) AS race_src,
  COALESCE(xr1.athena_value, NULLIF(LTRIM(RTRIM(COALESCE(rc.r1, p.race_desc))), ''), 'Patient Declined') AS race,
  rc.r2 AS race2_src, COALESCE(xr2.athena_value, rc.r2) AS race2,
  rc.r3 AS race3_src, COALESCE(xr3.athena_value, rc.r3) AS race3,
  COALESCE(et.e1, p.ethnicity_desc) AS ethnicity_1_src,
  COALESCE(xe.athena_value, NULLIF(LTRIM(RTRIM(COALESCE(et.e1, p.ethnicity_desc))), ''), 'Patient Declined') AS ethnicity_1,
  COALESCE(p.language_desc, p.pref_language_desc) AS primary_language_src,
  COALESCE(xl.athena_value, NULLIF(LTRIM(RTRIM(COALESCE(p.language_desc, p.pref_language_desc))), ''),
           'Patient Declined') AS primary_language,
  p.marital_desc AS marital_status_src,
  CASE WHEN p.marital_desc LIKE 'Div%' THEN 'D' WHEN p.marital_desc LIKE 'Mar%' THEN 'M' WHEN p.marital_desc LIKE 'Sing%' THEN 'S'
       WHEN p.marital_desc LIKE 'Wid%' THEN 'W' WHEN p.marital_desc LIKE 'Sep%' THEN 'X' WHEN p.marital_desc LIKE '%Partner%' THEN 'P'
       WHEN p.marital_desc LIKE 'Unk%' THEN 'U' ELSE 'U' END AS marital_status,
  p.referral_source_desc AS referral_source_src,
  COALESCE(xs.athena_value, p.referral_source_desc) AS referral_source,
  COALESCE(p.status_desc, p.pstatus) AS patient_status_src,
  CASE WHEN p.status_desc LIKE 'Act%' THEN 'active'
       WHEN p.status_desc LIKE 'Inact%' OR p.status_desc LIKE 'Deceas%' THEN 'inactive'
       WHEN p.pstatus = 'A' THEN 'active' WHEN p.pstatus IN ('I', 'X') THEN 'inactive' END AS patient_status,
  -- employer
  xform.fn_text(emp.name, 100) AS employer_name, eph.anyphone AS employer_phone,
  xform.fn_text(emp.address1, 50) AS employer_address, xform.fn_text(emp.city, 30) AS employer_city,
  xform.fn_state(emp.state) AS employer_state, xform.fn_zip(emp.zip) AS employer_zip,
  -- guarantor
  p.rel_to_guarantor_desc AS patient_relationship_to_guarantor_src,
  CASE WHEN ISNULL(p.patient_same_as_guarantor, 0) <> 0 THEN 'Self'
       WHEN g.guarantor_id IS NULL THEN NULL
       WHEN p.rel_to_guarantor_desc LIKE 'Self%' THEN 'Self'
       WHEN p.rel_to_guarantor_desc LIKE '%Spouse%' OR p.rel_to_guarantor_desc LIKE '%Husband%' OR p.rel_to_guarantor_desc LIKE '%Wife%' THEN 'Spouse'
       WHEN p.rel_to_guarantor_desc LIKE 'Grandparent%' OR p.rel_to_guarantor_desc LIKE 'Grandmother%'
         OR p.rel_to_guarantor_desc LIKE 'Grandfather%' THEN 'Grandparent'
       WHEN p.rel_to_guarantor_desc LIKE 'Grand%' THEN 'Other'
       WHEN p.rel_to_guarantor_desc LIKE '%Child%' OR p.rel_to_guarantor_desc LIKE 'Son%' OR p.rel_to_guarantor_desc LIKE 'Daughter%' THEN 'Child'
       ELSE 'Other' END AS patient_relationship_to_guarantor,
  xform.fn_text(g.last_name, 60) AS guarantor_last_name, xform.fn_text(g.first_name, 35) AS guarantor_first_name,
  xform.fn_text(g.middle_name, 25) AS guarantor_middle_name, xform.fn_text(g.suffix, 10) AS guarantor_name_suffix,
  xform.fn_mdy(g.birthdate) AS guarantor_dob, g.ssn AS guarantor_ssn_src, xform.fn_ssn(g.ssn) AS guarantor_ssn,
  xform.fn_text(g.address1, 60) AS guarantor_address, xform.fn_text(g.address2, 60) AS guarantor_address_line_2,
  xform.fn_text(g.city, 30) AS guarantor_city, xform.fn_state(g.state) AS guarantor_state, xform.fn_zip(g.zip) AS guarantor_zip,
  COALESCE(gph.home, gph.mobile, gph.anyphone) AS guarantor_phone,
  xform.fn_text(gemp.name, 100) AS guarantor_employer_name,
  -- guardian / emergency contact
  xform.fn_text(gd.last_name, 60) AS guardian_last_name, xform.fn_text(gd.first_name, 35) AS guardian_first_name,
  xform.fn_text(gd.middle_name, 25) AS guardian_middle_name, xform.fn_text(gd.suffix, 10) AS guardian_name_suffix,
  xform.fn_text(CONCAT(ec.first_name, ' ', ec.last_name), 50) AS emergency_contact_name,
  ec.relationship_desc AS emergency_contact_relationship_src,
  CASE WHEN ec.contact_id IS NULL THEN NULL
       WHEN ec.relationship_desc LIKE '%Spouse%' OR ec.relationship_desc LIKE '%Husband%' OR ec.relationship_desc LIKE '%Wife%'
         OR ec.relationship_desc LIKE '%Partner%' THEN 'SPOUSE'
       WHEN ec.relationship_desc LIKE '%Guardian%' THEN 'GUARDIAN'
       WHEN ec.relationship_desc LIKE 'Grand%' THEN 'OTHER'
       WHEN ec.relationship_desc LIKE '%Mother%' OR ec.relationship_desc LIKE '%Father%' OR ec.relationship_desc LIKE '%Parent%' THEN 'PARENT'
       WHEN ec.relationship_desc LIKE 'Son%' OR ec.relationship_desc LIKE 'Daughter%' OR ec.relationship_desc LIKE '%Child%' THEN 'CHILD'
       WHEN ec.relationship_desc LIKE '%Brother%' OR ec.relationship_desc LIKE '%Sister%' OR ec.relationship_desc LIKE '%Sibling%' THEN 'SIBLING'
       WHEN ec.relationship_desc LIKE '%Cousin%' THEN 'COUSIN'
       WHEN ec.relationship_desc LIKE '%Friend%' THEN 'FRIEND'
       ELSE 'OTHER' END AS emergency_contact_relationship,
  COALESCE(ecph.home, ecph.work, ecph.anyphone) AS emergency_contact_phone, ecph.mobile AS emergency_contact_mobile_phone,
  -- other
  xform.fn_text(p.email, 50) AS email, xform.fn_notes(p.notes, 4000) AS notes, xform.fn_mdy(p.death_date) AS deceased_date,
  CASE WHEN p.privacy_ack_desc LIKE 'Y%' OR p.privacy_ack_desc LIKE '%Acknowledg%' THEN 'Y' END AS notice_of_privacy_given,
  xform.fn_mdy(p.privacy_ack_date) AS date_notice_of_privacy_given,
  CASE WHEN p.release_info_desc LIKE 'Y%' OR ISNULL(p.release_info, 0) <> 0 THEN 'Y' END AS release_of_billing_information,
  xform.fn_mdy(p.release_info_date) AS effective_date_release_of_billing,
  CASE WHEN p.benefit_assign_desc LIKE 'Y%' THEN 'Y' END AS assignment_of_benefits,
  xform.fn_mdy(p.benefit_assign_date) AS effective_date_assignment_of_benefits,
  '$(RECORD_CATEGORY)' AS record_number_category, p.patient_id AS client_record_number
INTO xform.patient
FROM src.patient p
-- not migrated: obsolete charts, and patients athena would reject anyway (last name, first name and DOB are required)
CROSS APPLY (SELECT CASE WHEN ISNULL(p.status_desc, '') LIKE 'Obsolete%' OR ISNULL(p.pstatus, 'A') = 'O' THEN 'obsolete chart'
                         WHEN xform.fn_text(p.last_name, 60) IS NULL OR xform.fn_text(p.first_name, 35) IS NULL
                           OR xform.fn_mdy(p.birthdate) IS NULL THEN 'missing last name, first name or DOB' END AS reason) inc
LEFT JOIN src.employer  emp  ON emp.employer_id  = p.employer_id
LEFT JOIN src.guarantor g    ON g.guarantor_id   = p.guarantor_id
LEFT JOIN src.employer  gemp ON gemp.employer_id = g.employer_id
LEFT JOIN #race rc    ON rc.patient_profile_id = p.patient_profile_id
LEFT JOIN #eth et     ON et.patient_profile_id = p.patient_profile_id
LEFT JOIN #contact gd ON gd.patient_profile_id = p.patient_profile_id AND gd.role = 'guardian'
LEFT JOIN #contact ec ON ec.patient_profile_id = p.patient_profile_id AND ec.role = 'emergency'
LEFT JOIN ref.crosswalk xd  ON xd.xw  = 'department'      AND xd.pm_value  = LTRIM(RTRIM(p.facility_name))
LEFT JOIN ref.crosswalk xp  ON xp.xw  = 'provider'        AND xp.pm_value  = LTRIM(RTRIM(p.usual_provider_name))
LEFT JOIN ref.crosswalk xr1 ON xr1.xw = 'race'            AND xr1.pm_value = LTRIM(RTRIM(COALESCE(rc.r1, p.race_desc)))
LEFT JOIN ref.crosswalk xr2 ON xr2.xw = 'race'            AND xr2.pm_value = LTRIM(RTRIM(rc.r2))
LEFT JOIN ref.crosswalk xr3 ON xr3.xw = 'race'            AND xr3.pm_value = LTRIM(RTRIM(rc.r3))
LEFT JOIN ref.crosswalk xe  ON xe.xw  = 'ethnicity'       AND xe.pm_value  = LTRIM(RTRIM(COALESCE(et.e1, p.ethnicity_desc)))
LEFT JOIN ref.crosswalk xl  ON xl.xw  = 'language'        AND xl.pm_value  = LTRIM(RTRIM(COALESCE(p.language_desc, p.pref_language_desc)))
LEFT JOIN ref.crosswalk xs  ON xs.xw  = 'referral_source' AND xs.pm_value  = LTRIM(RTRIM(p.referral_source_desc))
OUTER APPLY (  -- first valid number per kind (slot order); 'other' = first untyped / message / second home number
  SELECT MAX(CASE WHEN o.k = 'home' AND o.rk = 1 THEN o.v END) AS home,
         MAX(CASE WHEN o.k = 'home' AND o.rk = 1 THEN o.raw END) AS home_src,
         MAX(CASE WHEN o.k = 'work' AND o.rk = 1 THEN o.v END) AS work,
         MAX(CASE WHEN o.k = 'work' AND o.rk = 1 THEN o.raw END) AS work_src,
         MAX(CASE WHEN o.k = 'mobile' AND o.rk = 1 THEN o.v END) AS mobile,
         MAX(CASE WHEN o.k = 'mobile' AND o.rk = 1 THEN o.raw END) AS mobile_src,
         MAX(CASE WHEN o.oth = 1 AND o.ro = 1 THEN o.v END) AS other,
         MAX(CASE WHEN o.oth = 1 AND o.ro = 1 THEN o.raw END) AS other_src
    FROM (SELECT z.*, ROW_NUMBER() OVER (PARTITION BY z.oth ORDER BY z.n) AS ro
            FROM (SELECT y.*, CASE WHEN y.v IS NOT NULL AND (y.k IS NULL OR (y.k = 'home' AND y.rk > 1)) THEN 1 ELSE 0 END AS oth
                    FROM (SELECT x.n, x.raw, c.k, c.v,
                                 ROW_NUMBER() OVER (PARTITION BY c.k ORDER BY CASE WHEN c.v IS NULL THEN 1 ELSE 0 END, x.n) AS rk
                            FROM (VALUES (1, p.phone1, p.phone1_type), (2, p.phone2, p.phone2_type),
                                         (3, p.phone3, p.phone3_type)) x(n, raw, t)
                           CROSS APPLY (SELECT xform.fn_phone_kind(x.t) AS k, xform.fn_phone(x.raw) AS v) c) y) z) o) ph
OUTER APPLY (SELECT MAX(CASE WHEN k = 'home' THEN v END) AS home, MAX(CASE WHEN k = 'mobile' THEN v END) AS mobile,
                    MAX(CASE WHEN ISNULL(k, '') <> 'fax' THEN v END) AS anyphone
               FROM (VALUES (g.phone1, g.phone1_type), (g.phone2, g.phone2_type), (g.phone3, g.phone3_type)) x(raw, t)
              CROSS APPLY (SELECT xform.fn_phone_kind(x.t) AS k, xform.fn_phone(x.raw) AS v) y) gph
OUTER APPLY (SELECT MAX(CASE WHEN k = 'home' THEN v END) AS home, MAX(CASE WHEN k = 'work' THEN v END) AS work,
                    MAX(CASE WHEN k = 'mobile' THEN v END) AS mobile, MAX(CASE WHEN ISNULL(k, '') <> 'fax' THEN v END) AS anyphone
               FROM (VALUES (ec.phone1, ec.phone1_type), (ec.phone2, ec.phone2_type), (ec.phone3, ec.phone3_type)) x(raw, t)
              CROSS APPLY (SELECT xform.fn_phone_kind(x.t) AS k, xform.fn_phone(x.raw) AS v) y) ecph
OUTER APPLY (SELECT MAX(CASE WHEN ISNULL(k, '') <> 'fax' THEN v END) AS anyphone
               FROM (VALUES (emp.phone1, emp.phone1_type), (emp.phone2, emp.phone2_type)) x(raw, t)
              CROSS APPLY (SELECT xform.fn_phone_kind(x.t) AS k, xform.fn_phone(x.raw) AS v) y) eph;

ALTER TABLE xform.patient ADD CONSTRAINT pk_xform_patient PRIMARY KEY (patient_profile_id);
UPDATE etl.step SET rows_out = (SELECT COUNT(*) FROM xform.patient) WHERE run_id = $(RUN_ID) AND step = '30_xform_patient';
