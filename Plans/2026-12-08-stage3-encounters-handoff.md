# Oregon Neurology (ONA) - Stage 3 handoff: encounter-level data (2026-12-08)

> **Superseded for current state (12/18):** read `Jobs\Oregano\Plans\2026-12-16-HANDOFF-Stages-1-2-3.md` first. This file
> keeps the 12/08 background; where they differ, the 12/16 handoff wins.

Purpose: give a new session everything needed to start Stage 3 without re-reading the Stage 1 / 2 history. Stage 2 work
continues in the main session; do not change Stage 2 code paths or deliverables from the Stage 3 session.

## 1. What Stage 3 is

SLH migrates every client to athenaOne in three stages:

| Stage | Scope | Route | ONA status (12/08) |
|---|---|---|---|
| 1 - PM | patients, insurance, future appointments | PM database -> athena spec files (ETL `etl/`) | Done 12/02 (Run 18) |
| 2 - spec-file clinical | everything athena's import specs accept: Problems, Medication, Allergies, Immunization, Vitals, Surgicalhistory, Notesfield, Document, Clientrecordnumber | sync agent `extract_ehr` / `extract_documents` over SQS -> S3 -> our builders -> athena Preview | In client validation (100 / 20 test patients) |
| **3 - encounters** | **encounter-level data athena has no import file for**: reason for visit, HPI, review of systems, physical exam, assessment / diagnosis, plan, in-visit vitals | **v3-agent RPA** (`sdc-v3-agent`, Python + Playwright): per patient, open / create the appointment in athenaOne and enter the data (`athena_update_patient_information` workflow) | **Not started** |

Stage 3 is patient- and encounter-oriented (one RPA run per patient, encounters in date order), unlike Stage 2 (bulk files).

## 2. Facts already established (do not re-derive)

Source: athenaFlow (Centricity-style Oracle schema `ML.*`) - read-only, only via the sync agent on the client box
(ONA0067), never directly. PM (athenaPractice, SQL Server) is the master for patient identity.

- **Encounter key = the signed EHR note (ML.DOCUMENT.SDID).** Every clinical row (PROBLEM, MEDICATE, ALLERGY,
  IMMUNIZATION, FAMILYHEALTHHISTORY, OBS) points to the note it was entered in (`src_entered_in_document`); only 28 of
  6.57 M rows have no note (probe E1/E2, 11/27). Detail: `Oregano/Plans/2026-11-26-encounter-definition-proposal.md`.
- Office Visit notes hold most clinical entry: problems 77.6%, medications 69.0%, allergies 69.6%, immunizations 74.4%,
  family history 92.3%, vitals 89.4%.
- **887,885 Office Visit notes** in athenaFlow on our patients (all organizations - see owner rule below).
- **Link to the PM visit:** `DOCUMENT.VISITID` is blank on 95.4% of 9.98 M signed notes; only 82,780 Office Visit notes
  (9%) carry a 6-digit id in PM-ticket shape. So link = VISITID when it is 6 digits, else same patient + same date
  (+ provider) as a PM visit. Never attach a non-visit note (lists update, phone note) to a nearby visit.
- "Preload" notes = go-live data load, dated the load day -> use the row's own date.
- Rows inside "Filed in Error" notes (71): leave out. "Replaced Document" (16): keep.
- **Note text** lives in `ML.DOCDATA` (2,000-char chunks; 'text/rtf' label but 27% plain text). Query
  `sql/oregon_migration_queries/3_ehr_extract/EHR_S10_document_text_and_audit_trail.sql` reads one note + its addenda,
  RTF -> text. ROS / PE / HPI in this EHR are mostly **inside the note text** (form output), not structured rows - this
  must be confirmed on real notes first (see 5.1).
- **PM encounters** (Run 18 `Exports/Run18/encounter_history.csv`, PM backup 11/15): 395,501 encounters 2003-2027;
  last 5 years (12/04/2021-11/24/2026) 104,878 encounters on 22,464 patients (2021: 25,553, 2022: 22,253, 2023: 21,796,
  2024: 19,355, 2025: 21,555, 2026 to 11/24: 18,427).
- **Owner rule (client-confirmed):** a document / note is ONA's only if owned OR signed by a user on ONA's list
  (`etl/ref/oregano/ona_user_pvids.csv`). athenaFlow is shared with other practices. In the 100 test patients 15.8% of
  documents pass. Apply the same rule to encounters.
