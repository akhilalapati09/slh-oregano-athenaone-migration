# Stage 3 - sample encounter (SYNTHETIC) - athenaFlow Office Visit -> athena update flow (2026-12-08)

**Synthetic data only.** Patient, MRN, dates, provider and department are invented. The section texts are built from the
most common generic values in Q30B (each used by thousands of ONA patients, none identifying). A real sample comes only
from a patient-level extract on ONA0067 / S3 and is reviewed there - never in the repo, email or chat.

Decisions applied (user 12/08): no vitals; ROS and PE go in as whole text (no parsing).

## 1. The encounter as the RPA will enter it

| athena section | Text entered | athenaFlow source |
|---|---|---|
| Appointment | 03/14/2025 09:30, **Follow-up**, provider SAMPLE PROVIDER, department ONA NEURO | Note clinical date; note owner (else signer) -> `providerMap`; `VISIT TYPE` term -> `appointmentTypeMap`; location of care -> department crosswalk |
| Reason for visit | Follow up visit in office for migraines | `NEURO CC` term |
| HPI | Patient returns for follow-up of migraine without aura. Reports 3-4 headaches per month since the last visit, down from 8-10; each lasts 4-6 hours with photophobia and nausea, relieved by the abortive medication. No new neurological symptoms. | `NEURO HPI` + `NEUROHPI1` + `NEUROHPI2` joined in order (one term holds max 2,000 chars) |
| Review of systems (free text) | General: Denies loss of appetite, trouble sleeping, unintentional weight loss, night sweats. / Eyes: Complains of light sensitivity; Denies change in vision, loss of vision, double vision, eye pain. / Neuro: Complains of headaches; Denies numbness/tingling, loss of coordination, loss of balance/falls. | The 14 `ROS*` terms joined, one line per system. **None for 2022-2024 notes** -> section left empty (Not applicable) |
| Physical exam (free text) | Speech: Speech is fluent and coherent without dysarthria or aphasia. / Cranial nerves: II: Visual fields appear full; PERRL; fundi show sharp disc margins. / Motor: Normal and symmetrical x 4 extremities. / Reflexes: DTRs are 2+ and symmetrical at Bi/Triceps, Knee, and Ankle. / Gait: Heel-toe and tandem gait are normal. | Exam subsection terms (`SPEECH`, `CRAN NERVE`, `STRENGT TONE`, `REFLEX EXAM`, `GAIT` ...) joined; when absent, the exam section of the note text |
| Assessment & plan / diagnosis | Migraine without aura, not intractable, without status migrainosus (G43.009) - improving on current treatment; continue; follow up in 3 months. | Diagnoses: `ML.PROBLEM` rows entered in this note (ICD-10, S01 logic); text: Assessment / Impression section of the note text + `PI NEURO` |
| Vitals | - (not migrated in Stage 3) | - |

Encounter key (idempotency, trace): athenaFlow note `SDID`. Link to the PM visit: same patient + date (+ provider) -
ONA notes carry no PM ticket number.

## 2. The payload (one encounter of the extract datalog `pay_load_map.encounters[]`)

```json
{
  "encounterId": "SYN-0000000001",
  "encounterDate": "03/14/2025",
  "encounterTime": "09:30",
  "encounterNotes": {
    "patient_info": {"id": "SYN-MRN-0001", "name": "TEST, SYNTHETIC", "dob": "01/01/1980", "sex": "female"},
    "encounter_details": {
      "date": "03/14/2025 09:30",
      "provider": "SAMPLE PROVIDER",
      "type": "Follow-up",
      "department": "ONA NEURO"
    },
    "reason_for_visit": {
      "raw": "Follow up visit in office for migraines",
      "parsed": "Follow up visit in office for migraines"
    },
    "history_of_present_illness": {
      "raw": "Patient returns for follow-up of migraine without aura. Reports 3-4 headaches per month ...",
      "parsed": {"summary": "Patient returns for follow-up of migraine without aura. Reports 3-4 headaches per month ..."}
    },
    "review_of_systems": {
      "raw": "General: Denies loss of appetite, trouble sleeping, ...\nEyes: Complains of light sensitivity; ...\nNeuro: ...",
      "parsed": {"free text": "General: Denies loss of appetite, trouble sleeping, ...\nEyes: ...\nNeuro: ..."}
    },
    "physical_findings": {
      "raw": "Speech: Speech is fluent and coherent ...\nCranial nerves: II: ...\nMotor: ...\nReflexes: ...\nGait: ...",
      "parsed": {"free text": "Speech: Speech is fluent and coherent ...\nCranial nerves: ...\nGait: ..."}
    },
    "assessment": {
      "raw": "Migraine without aura, not intractable, without status migrainosus (G43.009) - improving; continue; f/u 3 months.",
      "parsed": ["Migraine without aura, not intractable, without status migrainosus (G43.009)"]
    },
    "plan": {
      "raw": "Continue current treatment. Headache diary. Follow up in 3 months.",
      "parsed": {"raw": "Continue current treatment. Headache diary. Follow up in 3 months."}
    }
  }
}
```

Job config this sample assumes:

```json
{
  "payloadDiagnosisKey": "assessment",
  "sectionConfig": {
    "ReviewOfSystem": {"enabled": true, "templateInsertion": {"wholeText": true, "elements": false}},
    "PhysicalExam":   {"enabled": true, "templateInsertion": {"wholeText": true, "elements": false}},
    "Intake":         {"enabled": false}
  },
  "appointmentTypeMap": {"Follow-up": "<athena appointment type>", "New Patient": "<athena appointment type>"},
  "providerMap": {"SAMPLE PROVIDER": "<athena provider>"}
}
```

## 3. Rules the sample shows
- `encounter_details.date` must be `"MM/DD/YYYY HH:MM"` - the flow splits it on the space (`ehr_util.get_appointment_details`).
- ROS / PE: `parsed` must be non-empty (`{"free text": raw}`) or `BaseProcessor.process()` marks the section Not
  applicable; an encounter with no ROS (2022-2024) sends `parsed` empty on purpose.
- Diagnoses are read from `assessment.parsed` as `"Description (ICD10)"` lines (`diagnosis.py` patterns) when
  `payloadDiagnosisKey` = `assessment`.
- Intake (vitals, PMH / social / family history) off: vitals are out of Stage 3, history lists are loaded by Stage 2 files.
- Open before the pilot: attaching ONA's athena ROS / PE templates must not add default "normal" findings beside the text.
