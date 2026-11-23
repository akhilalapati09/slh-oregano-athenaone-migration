# Oregano - PM extract (Demographics, Insurance, Future Appointments)

## Source schema
| Item | Value |
|---|---|
| Database | **PM database - SQL Server** (athenaPractice 25.0, formerly Centricity Practice Solution / CPS) |
| Schema | `dbo` |
| Data dictionary used | `athenaPractice25.0_DataDictonary.zip` (in the Oregano folder) |
| Not used | `athenaFlow 25.0` dictionary - that is the **EHR (Oracle, `ML` schema)**; scripts in `sql/` root target it |
| Target | athenaOne import specs in `Nimbus\SpecFiles`: Demographicsmatch, Patientinsurance, Appointment |

Joins were taken from the dictionary's column descriptions and confirmed against the vendor's own views
(`uvPatientInsurance`, `vPatientAppointments`, `vPatientInsurance`).

## Files (run in order, in SSMS against the PM database, read-only login)
| File | Output | Rows | Source tables |
|---|---|---|---|
| `PM_E00_profile.sql` | lookup values + counts, **no PHI** | - | all below |
| `PM_E01_demographicsmatch.sql` | `demographicsmatch.csv` (91 cols) | 1 per patient (obsolete excluded) | PatientProfile, MedLists, Language, PatientRace, DoctorFacility, Employer, Guarantor, PatientRelationship, PatientContacts |
| `PM_E02_patientinsurance.sql` | `patientinsurance.csv` (50 cols) | 1 per active policy per type | PatientInsurance, InsuranceCarriers, PatientProfile, Guarantor, MedLists |
| `PM_E03_appointments_future.sql` | `appointments.csv` (30 cols) | 1 per future, non-canceled appt | Appointments, PatientProfile, DoctorFacility, ApptType |

Extracts always return the full set (no test limit). In the monitor app the row cap limits only what is shown on screen; 'Run as extract' writes every row.

**Column-by-column mapping, transformations and open items: [PM_MAPPING.md](PM_MAPPING.md).**

## Key relationships
```
PatientProfile.PatientProfileId  <- PatientInsurance.PatientProfileId -> InsuranceCarriers.InsuranceCarriersId
PatientProfile.PatientProfileId  <- Appointments.OwnerId   (only when Appointments.ApptKind = 1)
PatientProfile.GuarantorId       -> Guarantor.GuarantorId
PatientProfile.*MId columns      -> MedLists.MedListsId   (status, marital, race, ethnicity, relationship, ...)
PatientProfile.FacilityId / DoctorId / PrimaryCareDoctorId -> DoctorFacility.DoctorFacilityId
Appointments.FacilityId (department) / DoctorId, ResourceId (provider) -> DoctorFacility.DoctorFacilityId
Appointments.ApptTypeId          -> ApptType.ApptTypeId
PatientRelationship (Type = 5, IsGuardian / IsEmergencyContact = 'Y').RelatedPartyId -> PatientContacts.PatientContactsId
```

## Patient match key (same in all 3 files)
`Record Number Category = @RecordCategory` (placeholder `'MRN'` - replace with the athena category name/ID) and
`Client Record Number = PatientProfile.PatientId`. Plus name, DOB, sex, SSN, address, phones on every file.

## Assumptions to verify (PM_E00_profile.sql answers each)
1. `PatientInsurance.OrderForClaims` 1 = Primary, 2 = Secondary (dictionary gives no description). Tertiary excluded.
2. `PatientRelationship.RelatedPartyId` points to `PatientContacts` for Type 5 (P5 shows match rate).
3. Coded values (marital, relationship, consents, contact preference) map by description text - check P2 output.
4. Department / Provider / Appointment Type / Referral Source / Race / Language are emitted as **PM names** -
   athena needs its own names or IDs -> crosswalk from P6 / P2.
5. athena Insurance Package ID left blank -> crosswalk from P7 against the spec's 'athena Insurance Package' sheet.

## Guardrails
- `READ UNCOMMITTED` so long extracts never block live PM users (trade-off: a row being edited mid-run may be read
  in-flight; acceptable for a migration extract, re-run deltas before go-live).
- Output CSVs contain PHI (incl. SSN). Keep them on the client server; transfer only via the client-approved channel.