- Client decision 12/02: **no years-back logic in any stage** ("everything migrates"). Stage 3 volume makes this the
  first thing to revisit (section 6).
- athena import files have **no encounter column** - which is why this is RPA, not files.

## 3. Target: the v3-agent athena update workflow

Repo: `C:\Users\lovin\Akhil\Projects\sdc-v3-agent` (own CLAUDE.md / agent conventions; `smartlinkhealth-bot` agent type
knows it).

- Workflow `src/ehr/athena/workflows/athena_update_patient_information.py` (`UpdatePatientInformationWorkflow`):
  athena login (TOTP MFA) -> patient page -> identity guard (banner / MRN / demographics, legal names) -> per encounter
  (`filtered_encounters`, sorted by `encounterDate`; optional `migrationDOS`) -> `update_patient_encounters` /
  `update_encounter_info` -> data log + status (`SlRpaAgentPracticePatientDataStatus`, MANUAL_CHECK on doubt).
- Sections and toggles: `src/ehr/athena/utils/migration/section_config.py` - `sectionConfig` in the job config:
  ReasonForVisit, HPI, ReviewOfSystem, PhysicalExam (template insertion: whole text / elements), Intake (sub-sections),
  Diagnosis, plus SendForReview / EncounterSignOff / CloseEncounter / CleanupEncounters.
- Source-EHR payloads are normalised by a **transformer per source EHR**
  (`utils/migration/payload_processor/payload_transformer.py`, `TransformerFactory`: `ecw`, `intergy`). The eCW one
  (`ecw_payload_transformer.py`) shows the target shape: `encounters[]` with `date`, `provider`, `reason_for_visit`,
  `history_of_present_illness`, `review_of_systems`, `physical_findings`, `assessment`, `plan`, `vitals` (blood_pressure,
  heart_rate, temperature, height, weight, bmi), `social_history`, `past_medical_history`, plus `patient_info`.
  **Stage 3 needs a new `athenaflow` transformer** (Strategy, registered in the factory) - no change to the workflow.
- Provider / department / appointment type come from job-config maps (`providerMap`, `renderingProviderMap`,
  `providerDefaultsByDepartment`, `appointmentTypeMap`, `department`). ONA's athena IDs exist (client workbook
  "36554_Pat - Mapping workbook_v11.29", see memory `client-inputs-20261208`); Stage 1 crosswalk was deliberately NOT
  applied yet (user 12/08) - Stage 3 needs it anyway.

## 4. Recommended approach (to confirm with the user before building)

Pipeline (each step re-runnable, keyed by encounter SDID):

1. **Extract** (sync agent, new command or new S-segment, night window, SQS only): per batch of Stage 1 PM patients ->
   ONA-owned signed Office Visit notes (owner rule) with SDID, clinical date, owner / signer, location, VISITID, and the
   note text (S10 logic) + structured rows by SDID (OBS vitals, assessment problems, meds started). Output PHI to S3
   only, same ledger / fetch / verify pattern as `documents_tool`.
2. **Parse** (our side, pure functions, heavily unit-tested on synthetic text): note text -> sections (Reason for visit,
   HPI, ROS, PE, Assessment, Plan) by the headings the ONA templates use. Unparseable notes -> whole text into one
   section + flagged, never dropped.
3. **Link** each encounter to the PM visit (6-digit VISITID, else patient + date (+ provider)) and to the athena
   appointment the RPA will open / create.
4. **Payload** per patient in the v3 `encounters[]` shape -> the RPA job (Conductor), one patient per run, encounters
   in date order, idempotent (skip encounters already posted - `partial_migration.consolidate_encounters`).
5. **Reconcile**: notes read = posted + manual check + left out (by reason); counts-only report for the client.

Alternative that must be weighed first (cheaper, already half-planned): **visit notes as searchable PDFs through the
Document spec** (category "Encounter Document - Progress Note"; S10 already designed for it; Sam was told "documents
written in athenaFlow as searchable PDFs" are next). Structured RPA entry then only for what the practice truly needs
inside athena encounters (e.g. last N years, or only diagnoses / vitals). Recommendation: **PDF for full history + RPA
for a limited, client-chosen window** - put this to the user / client as the first decision.

## 5. First steps for the new session

1. Read: this file, `Oregano/Plans/2026-11-26-encounter-definition-proposal.md`, memory `migration-stages-framework`,
   `run-through-sqs-only`, `pm-is-master-for-patients`, `client-inputs-20261208`, and the v3 files in section 3.
2. **Probe real note structure (counts / headings only, no text out):** a counts-only report (query pack, Q-series,
   after-hours) of Office Visit notes by ONA owner: per year, how many have RTF vs plain text, and the frequency of
   candidate section headings ("Chief Complaint", "HPI", "Review of Systems", "Physical Exam", "Assessment", "Plan" ...).
   The report guard refuses patient identifiers by design - keep it that way.
3. Draft the Stage 3 HLD/LLD (brainstorming skill first): extract contract, parser rules, link rule, payload mapping
   table (athenaFlow section -> v3 payload key -> athena section), volumes and RPA throughput, failure modes
   (patient not found, appointment missing, template mismatch, partial post), idempotency key.
4. Decision list for the client (goes in the client Excel "Decisions needed", never in the email body).

## 6. Open decisions / risks (state them early)

| # | Item | Why it matters |
|---|---|---|
| 1 | **Volume vs "no years-back".** ~888k Office Visit notes before the owner rule (estimate ~15-20% ONA-owned -> ~130-180k). At a few minutes per encounter, full history by RPA is months of bot time. | Needs a client choice: window for RPA, PDF for the rest |
| 2 | Which sections ONA wants inside athena encounters (RFV, HPI, ROS, PE, Assessment, Plan, vitals, diagnoses) | Drives parser scope and `sectionConfig` |
| 3 | Create appointments for past encounters in athena, or attach to existing? Appointment type / department / provider per encounter | Needs the department / provider crosswalk (client workbook 11/29; SHRB OP unmapped; most providers "Leave blank") and appointment-resource mapping |
| 4 | Sign-off behaviour: leave for review, sign as which provider, close encounter | Legal / compliance - client must decide |
| 5 | Overlap with Stage 2: vitals / problems / meds already loaded by file - do not enter twice | Reconcile by SDID |
| 6 | Non-ONA encounters in the shared EHR | Owner rule applies; never move other practices' notes |
| 7 | Encounters on confidential / restricted charts | Same open question as documents (#14): athena restricted import / access |

## 7. Guardrails (carry over unchanged)

- PHI: minimum necessary; never in logs, test fixtures, screenshots, commits; synthetic data in tests. Patient-level
  files only on ONA0067, S3, `C:\Users\lovin\oregon_work\`, secure share - never Drive or plain email.
- Source databases read-only; only through the sync agent over SQS (user has no SSMS); respect the night window
  (19:00-06:00 Oregon) - never bypass; AWS profile `slh-oregano-agent` only; do not stop the EC2 box.
- The user publishes agent releases / query packs (console "Update agent" button). Every agent release: detailed
  CHANGELOG entry via `--details-file`.
- No commits / pushes unless asked. Confirm destructive or outward-facing actions. No client-sheet edits.
- Client questions need evidence and go in the client Excel; update existing deliverables in place, never delete
  older versions.
- Staff names stay out of the repo (key providers by ID).

## 8. Where things are

| What | Path |
|---|---|
| Sync app repo (agent, tools, queries) | `C:\Users\lovin\Akhil\Jobs\Oregano\Oregon\Client\App` (`oregon_sync/`, `sql/oregon_migration_queries/`) |
| Root ETL copy (Stage 1 runs) | `C:\Users\lovin\Akhil\Jobs\Oregano\etl`, `...\sql` (keep both copies in sync) |
| Agent changelog | `oregon_sync/agent/CHANGELOG.md` (current 2.6.0) |
| Stage 1 output | `Oregano/Exports/Run18` (encounter_history.csv = PM encounters) |
| Stage 2 working data (PHI) | `C:\Users\lovin\oregon_work\stage2\` |
| athena spec files | `C:\Users\lovin\Akhil\Jobs\Nimbus\SpecFiles` |
| v3 RPA agent | `C:\Users\lovin\Akhil\Projects\sdc-v3-agent` |
| Earlier plans | `Oregano/Plans/` (execution plan 11/26, encounter proposal 11/26, handoff 11/27) |
