# Oregon sync agent - versions

Semantic versions MAJOR.MINOR.PATCH: feature addition -> MAJOR, minor enhancement -> MINOR, bug fix -> PATCH.
`py -m oregon_sync.tools.agent_release_tool build --bump {feature,enhancement,fix} --note "one line"
[--details-file notes.md]` writes `version.py` and adds the entry here. **Newest first.** Each entry: one-line summary, then
Added / Changed / Fixed / Removed, ETL builder (our side - not in the agent bundle, takes effect on the next build), Deploy,
Verified. Releases live in `s3://<bucket>/migration/Oregon/query-packs/agent-releases/<version>/`.

## 3.12.2 - 2026-12-31 - fix
XML-note PDFs: Document Details (the CDA header) printed + completeness check (no character lost, else no PDF)

### Added
- XML-note PDFs end with **Document Details**: every CDA header block in document order - the patient as the document sent
  it, author, custodian, information recipients, participants, service event and performers, the encounter (type, time,
  location, participants), authenticators - as bold block labels and `Field: value` lines (names, organizations,
  addresses, phones / email, times and periods, coded values' display names, any other text). Section-level author /
  subject / informant print after their section's text. Coded entries (`<entry>`) stay out: the machine-coded copy of the
  narrative, as in any CDA viewer. (User 12/31: header details were the only text not printed.)
- **Completeness check** in `cda_rtf` (user 12/31: not a single character may be lost): after building, every text node
  of the document outside the coded entries is looked up, in order, in the text rtf_reader reads back from the RTF; one
  missing -> `pdf_status failed / XML_TEXT_INCOMPLETE`, no PDF (the stored XML still moves). New reason code
  `XML_TEXT_INCOMPLETE` in `common/protocol.py`.

### Deploy
- `agent_release_tool publish --version 3.12.2` then `update --version 3.12.2` (`--profile slh-oregano-agent`). No new
  package.

### Verified
- oregon_sync suite 2791 passed; 30 cda_text tests. Character-level audit (independent of cda_text) on 8 real XML samples:
  body 0 missing / 0 extra / same order, header 0 missing / in order, RTF -> PDF text 0 missing.

## 3.12.1 - 2026-12-31 - fix
XML-note PDFs print real tables (bordered, columns sized to their text) instead of pipe-joined lines

### Fixed
- XML-note PDFs (3.12.0) printed every table row as one `cell | cell | cell` line in Courier New, wrapped across the page:
  the columns could not be read (user review 12/31). `cda_text.cda_rtf` now writes the CDA as RTF and the PDF goes
  through the same RTF reader and layout as a typed note:
  - tables are real bordered tables: header row bold and shaded, text wrapping inside each cell, line breaks kept inside
    the cell, a short row (colspan) spanning to the last column;
  - each column is at least as wide as its longest word (a date or code never breaks) and the rest of the 6.5 inch width
    is shared by how much text each column holds;
  - document title and section titles in bold Arial, text in Arial 10 pt (tables 9 pt), list items as bullets, Bold /
    Italics / Underline style codes kept; RTF special and non-ASCII characters escaped.
- `cda_text()` (plain text) is replaced by `cda_rtf()`; the handler passes the RTF to `page_of`, which already routes RTF.

### Deploy
- `agent_release_tool publish --version 3.12.1` then `update --version 3.12.1` (`--profile slh-oregano-agent`). No new
  package.

### Verified
- oregon_sync suite 2784 passed. 24 cda_text tests (tables read back with rtf_reader, column widths measured with the
  PDF's own Arial metrics). Synthetic Problems / Medications tables reviewed as images. 8 real XML samples render 1-44
  pages, no unknown characters.

## 3.12.0 - 2026-12-31 - enhancement
XML notes get their encounter PDF (athena takes no XML): HL7 CDA read with the standard library

### Added
- `agent/cda_text.py`: an HL7 CDA document (the XML notes held in `ML.DOCDATA2` - results, reports, outside records;
  6,267 moving documents, Q39/Q40) as readable text: title, date, author, then each section (nested too) with its
  narrative - paragraphs and line breaks as lines, list items as `- item`, table rows as `cell | cell` (caption and
  header row first). The patient block of the CDA header is left out (the PDF header prints the patient from the EHR).
  Standard library only - nothing new to install on the client machine. A DOCTYPE / ENTITY declaration is refused before
  parsing, so entity expansion can never run.
- Reason codes `XML_UNREADABLE` (XML that is not a readable CDA document) and `NON_XML_BODY` (a CDA holding a non-XML
  body) in `common/protocol.py`.

### Changed
- `extract_note_text` with `pdf=true`: a note whose content is in `ML.DOCDATA2` now gets its encounter PDF like a typed
  note (`<patient>/<SDID>_encounter.pdf`, same athenaFlow print header): an XML note through `cda_text`, plain text as it
  is. Before, it got `pdf_status not_built / NOTE_DOCDATA2`. XML that is not a readable CDA -> `pdf_status failed` with
  the reason; the stored copy (`<SDID>_note.xml`) still moves. athena takes no XML (athena via Sam 12/30, decision #43),
  user OK 12/31.

### ETL builder (our side - not in the agent bundle)
- `athena_documents.note_row`: an XML note is delivered as its PDF (was: the XML as stored); an XML note of an older run
  without a PDF is excluded `NOTE_PDF_NOT_BUILT`.
- `athena_documents`: PM-held `.msg` / `.html` / `.htm` files are excluded `ONA_NOT_NEEDED_PM_FILE` (#39, Connie 12/30);
  never in the may-error files.
- `documents_tool`: athena loads use `--identity-name Smartlink` (athena 12/30, Option B: read-only key in athena's vault;
  policy `aws/athena-import-read-policy.json`).
- Query pack 20261231.2: L6 (the #38 examples checked for content in signed addenda) and Q44 (empty-note recount).

### Deploy
- `agent_release_tool publish --version 3.12.0` then `update --version 3.12.0` (with `--profile slh-oregano-agent`).
  No new package.

### Verified
- oregon_sync suite: all passed. 8 real XML notes (12/29 sample, 16 KB - 1.5 MB) read and rendered on the workstation:
  1-25 pages each, no unknown characters, all under athena's 175-page limit.

## 3.11.0 - 2026-12-30 - enhancement
extract_note_text all-notes mode: the agent finds every moving typed note of a patient batch (full typed-notes pull)

### Added
- **`extract_note_text` all-notes mode** (`all_notes: true`, the full typed-notes pull, user 12/30). Instead of a list of
  at most 200 document ids, the agent takes a patient batch and reads every document of those patients that moves
  (EHR_S09 `include_flag` Y: signed, a migrated document type, owned / signed by a practice user or carrying an ONA
  addendum). About 1.88M ONA documents hold typed text or XML and no file; before, they could only be moved by hand-made
  200-id lists (~9,400 batches). Each note is moved as stored (rtf / txt / xml) exactly as in the id mode, with its
  encounter PDF when `pdf` is set.
- A document with no note text at all in this mode (its content is its attached files, which `extract_documents`
  moves) is written as a line `excluded` / `NOTE_EMPTY` and counted under `excluded`, with **no item** - so a batch is
  not flooded with items for every file-only document. In the id mode it is still `rejected` / `NOTE_EMPTY`.

### Changed
- `extract_note_text` needs exactly one of `document_ids` and `all_notes` (both or neither -> `BAD_PARAMS`).

### ETL builder (our side)
- `documents_tool plan --all-notes` (with `--ids-file` / `--crn`, `--batch-size`, `--limit`, optional `--pdf`):
  a note text run with no document list; every batch carries `all_notes: true`. `clinical_extract_tool.plan` refuses
  all notes with a document list or on another run kind.

### Deploy
- Publish, then `agent_release_tool update --version 3.11.0`. Older agents refuse `all_notes` (`BAD_PARAMS`): update
  before planning an all-notes run.

### Verification
- New tests: 3 agent (every moving document read and nothing else; a file-only document is an excluded line, not an
  item; document list vs all notes refused 4 ways), 2 tool (plan carries `all_notes`; bad combinations refused).
- oregon_sync suite 2,737 passed / 4 skipped; ehr_bridge 373 passed.

## 3.10.1 - 2026-12-29 - fix
PM files unzipped to the original before checks and upload; encounter PDFs checked against athena's 50 MB / 175 pages

### Fixed
- **PM files are stored gzip-compressed** (`extract_pm_files`). The 12/29 pilot (`pmfpilot20261229`, 20 patients,
  44 files) found every PM file in `PatientProfileAttachment.Data` starts with the gzip header `1f 8b`: all 36 TIFs
  were rejected `PAGE_COUNT_UNREADABLE`, and the 8 JPGs were uploaded still compressed (athena could not open them).
  The agent now undoes the gzip storage before any check (`handlers._pm_original`) and uploads the original file;
  data without the gzip header is moved as before. Size limits, `size`, `sha256` and the page count are now of the
  original file. A file that unzips past the ship limit is rejected `OVER_SIZE_LIMIT` without being fully unzipped;
  a damaged or multi-part stream fails with the new reason `FILE_UNZIP_FAILED` and is not uploaded.
- **Encounter PDFs are checked against athena's limits** (`extract_note_text` with `pdf`, and the visit run). A built
  PDF over 50 MB or 175 pages is still uploaded but marked `rejected` / `OVER_SIZE_LIMIT` or `OVER_PAGE_LIMIT`, counted
  in the new count `pdf_rejected` and listed as an item - the same rule as attached files. Before, it was marked
  `uploaded` (risk: the 43 notes over 50 text chunks).

### Changed
- `common/protocol.REASONS` gains `FILE_UNZIP_FAILED`.

### Verification
- New tests: 3 in `test_extract_pm_files.py` (gzip original uploaded with 2 pages and the original's SHA-256; unzip
  past the limit rejected; damaged stream failed), 2 in `test_extract_note_pdf.py` (page and size limit).
- oregon_sync suite 2,729 passed / 4 skipped; ehr_bridge 373 passed.

### Deploy
- Publish, then `agent_release_tool update --version 3.10.1 --wait 900`; re-run the PM files pilot for the same 20
  patients (expect 44 files, none `PAGE_COUNT_UNREADABLE`, every uploaded file starts with its real format header).
- PM files moved by earlier runs (INTG tests only) are gzip blobs; they are replaced by re-running, never used.

## 3.10.0 - 2026-12-29 - enhancement
Other practices' documents with a signed ONA addendum move with it (#37, practice_owned ADDENDUM)

### Changed
- **Other practices' documents with a signed ONA addendum move with it** (client answer #37, 12/28 status call: "If attached,
  keep attached. Bring both."). S09 / S11 / S12 (and the all-patients copies) gain an `oadd` CTE: a signed Append document owned
  or signed by an ONA user marks its parent; the parent gets `practice_owned ADDENDUM` and `include_flag Y` (when signed, of a
  migrated type). S10 already carries the signed addenda with the note. `extract_note_text` accepts ADDENDUM
  (`handlers.DOCUMENT_OWNERS`); the visit run keeps `IN_SCOPE_OWNERS` (Stage 3 unchanged). Q37 on 12/18 counted 1,049 such
  documents.

### Verified
- ehr_bridge text tests (S09 / S11 / S12 rule identical, ADDENDUM case), 2 agent tests. Full suite 3,311 passed, 8 skipped.

### Deploy
- `agent_release_tool publish --version 3.10.0`, then `agent_release_tool update --version 3.10.0 --wait 900`.

## 3.9.0 - 2026-12-29 - enhancement
Notes stored as XML / other MIME data (ML.DOCDATA2) are moved as stored by extract_note_text

### Added
- **Notes stored as XML / other MIME data are moved** (user 12/29, Q39/Q40 12/28). 6,267 moving documents (Progress Note - Exp,
  Imaging, Lab, Outside Medical Records, EKG ...) have no text in ML.DOCDATA and no attached file: their content is in
  ML.DOCDATA2 (BLOB segments, format "ASCII Text", at most 2 segments). `extract_note_text` now reads a note with no typed text
  from DOCDATA2 (`ehr.note_data2`, the SDID bound; `Db.fetch_blobs` reads every segment inside the read-only transaction, the
  total checked before any read) and moves it exactly as stored: `<SDID>_note.xml` (content starting with `<`) or
  `<SDID>_note.txt`; `src_note_format` xml, `src_note_chunks` = segments. Over 50 MB -> rejected `OVER_SIZE_LIMIT`, unread;
  blank -> `NOTE_EMPTY` as before. Typed text still wins (DOCDATA2 is not read when DOCDATA has text).
- With `pdf=true` such a note gets `pdf_status not_built`, `pdf_reason NOTE_DOCDATA2` (no PDF, not a failure) until its
  rendering is built from the live sample.
- The visit run (`encounter_run`) is unchanged: it does not read DOCDATA2 (`move_note(read_data2=False)`).

### Verified
- 11 new tests (test_extract_ehr_images_and_notes, test_ehr_source_images_notes, test_extract_note_pdf): stored bytes, xml/txt
  name, blank, over the limit unread, typed text wins, no PDF yet, visit run untouched, segment order inside the transaction,
  NULL segments, bad id, typed database fault without driver text. Agent suite 873+ passed.

### Deploy
- `agent_release_tool publish --version 3.9.0`, then `agent_release_tool update --version 3.9.0 --wait 900`.
- Query pack with `8_ehr_patient_level/L3_xml_document_samples.sql` (5 sample documents for the live run).

## 3.8.2 - 2026-12-28 - fix
Note PDFs: clinic address/phone from the EHR location table for every location of care (a 4th clinic had none)

### Fixed
- **Clinic address missing on note PDFs** (user 12/28, sample run notetypes20261228). The clinic lines of the PDF header came
  only from the command's `locations` (the controller's locations.csv, 3 clinics). Notes of another location of care got no
  address (`pdf_missing=address`). With `pdf=true` the agent now reads every location from the EHR location table once per
  command (`ehr.locations()`, as the visit run has since 3.5.0); the command's `locations` still override an entry. A location
  table fault fails the command with `EHR_LOCATIONS_READ_FAILED` - no PDF with a missing header.

### Verified
- 4 new tests (test_extract_note_pdf): EHR location fills a clinic missing from the command, the command wins, not read without
  pdf, a table fault fails the command. Full suite 3,250 passed, 8 skipped; ruff clean.

### Deploy
- `agent_release_tool publish --version 3.8.2`, then `agent_release_tool update --version 3.8.2 --wait 900`.

## 3.8.1 - 2026-12-28 - fix
PDF: literal \r\n stored in a note (interface messages) printed as a line break; includes unpublished 3.8.0 documents_bucket

### Fixed
- **Literal `\r\n` in notes printed as characters** (user 12/28, typed-note sample run notetypes20261228). Some
  interface-written notes (LinkLogic appointment messages) store a line break as the four characters `\r\n` (RTF-escaped
  `\\r\\n`). The PDF showed them as text. Now the pair becomes a line break in RTF notes (`\line`) and in plain-text notes.
  Only the pair: a lone `\n` stays as written (share paths such as `\\NSCIMS01\...`). The stored note text uploaded to S3 is
  unchanged - only the PDF is affected.

### Includes 3.8.0 (never published)
- `documents_bucket` option: document files to `slh-rpa` (PROD, Identity Name = bucket) or `slh-rpa-intg`; parts, packs and
  updates stay in the config bucket. Details in the 3.8.0 entry below.

### Deploy
- `agent_release_tool publish --version 3.8.1 --profile slh-oregano-agent`, then `agent_release_tool update --version 3.8.1
  --wait 900` (or the console's "Update agent"). 3.8.0 was built locally but not published; 3.8.1 replaces it.

### Verified
- New tests (note_pdf): literal `\r\n` in an RTF note and in a plain-text note -> line break; a lone `\n` kept. Re-render of the
  14 sample notes from their stored text: literal codes left 0 (the affected note had 12). Full suite 3,246 passed, 8 skipped.

## 3.8.0 - 2026-12-28 - enhancement
documents_bucket option: document files to slh-rpa (PROD, Identity Name = bucket) or slh-rpa-intg; parts stay in the config bucket

### Added
- **New command option `documents_bucket`** (user 12/28): the bucket the document FILES of a command go to. Accepted by the
  four document commands only: `extract_documents`, `extract_pm_files`, `extract_ehr_images`, `extract_note_text`. Any other
  command that sends it fails with `BAD_PARAMS`.
- Allowed buckets: `slh-rpa-intg` (tests) and `slh-rpa` (PROD, athena loads). athena's guidance: the Documents Identity Name
  is the bucket name, so PROD loads use `--identity-name slh-rpa`. Any other name fails with `BUCKET_NOT_ALLOWED`, before
  any patient data is read. The list is one constant (`common/keys.DOCUMENT_BUCKETS`), shared by the agent and the tool.
- Only the document files move. Metadata parts, query packs, agent updates and every other upload stay in the configured
  `bucket` (agent_config.json is unchanged; no config edit on ONA0067). Without the option nothing changes.

### ETL builder (our side - not in the agent bundle)
- `documents_tool plan --documents-bucket {slh-rpa-intg,slh-rpa}` stores the bucket on the run and sends it with every
  batch. `verify` and `build` use the run's bucket by default and refuse a different `--bucket`.
- Same day, commit 722dd41: visit file labels `Related to Office Visit: <PM appointment type> <MM/DD/YYYY> - <title>`
  (`documents_tool build --appointments <PM_E05 csv>`, ONA 12/24; never "Progress Note").

### Deploy
- Not published yet (needs the project owner's OK): `agent_release_tool publish --version 3.8.0 --profile
  slh-oregano-agent`, then the console's "Update agent" or `agent_release_tool update --version 3.8.0 --wait 900`.
- Before the first PROD run: the agent's AWS user must be allowed to write to `slh-rpa` under
  `migration/Oregon/sync/documents/` (not checked yet). An agent older than 3.8.0 refuses the option (`BAD_PARAMS`),
  so a PROD run can never land in INTG silently.

### Verified
- New tests: files to the named bucket while the part stays in the config bucket; no option = config bucket; unknown bucket
  refused before the PM source is read; option refused on non-document commands; startup wires the factory on the same
  S3 client; tool plan / verify / build bucket rules. Full suite 3,243 passed, 8 skipped; ruff clean.

## 3.7.1 - 2026-12-18 - fix
Release built and published from another PC (Praveen, after the handoff); no code change from 3.7.0

- Changed: version number only. Compared 12/24 with 3.7.0 file by file (agent.zip from S3): only `version.py`,
  `README.md` and `MANIFEST.txt` differ. Release note not recorded - ask Praveen.
- Same days, our side (not in the agent): query pack **20261222.1** - PM_E03 leaves out the staff-meeting placeholder
  patient MEETING, NA (athena rejected all 121 rows of the 12/11 appointment file). Local SQL brought in line 12/24;
  the locally rendered PM_E03 is identical to the S3 copy.
- Deploy: `s3://slh-rpa-intg/migration/Oregon/query-packs/agent-releases/3.7.1/`; local copy `dist/agent_releases/3.7.1`.

## 3.7.0 - 2026-12-17 - enhancement
Patient-level reports (8_ehr_patient_level): identifiers allowed, uploaded with the patient data; all other reports keep the guard

- New: **patient-level reports**. A query in `sql/oregon_migration_queries/8_ehr_patient_level/L<n>_*.sql` is signed with
  `patient_level: true` and may return patient identifiers (MRN, PM id, document id) - e.g. real example charts for a client
  call. Before this, every report was stopped with `REPORT_IDENTIFIES_PATIENTS` (12/17: the call-examples query Q35).
- Where the file goes: the agent uploads a patient-level report under `sync/extracts/` (the patient-data prefix, like
  run_extract), never under `sync/reports/`. `query_pack_tool run` saves it only under `oregon_work\query_results\<date>`
  (`--phi-results`) and refuses a folder inside the project; nothing is saved then.
- Kept: every other report still stops on an identifying column (`REPORT_IDENTIFIES_PATIENTS`). The flag is part of the signed
  manifest, so it cannot be added without the pack key; it is written only as `true` and only on a report (not an extract).
  Patient-level queries get a 5,000-row cap (`REPORT_TOO_MANY_ROWS`): example lists, not bulk pulls.
- First query: `L1` - example charts for the 12/18 ONA call (#3 Ken's appends with the real addendum link, D5 typed notes,
  #13 unsigned / on hold). No names, DOB, SSN, address or phone.
- Compatibility: an agent before 3.7.0 refuses a whole pack that holds a patient-level entry (PACK_INVALID) - update first.
- Deploy: `update` as usual (no RDP). Verified: 2,602 tests passed, 4 skipped (17 new); ruff clean.

## 3.6.0 - 2026-12-17 - enhancement
Status icon for the 24x7 agent (8_status_icon.cmd); tray start-up warnings fixed

- New: status icon for the 24x7 agent. Under the 24x7 task (3.5.2) the agent runs in the background session, where the icon
  next to the clock cannot appear. The agent now writes `%LOCALAPPDATA%\oregon_sync\status.json` (colour, hover text, time,
  process id - no data) on every change and every 30 seconds; a small icon program in the signed-in user's session shows it
  with the same colours and menu (Open log folder, Stop agent).
- The icon is red "agent NOT running" while no agent holds agent.lock, and red "not answering" when status.json is older than
  2 minutes (agent hung, or a version without the status file).
- New `8_status_icon.cmd`: once, as the agent's user, no password, no administrator rights. It adds the sign-in entry (HKCU Run
  value OregonSyncAgentIcon) and starts the icon. The entry reads `current.json` at each sign-in, so the icon runs the current
  version's code after updates. `7_always_on.cmd` now does the same after registering the task. `3_install_task.cmd` and
  `5_uninstall.cmd` remove the entry. One icon per user (status_icon.lock); its own log `status_icon.log`.
- Fixed: the tray logged 4 warnings (tray_update_failed AttributeError) at every start - Windows calls the window procedure
  while the window is being created. Harmless, now silent.
- Deploy: `update` as usual, then ONCE on ONA0067, signed in as the agent's user: run `versions\3.6.0\8_status_icon.cmd`. The
  icon may sit in the hidden icons (the ^ arrow).
- Verified: tests for the status file, the icon's colours, the sign-in entry and the scripts (agent tests all pass); the icon was
  shown on a Windows 11 desktop and changed colour from the file. NOT yet verified on ONA0067.

## 3.5.2 - 2026-12-17 - fix
24x7 task without administrator rights: no boot trigger, started every 5 minutes

- `7_always_on.cmd` / `agent_task_always_on.xml`: the task has no boot trigger any more. Windows lets only administrators register a
  boot trigger, so the agent's user got "Access is denied" (12/15). The task now has only the 5-minute repeat, which also starts the
  agent after a reboot (within 5 minutes, no one signed in). Logon type Password, least privilege, one instance - unchanged.
- The user needs the "Log on as a batch job" right only (granted by the client's IT on 12/17), no administrator rights. The script,
  its refusal message and the README say so.
- Agent code unchanged.
- Deploy: `update` as usual, then ONCE on ONA0067, signed in as the agent's user: run `versions\3.5.2\7_always_on.cmd` and type that
  user's password when asked. Then sign out and check `health --deep` (PM ok, EHR ok); after the next reboot, check again.
- Verified: bundle tests (no BootTrigger, 5-minute repeat, no administrator wording). NOT yet verified on ONA0067: creating the task
  without admin rights, EHR access while nobody is signed in (the EHR link failed on 12/14 until the user reconnected), a reboot.

## 3.5.1 - 2026-12-16 - fix
Encounter JSON: fixed order for equal dates

- Encounter JSON: visits at the same date and time are ordered by document id, and problems with the same status and start date by
  problem id (EHR_S01), so a repeated run gives identical files. Content unchanged.
- Operator (not in the bundle): `encounter_run_tool fetch` reads the files by name; the AWS user may not list the bucket.
- Verified: 3.5.0 run s3rev350a on the client, 118 notes: 102 PDFs, 118 JSONs, 0 failures; against 3.4.0 only the clinic lines of 12
  PDFs and the order of equal entries in 6 JSON files differ.

## 3.5.0 - 2026-12-16 - enhancement
Encounter run entirely in the agent: picks the notes, builds PDFs and JSONs, resumes by itself

- New command `encounter_run` (start / status / pause / resume / cancel): the agent does the whole encounter work itself. It lists the
  PM patients, picks the visit notes (signed, ONA's own, the six visit types, every year), and delivers note text, PDF and one
  encounter JSON per patient. The start must name its scope: every patient, or chosen documents.
- The run is saved on disk and worked one batch (25 patients) at a time between commands, so ping and update_agent still work. After
  a restart, an update or a crash it goes on with the first unfinished batch. It works only inside the agent's window.
- Faults: a lost connection waits and repeats the batch; an unreadable note is reported and the rest goes on; a batch that fails 3
  times is set aside; 5 set aside in a row pause the run. `resume` tries the batches set aside again.
- A note listed under two patients is delivered once and reported (DOCUMENT_TWO_PATIENTS), never put in two charts.
- Clinic address and phone of the PDF header are read from the EHR location table (ML.LOCREG); no address file any more. Outlying
  clinics therefore change from the typed-in addresses to what the EHR holds.
- Encounter JSONs are built by the agent with the rules of the operator tool (same code, moved); new library striprtf 0.0.29.
- Reports per batch in S3 (counted by type, year and decision) and a progress file of the run; counts and codes only.
- extract_note_text: a connection lost while the print fields are read now repeats the command instead of leaving a PDF out.
- Operator: `encounter_run_tool start | status | pause | resume | cancel | fetch`.

## 3.4.0 - 2026-12-16 - enhancement
Encounter PDF built on the client machine (extract_note_text pdf=true), without Microsoft Word

### Added
- **`extract_note_text` with `pdf=true`: the encounter PDF is built on the client machine (user 12/16) and goes straight to the
  patient's S3 folder as `<SDID>_encounter.pdf`.** Before, it was made on our workstation with Microsoft Word.
  - `rtf_reader.py` reads the stored note, `note_page.py` holds the rules of the print, `note_pdf.py` places every line at the
    positions measured on athenaFlow prints and writes the file with reportlab. No Word, no desktop session: works signed out.
  - `locations` = {src_location_id: [address, phone]} gives the clinic lines of the page header (sent with the command).
  - Five new columns at the END of the note part: `pdf_status` (uploaded / attached_file / failed), `pdf_reason`, `pdf_missing`,
    `pdf_s3_key`, `pdf_sha256`; counts `pdf` and `pdf_failed`. Without `pdf` nothing changes but the five blank columns.
  - A note that only points to an attached file gets no PDF (the file itself is it); an empty note gets none (NOTE_EMPTY); a note
    whose print fields could not be read gets none (NOTE_PRINT_FAILED) - never an incomplete one.
  - One note that fails (`PDF_RENDER_FAILED`, `PDF_FONT_MISSING`) is reported, the others go on. Same note, same day = same bytes.

### Changed
- **`requirements.txt`: + reportlab 5.1.3, + charset-normalizer 3.5.3.** The update installs them with pip (no admin needed).
- `selfcheck` also checks the Arial and Courier New font files (`PDF_FONT_MISSING`), before the new version takes over.

### Our side (not in the agent bundle)
- `documents_tool plan --note-text X --pdf locations.csv`. `encounter_pdf.py` uses the agent's builder; the Word one is gone.

### Deploy
- `update` as usual. First self-update that runs pip: ONA0067 must reach the Python package site. If it cannot: UPDATE_PIP_FAILED
  and the running version stays.

### Verified
- 5 athenaFlow prints: same text, line wraps and page breaks, every line within 1 pt. 108 review PDFs: no character lost against the
  Word set. Bundle in a clean environment with only requirements.txt (Python 3.13): 102 PDFs, the same bytes. Full test suite passed.
- NOT verified: tables, addenda and Courier-only notes against a print (no such print yet).

## 3.3.0 - 2026-12-16 - enhancement
Encounter PDF exactly as the athenaFlow print: header, insurance, signer and file-import fields; title of attached files

### Added
- **`extract_note_text`: everything the athenaFlow print shows around a note (user 12/16: the encounter PDF must be exactly the
  same as the print, because it replaces an image-based printing flow).** Before, the insurance came from the PM visit and the
  middle name, work phone and "Filed automatically" lines were missing. Compared with 5 athenaFlow prints.
  - `print_header` - JSON {middle, work_phone, insurance: {name, plan, group}}: `ML.PERSON` MIDDLENAME / WORKPHONE and the chart's
    primary plan (`ML.INSURANC` PSISTATE 'P' -> `ML.INSURECO` PLANCODE, `ML.BUSINESS` short name, else name). Insurance is empty
    when the chart has no primary plan or two different ones - no guess.
  - `print_filed` - JSON [{time, note}]: the LinkLogic imports of the attached files (`ML.DOCCONTB` action 3), for the line "Filed
    automatically (without signature) on ..." under each attachment block.
  - `print_signatures` entries gain `user` (the name stored at signing, which the print shows; the user record may have changed since)
    and `note` (tells an automatic signature from a person's).
  - Two new columns at the END of the note part, after `print_signatures`; blank on NOTE_EMPTY and on a print read fault.
- **`extract_documents` (S11) and `extract_ehr_images` (S12): new column `src_attachment_title`** = the file's own description (`ML.EXTREFERENCES.DESCRIPTION`),
  so two files of one visit can be told apart. athena's Internal Notes are unchanged until the user decides to use it.

### Changed
- S10 must hold at least six statements (A..F), else `SEGMENT_QUERY_MISSING`. Four print queries per note instead of two.

### Our side (not in the agent bundle)
- `encounter_pdf.py`: US Letter page, sizes, line spacing and page breaks measured on the prints; header fields from the EHR only
  (`--pm` is gone); notes with several RTF bodies no longer show RTF code.

### Deploy
- `update` as usual. No step on ONA0067 and no query pack change needed.

### Verified
- Sources checked on the live EHR with read-only reports (5 printed documents, then the 112 review notes). Full test suite passed.
- NOT verified: how the print words an automatic signature ("Automatically Signed by LinkLogic") and shows an addendum - no print seen yet.

## 3.2.0 - 2026-12-15 - enhancement
24x7: task that runs signed out, from boot, retried every 5 minutes (7_always_on.cmd); document category decisions of 12/11

### Added
- **24x7 operation: `7_always_on.cmd` + `agent_task_always_on.xml` (user 12/15, agreed with the client's IT).** Until now the task
  started at the user's logon and ran inside that session: a sign-out or a server restart stopped the agent.
  - The task runs whether or not the user is signed in (stored password, typed at the Windows prompt of `schtasks`, never in a
    file or log), starts 2 minutes after boot and is triggered every 5 minutes; `IgnoreNew` + `agent.lock` keep one agent.
  - Registers first and only then swaps the running agent (STOP, wait for the current command, start): when Windows refuses,
    the old setup stays as it was. Refuses a Windows user without the agent's settings (`.env.config`).
  - Works from `versions\<version>\`: the task always points at the fixed root folder (launcher).
  - No tray icon in this mode. Back to logon-only: `3_install_task.cmd`. Run it again after a Windows password change.

### Changed
- Document category rules of S09 / S11 / S12 (client decisions of 12/11): 'External Other' titled 'Friends and Family Release' ->
  Admin - HIPAA/Privacy (#15); 'Pharmacy Responses' is no longer migrated (was Phone Message).
- Comments only: client staff names removed from `handlers.py` and the SQL headers.

### Deploy
- `update` as usual, then ONCE on ONA0067: run `versions\3.2.0\7_always_on.cmd` as the agent's Windows user. The update alone does
  not change how the agent is started.

### Verified
- Full suite 2938 passed, 8 skipped. Windows Task Scheduler parsed and accepted the definition in a validate-only call on our
  machine. NOT yet verified: the install on ONA0067, EHR access while nobody is signed in (EHR link failed on 12/14), a reboot.

## 3.1.0 - 2026-12-14 - enhancement
extract_note_text: print fields (EHR home phone, provider full name, signatures) for the Stage 3 encounter PDF

### Added
- **`extract_note_text`: the print fields of each note, so the Stage 3 encounter PDF shows what the athenaFlow print
  shows (user 12/14).** athenaFlow adds them around the stored note at print time; they are not in `ML.DOCDATA`.
  - `print_home_phone` - the patient's home phone, `ML.PERSON.ALTPHONE` ("for patients, this is the home phone
    number", athenaFlow 25.0 data dictionary). From the EHR record, not PM: the print must match athenaFlow (user 12/14).
  - `print_provider` - the owning provider's name parts (`ML.DOCUMENT.USRID` -> `ML.USR` first / middle / last /
    suffix) as JSON; empty when the owner has no user row. Gives the middle initial and credential ("MD").
  - `print_signatures` - JSON list, in signing order, of the note's and its signed addenda's initial (6), final (7) and
    additional (8) signatures (`ML.DOCCONTB`): part document id, time (MM/DD/YYYY HH24:MI:SS), action, signer's name parts.
  - Three new columns at the END of the `documents.csv.gz` part (after `reason`); same rows as before, the same values on
    every part row of a note; blank on NOTE_EMPTY rows. Same trust boundary as the note text (S3 only, PHI).
  - SQL: S10 Queries C and D (`EHR_S10_document_text_and_audit_trail.sql`), the document id bound (`:sdid`), read-only.
    `ML.USR.PASSWORD` is never selected.
  - `EhrSource.note_print(document_id)` - non-numeric id -> `INVALID_ID`, nothing run; database fault ->
    `EHR_NOTE_PRINT_READ_FAILED` (class name only, no driver text).
- **One note's print fields failing never loses the note:** the note text is still moved, the three cells stay blank,
  the item `<doc>:print` is reported `failed` / `NOTE_PRINT_FAILED` (new reason code) and counted in `print_failed`.

### Changed
- `extract_note_text` result counts gain `print_failed` (0 when all read). Two more read-only queries per note.
- S10 must now hold at least four statements (A..D) -> else `SEGMENT_QUERY_MISSING`.

### Our side (not in the agent bundle)
- Stage 3 encounter PDF spike reads the three columns for the "Home:" line, the provider line and the
  "Electronically Signed by ... on ... at ..." lines. Insurance stays the PM visit's carrier (user 12/14).
- Query pack 20261214.1 (Q31, column list of PERSON / USR / DOCCONTB) failed on the agent (`OperationalError` - no
  access to `ALL_TAB_COLUMNS`); the columns were taken from the athenaFlow 25.0 data dictionary instead. Q31 is not needed.

### Deploy
- Publish this release, let the agent update, then re-run `documents_tool --note-text` for the 2 example patients.
- No query pack change needed.

### Verified
- New tests: `test_ehr_source_images_notes.py` (note_print: bound id, both queries, no PASSWORD, empty rows, bad id,
  typed fault) and `test_extract_ehr_images_and_notes.py` (fields on every part row, failure flagged + note kept, no
  print read for an empty note). Full suite: 2237 passed, 4 skipped. ruff clean (line length 130).

## 3.0.0 - 2026-12-11 - feature
run_extract: athena import files (demographics, insurance, future appointments) from live PM via signed extract queries

Includes everything in 2.7.1.

### Added
- **`run_extract` command: the athena import files straight from LIVE PM.** User 12/11: every file must come from live
  PM / EHR, never the 11/15 backup on the ETL box; patient-level files cannot come through `run_report` (its
  identifying-column guard refuses them by design), and nobody runs SSMS on ONA0067.
  - Runs only a **signed, hash-pinned** pack entry of the new kind `extract` (source pm). No ad-hoc SQL can export data.
  - `run_report` refuses an extract entry and `run_extract` a report entry (`QUERY_KIND_MISMATCH`).
  - Streams the full result (header + rows, NULL as an empty field) to `<client>/sync/extracts/<pack>/<id>/<command>.csv.gz`
    in our bucket - the same trust boundary as `extract_pm`'s raw tables. Limit `max_rows` (pack: 1,000,000) ->
    `EXTRACT_TOO_MANY_ROWS`, nothing uploaded. Faults -> `QUERY_FAILED` (class name only). Logs: key + row count only.
  - Same window rule as reports (`after_hours`).
- **Query packs:** optional manifest key `kind` (written only as `"extract"`, PM only). An agent before 3.0.0 refuses a
  pack holding one - **publish this release before any pack with extracts**.

### Our side (not in the agent bundle)
- `query_pack_tool build` adds `1_pm_extract/PM_E01..E03` (demographicsmatch, patientinsurance, future appointments) as
  extracts, rendered for SSMS -> agent: `DECLARE @x type = literal` inlined as `CAST(literal AS type)`, session `SET`s
  dropped, then the normal read-only check. Nothing else in `1_pm_extract` (e.g. the one-patient debug query) is packed.
- `query_pack_tool extract --report PM_E01 --out-dir <folder outside the repo>` sends `run_extract` and saves the file;
  refuses a folder inside the repo (the file is PHI).

### Deploy
- Publish 3.0.0, then "Update agent". Then build + publish a pack with the extracts.

### Verified
- New tests: manifest kind rules; extract renders (DECLAREs inlined, literals untouched, undeclared variable refused);
  collect/build mark only the allowed extracts; tool saves outside the repo only; agent extract_query (NULL -> empty,
  patient columns allowed, row limit, driver text hidden); handler (upload key, kind mismatch both ways, window, no key,
  row guard, bad params). Sync-app suite 2,230 passed, 4 skipped. Real PM_E01..E03 render and pass the read-only check.

## 2.7.1 - 2026-12-08 - fix
EHR connection reconnects after any failed call (all EHR commands failed after 11:01 UTC 12/08); includes 2.7.0

Includes everything in 2.7.0 (extract_ehr_images, extract_note_text - 2.7.0 was built but never published).

### Fixed
- **A failed EHR call left a broken database connection that every later command reused.** On 12/08 from 11:01 UTC every
  EHR command (documents, S09 lists, the deep ping) failed in about a second with `OperationalError`/`QUERY_FAILED`
  while PM was fine, until the agent is restarted. Cause: `clinical_extract.Db.fetch` closed the connection only when it
  retried a transient fault; a non-transient error (or the last attempt) was raised with the connection kept.
  - Now any failed call closes the connection, so the next call opens a fresh one (`fetch`, `fetch_blob`).
  - Killed or timed-out sessions are retried as transient: `ORA-00028` (session killed), `ORA-02396` (idle time),
    `ORA-02399` (connect time), `ORA-03111` (break received) - reconnect within the same call.

### Deploy
- Publish 2.7.1 (not 2.7.0), then "Update agent" - the update restarts the agent, which also clears the broken
  connection of the running 2.6.0. Then the 24-hour window on the box (`"window": "00:00-23:59"`, `6_restart.cmd`).

### Verified
- New tests: a non-transient failure -> the next call reconnects; killed / idle sessions reconnect in the same call.
  Full suite 2,758 passed, 8 skipped.

## 2.7.0 - 2026-12-08 - enhancement
extract_ehr_images (images stored in athenaFlow to the patient folder, ONA IT #7) and extract_note_text (confidential samples)

### Added
- **New agent command `extract_ehr_images`: images stored inside athenaFlow (`ML.DOCIMAGES`) to the patient's S3 folder**
  (ONA IT #7 12/08 "32k images / 9.7 GB - real images or links?"; user 12/08: move them to the patient folder).
  - New segment query `EHR_S12_embedded_images.sql` (metadata only, no bytes): one row per image, in the S11 part layout.
    Its rules are S11's word for word (user list, patients, type mapping, ownership owner OR signer, addendum notes
    follow their parent, confidential flag) - a test enforces it. `src_extref_id` / `src_image_id` = PIC_ID,
    `src_image_bytes` = IMAGE_SZ, `src_image_title`.
  - Each included image is read ONE AT A TIME (`SELECT IMAGE FROM ML.DOCIMAGES WHERE PIC_ID = :pic_id AND SDID = :sdid`,
    bound ids, bytes read inside the read-only transaction - new `clinical_extract.Db.fetch_blob`) and stored AS IT IS
    (no conversion) at `<PM patient id>/<SDID>_image_<PIC_ID>.<ext>`.
  - The type comes from the first bytes (PNG, JPEG, GIF, TIFF, PDF, BMP). Anything else is shipped as `.bin` and stays
    rejected `UNSUPPORTED_FORMAT` (same ship rule as attached files athena would refuse) - if the first run shows `.bin`,
    athenaFlow's own compression is in use and loading them would need decoding (a conversion decision).
  - Checks: size 0 -> `FILE_EMPTY`; over the ship limit (200 MB) -> `OVER_SIZE_LIMIT`, never read; bytes read differ
    from IMAGE_SZ -> `SIZE_MISMATCH` (failed, not uploaded); then athena's limits (50 MB, 175 pages); `DISK_LOW` guard.
    Out-of-scope images (other practice, unsigned, type not migrated) are listed as excluded and never read.
  - One metadata part per batch (`ehr_images/documents.csv.gz`, PHI, S3 only): Internal Note `Image in <note's internal
    note>`, `src_file_extension` from the bytes; `documents_tool verify / build / rejects` read it unchanged.
- **New agent command `extract_note_text`: the note text of chosen documents** (user 12/08: 10 confidential samples per
  type, as PDFs). Params `pm_patient_ids` + `document_ids` (1-200 numeric SDIDs).
  - The batch's S09 document list is run first (user list bound); a requested document is read only when that list has
    it, signed, owned or signed by a practice user - else `NOT_IN_SCOPE` (new reason), never read.
  - Text = S10 Query A (the note's 2000-character chunks in order, then each signed addendum), joined exactly as stored.
    One file per part: `.rtf` when it starts with `{\rtf`, else `.txt`, at `<PM patient id>/<SDID>_note.<ext>` (addendum:
    `<SDID>-<addendum SDID>_note.<ext>`). No text -> `NOTE_EMPTY` (new reason).
  - One part per batch (`note_text/documents.csv.gz`): the S09 columns + `src_part_document_id`, `src_note_format`,
    `src_note_chunks` + the file columns. No conversion on the box.

### Changed
- `sources/ehr.py`: `IMAGE_SEGMENTS = ("S12",)` accepted by `extract`; new `EhrSource.image()` and `note_text()` (numeric
  ids only, `INVALID_ID` otherwise; database faults `EHR_IMAGE_READ_FAILED` / `EHR_NOTE_READ_FAILED`, no driver text).
- Protocol: kinds `extract_ehr_images`, `extract_note_text`; reasons `NOT_IN_SCOPE`, `NOTE_EMPTY`. S3 part sources
  `ehr_images`, `note_text` (inside the existing `migration/Oregon/sync/*` grant - no IAM change).
- Running hours: no code change. The window is the box setting `window` in `agent_config.json`; user 12/08 wants 24
  hours -> set `"window": "00:00-23:59"` and restart (start == end is refused by design).

### ETL builder / our side (not in the bundle)
- `documents_tool plan --ehr-images` and `plan --note-text <docs.csv>` (columns pm_id, document_id); note text batches
  carry their `document_ids` and close before 200 documents. `status` labels them "(embedded images)" / "(note text)".
- New `tools/render_note_samples.py`: note samples (RTF / text) -> review PDFs with the banner "Sample for review -
  converted from athenaFlow note text". Workstation only, for client review samples - not a migration step.
  Workstation requirements: reportlab, striprtf.
- New count reports Q15-Q22 for ONA IT's 12/08 items in pack 20261208.2 (published separately).

### Deploy
1. `agent_release_tool publish --version 2.7.0 --profile slh-oregano-agent`, then the console "Update agent" button or
   `agent_release_tool update --version 2.7.0 --wait 900`.
2. On ONA0067: `versions\2.7.0\agent_config.json` -> `"window": "00:00-23:59"`, `2_check.cmd`, `6_restart.cmd`.
3. Our side: `documents_tool plan --run-id kenimg20261208 --ids-file <1,100 sample patients> --ehr-images`, `send`,
   `fetch`, `verify`; then `plan --run-id kennote20261208 --ids-file <docs.csv> --note-text <docs.csv>` for the chosen
   confidential samples, `send`, `fetch`, `verify`, then `render_note_samples`.

### Verified
- New tests: extract_ehr_images / extract_note_text handlers (21), EhrSource image / note text + fetch_blob (8), S12 SQL
  parity with S11 (7), tool planning (6), renderer (3). Full suite 2,752 passed, 8 skipped; dependency check OK; lint clean
  on the new code (pre-existing findings in clinical_extract.py unchanged).
- NOT verified against the real database: S12 and the image read run for the first time on ONA0067 - run on a small
  batch first (one 25-patient batch) and check the part before the rest.

## 2.6.0 - 2026-12-04 - enhancement
extract_pm_files: files held in the PM database moved as they are (mapping sheet #8); console Update agent button

### Added
- **New agent command `extract_pm_files`: the files held in the PM database** (client mapping sheet #8, 12/04: "Yes,
  please move files currently held in the athenaPractice (PM) database"). For a batch of PM patients (PatientIds), one PM
  session lists `dbo.PatientProfileAttachment` without the file bytes (size from DATALENGTH), then reads one file at a
  time (`SET TEXTSIZE 2147483647` first, so a large image column is never cut short). Files are moved AS THEY ARE (no
  conversion) to `<PM PatientId>/PM<attachment id>_<file name>`.
  - PM keeps the file type in `Type` (tif / jpg / pdf) and the `Name` without an extension (PM report P2A), so
    `.<type>` is added to the stored name unless the name already ends with it.
  - Per file checks: empty -> `FILE_EMPTY`; over the ship limit (200 MB) -> `OVER_SIZE_LIMIT`, never read; fewer bytes
    than the database size -> `SIZE_MISMATCH` (new reason, failed, not uploaded); then athena's limits (format, 50 MB,
    175 pages) as for the EHR attached files - a file rejected only for athena's limits is uploaded too and reported.
  - Obsolete PM charts (the PM patient rule) are listed as excluded, never read.
  - One metadata part per batch (`pm_files/documents.csv.gz`, PHI, S3 only) in the S11 part layout, so `documents_tool
    verify / build / rejects` work unchanged. Category `Medical Record Document - Historical Medical Record` (decision #21
    proposal), Internal Note `PM file - <file name>`, Document Date = PM Created.
  - The result itemises problem files by `PM<attachment id>` and a reason code only - the list we check with the client.
  - Night window only (`OUTSIDE_WINDOW` otherwise); free-disk guard (`DISK_LOW`) as for documents.

### ETL builder / our side (not in the bundle)
- `documents_tool plan --pm-files` plans an `extract_pm_files` run (same ledger, send, status, fetch, verify, build,
  rejects); `status` labels it "(PM files)". New reject wording for `SIZE_MISMATCH`.
- **Query console: "Update agent" button** (next to Ping agent). It reads the running version (ping) and the latest
  published release in S3; when a newer one is published it asks, sends `update_agent` (the agent installs it, answers,
  stops, and its launcher starts the new version) and pings until the agent reports the new version. Works with every
  agent version that has `update_agent` - no agent change was needed for it.

### Deploy
- `agent_release_tool publish --version 2.6.0` (profile slh-oregano-agent), then either the console's "Update agent"
  button or `agent_release_tool update --version 2.6.0 --wait 900`.
- Then the PM files sample for the 20 test patients: `documents_tool plan --run-id pmfiles20261204 --ids-file
  <sam20_ids.csv> --pm-files`, `send --wait 3600` (night window), `fetch`, `verify`, `rejects`.

### Verified
- Full test suite 2,704 passed, 8 skipped. Lint clean on the changed files; dependency check OK.

## 2.5.0 - 2026-12-04 - enhancement
Addendum files follow their main document (sheet #11); database error code on failed extracts

### Changed
- **Addendum files move with their main document** (client mapping sheet #11 "added to the note - that would be ideal";
  user 2026-12-04). A file cannot be merged into another file without converting it, so S11 now sends each signed
  'Append' file as its own document that follows its PARENT (DOCUMENT.XID): the parent's athena category, Internal Note
  `Addendum to <parent type> <parent date> - <title>`, migrated when the parent is signed, of a migrated type and owned or
  signed by a practice user (the addendum's or the parent's owner / signer). New exclusion reasons: `addendum - parent
  document not found`, `addendum - parent document not signed`, `addendum - parent document type not migrated`. New
  column `src_parent_document_id` (last). Every other file is flagged exactly as S09 (a test enforces it word for word).
  About 18,859 addendum files were excluded before (34 in the 100 test patients).

### Added
- **Database error code on a failed extract.** `extract_ehr` / `extract_documents` failures now return
  `data.error_codes` next to `data.failed_queries`: the database code only (`ORA-00904` -> `ORA_00904`, `DPY_4011`), else
  the exception class name - never the message text (it can quote values). Needed to diagnose the S09 run of 12/04
  (docidx20261204: QUERY_FAILED with no detail).

### ETL builder / our side (not in the bundle)
- clinical_extract_tool: `plan --segments S09` (document list for the review manifest, only on request); failed batches
  keep `error_detail` (query key + code) and `status` prints it.
- New `oregon_sync/tools/document_review.py`: review manifest for the practice (#12 / #13) - unsigned / on hold / in
  progress and unusable dates, PM patient details, "What to do", "Your action"; counts-only summary.
- Query pack 20261204.4: Q11A / Q11B (titles of Office Visit, Imaging Report, Prior Authorization - does the title hold
  the visit type, imaging type, medication / approved / denied).

### Deploy
- `agent_release_tool publish --version 2.5.0`, then `update --version 2.5.0 --wait 900` (profile slh-oregano-agent).
- Then re-run the 100-patient documents (documents_tool, new run id) and S09 (`clinical_extract_tool plan --segments S09`).

### Verified
- Full test suite 2,687 passed, 8 skipped.

## 2.4.0 - 2026-12-04 - enhancement
PM report queries over SQS (P1 PM-attached files); includes 2.3.3 document type mapping

Includes everything in 2.3.3 (document type mapping per the client's 11/29 answers, Office Visit note with visit date) -
2.3.3 was built but not published; go from 2.3.2 straight to 2.4.0.

### Added
- **PM report queries over SQS** (user 2026-12-04: no SSMS access, everything through the agent). The signed query pack
  now takes PM (athenaPractice, SQL Server) queries: files `sql/oregon_migration_queries/7_pm_reports/P<n>_*.sql`,
  manifest `"source": "pm"`. `run_report` sends them to the new `PmSource.report` - the same guards as the EHR reports:
  read-only check of the signed SQL, a column that identifies a patient stops the report before any row is written
  (REPORT_IDENTIFIES_PATIENTS), max_rows cap (REPORT_TOO_MANY_ROWS), any other fault PM_REPORT_FAILED with the class
  name only, no partial file. Runs in the agent's PM session (READ COMMITTED, 30 s lock timeout, PM query timeout).
- First PM report: P1 (mapping sheet #8 - move the files held in the PM database): P1A columns of
  dbo.PatientProfileAttachment (names / types only), P1B rows + GB from the catalog (needs VIEW DATABASE STATE), P1C
  row count.

### Changed
- (from 2.3.3) Document type mapping in S09 / S11 per the client's answers: SKIP (not migrated) Preload, ezAccess, WCE,
  CHADIS, Photographs and unnamed types; Clinical Document for Handout, Research Visit, Internal / External
  Correspondence, Medical Letters, Rx Refill; Admin for Internal Other, Prior Authorization; Clinic Consult -> Encounter
  Document - Progress Note; Omnibus -> Admin - Consent; `ASK` removed. Office Visit note 'Office Visit MM/DD/YYYY - <summary>'.

### Compatibility
- A query pack holding a PM entry (20261204.1 and later) is refused as PACK_INVALID by agents before 2.4.0: update the
  agent first, then publish the pack.

### ETL builder / our side (not in the bundle)
- query_pack_tool collects `7_pm_reports/P*_*.sql` with source pm. New EHR reports Q8 (undated documents, #12), Q9
  (unsigned documents by type / owner home location, #13), Q10 (titles of the 4 'need examples' types, >= 11 documents).
- New `6_client_review/` R1 (unsigned documents list) and R2 (10 examples per type): patient-level, run by the practice on
  ONA0067 - never through the agent (the report guard refuses patient identifiers by design).

### Deploy
- S3 self-update 2.3.2 -> 2.4.0 (no pip, no RDP). Then publish query pack 20261204.1. Then: P1A/P1B/P1C (daytime),
  Q8/Q9/Q10 (after hours, heavy), and the 100-patient documents run.

### Verified
- Tests first, failed for the right reason (10), then pass: PM report source (streaming, identifying-column guard, row cap,
  driver text hidden), handler routing (PM report never touches the EHR or its limits), pack format / builder with source
  pm. Full suite 2642 passed, 8 skipped; 1 pre-existing flaky test (test_query_console_core::test_result_files_newest_first,
  mtime tie - unrelated, passes on re-run).
- Not verified: against the real PM / EHR - that is the first P1 / Q8-Q10 run.

## 2.3.3 - 2026-12-04 - fix
document type mapping per the client's 11/29 answers; Office Visit note with visit date

### Changed
- **Document type mapping per the client's answers** (ONA lead, our mapping workbook 11/29, read 2026-12-04), in the dmap
  CTE of `EHR_S09_documents_index` and `EHR_S11_attached_files` (both versions, identical - a test enforces it):
  - Not migrated (new category `SKIP`, include_flag N, reason "client decision: document type not migrated (mapping sheet
    11/29)"): Preload, ezAccess, WCE, CHADIS, Photographs, and the types without a name ('type 32', 'type 0'). Before:
    the five named ones were `ASK` (held, waiting for the client); the unnamed ones had no category and were flagged Y.
  - Now migrated as **Clinical Document**: Handout, Research Visit (were `ASK`), Internal Correspondence, External
    Correspondence, Medical Letters (were Admin - Signed Forms & Letters), Rx Refill (was Phone Message).
  - **Admin**: Internal Other (was Clinical Document), Prior Authorization (was Prescription - Prior Authorization Request).
  - **Encounter Document - Progress Note**: Clinic Consult (was Clinical Document - Consult Note).
  - **Admin - Consent**: Omnibus (was DROP, 1 document).
  - Kept as proposed until the client sees examples: External Other, Pharmacy Responses, Ancillary Report, PFT.
- **Office Visit Internal Note carries the visit date** (client 11/29: visit type and date of visit, searchable):
  'Office Visit MM/DD/YYYY - <summary>' (the summary holds the visit reason). Other types unchanged
  ('<type> - <summary>'); Imaging Report summaries already name the imaging type (OCT, MR Brain, XR Chest ...).

### Removed
- `ASK` from the document queries: no document type waits for a client decision any more.

### ETL builder (not in the bundle)
- `segment_test` category list: + Admin, ASK -> SKIP. athena_documents docstring. No builder logic change: Admin is in
  athena's category list (etl/meta/athena_document_categories.csv), the validator accepts it.

### Deploy
- S3 self-update 2.3.2 -> 2.3.3, no pip, no RDP. Then re-run the 100-patient documents batches (S11) and rebuild the
  athena documents index.

### Verified
- New tests `ehr_bridge/tests/test_document_type_mapping.py` (124: every client answer in S09 / S11, both versions; SKIP
  rule; Office Visit note) failed first (76), then pass. Full suite 2613 passed, 8 skipped. All-patient queries
  regenerated (`build_all_patient_queries.py --check` up to date).
- Not verified: the queries against the EHR - that is the 100-patient run on 2.3.3.
- Open: Prior Authorization approval / denial is only in the summary where staff typed it ("... Approved") - there is no
  structured field we found; the note keeps the summary (medication name in most).

## 2.3.2 - 2026-12-03 - fix
re-release of 2.3.1 (no code change)

### Changed
- Re-release of 2.3.1 under a new number (user request 2026-12-03): no code change. Same content as 2.3.1 - owner / signer
  rule at source, S11 owner / signer user IDs and confidentiality, confidential documents held out of the athena index,
  DISK_LOW guard, update install retry.

### Deploy
- S3 self-update to 2.3.2, no pip, no RDP. Then re-run the 100-patient documents batches.

## 2.3.1 - 2026-12-03 - fix
owner / signer rule back at source (2.3.0 shipped out-of-scope documents); S11 owner / signer IDs + confidentiality; confidential documents held out of the athena index

### Added
- `EHR_S11_attached_files`: two new columns `src_owner_pvid` / `src_signer_pvid` (DOCUMENT.USRID / PUBUSER - user IDs
  only, no names), so the documents left out by the owner / signer rule can be listed by account (ONA IT's B3 / ESIG).
- `EHR_S11_attached_files`: new column `src_confidentiality` (DOCUMENT.CONFTYPE, as S09 / Q1; not 0 = confidential).
  Before 2.3.1 S11 did not carry it, so a confidential document went into the athena index like any other.

### Fixed
- **Owner / signer rule back at source** (user 2026-12-03): a document neither owned nor signed by a Neurology user is
  never opened and never uploaded again - it may belong to another practice on the shared EHR (ONA IT 12/02-12/03,
  ONA lead 12/02). 2.3.0 had shipped those files (never used: no documents batch ran on 2.3.0). `DELIVER_ANYWAY` removed.
- Kept from 2.3.0: DISK_LOW guard, update install retry / typed codes.

### ETL builder (athena_documents / documents_tool)
- **Confidential documents held out of the athena index** (`confidential_hold`, exceptions reason CONFIDENTIAL_HOLD):
  athena cannot import a confidential document, only a Confidential Chart Alert (athena 11/30); ~8k documents, client
  decision pending (ONA lead / the ONA reviewer). The file is still shipped to S3. Not in the may-error index either.
- `rejects` also writes `external_user_documents.csv` - every document left out by the owner / signer rule: Legacy
  Patient ID, EHR chart ID, document / attachment ID, date, category, document type, file type, owner and signer user
  IDs (PHI: IDs only, secure folder) - and `external_user_owners.csv`: the same counted by owner account (documents,
  patients; no patient data) for the B3 / ESIG review with ONA IT.

### Deploy
- S3 self-update 2.3.0 -> 2.3.1, no pip, no RDP. Then re-run the documents batches (the new S11 columns).

### Verified
- 2,361 tests pass; changed files ruff-clean; both SQL copies identical.

## 2.3.0 - 2026-12-03 - enhancement
documents left out by the S11 scope rules shipped to S3 too (ETL decides the index); DISK_LOW guard; update install retries a locked folder

**Superseded by 2.3.1 the same day** - this draft was published and installed by mistake before the decision to keep the
owner / signer rule at source. No documents batch ran on 2.3.0, so no out-of-scope file reached S3.

### Changed
- A row with include_flag N (not owned / signed by a listed user, system / superseded / error types, addenda, unsigned)
  was checked and uploaded like any other, status `excluded` with its S3 key. **Reverted in 2.3.1.**

### Added
- `DISK_LOW`: no file is copied while the agent's work drive has less than 2 GB free - the row fails for a re-run.
- Update install: the rename `versions\<v>.part` -> `versions\<v>` is retried 5 times, 2 s apart, while Windows reports
  the folder in use; still locked -> `UPDATE_FOLDER_LOCKED`; any other local file error -> `UPDATE_IO_ERROR`. Nothing is
  switched in either case.

### ETL builder
- `DELIVER_ANYWAY` (not owned / unsigned shipped rows into the index). **Removed again in 2.3.1.**

### Deploy
- S3 self-update 2.2.0 -> 2.3.0 (the update's own retry logic did not apply yet - it ships in this version).

## 2.2.0 - 2026-12-03 - enhancement
documents in S3 as <patient id>/<document id>_<original name>; files over athena limits shipped too (rejected, size / pages kept)

### Added
- **Patient folder layout in S3** (user 2026-12-03): every document file goes to
  `sync/documents/<Legacy Patient ID>/<EHR document ID>_<original file name>` - the client's own document ID and file
  name, one folder per patient. Was `sync/documents/<sha256[:2]>/<sha256>.<ext>` (content-addressed).
  - `keys.patient_document_key` / `keys.safe_file_name`: the file name as it is on the share, made safe for S3 and for
    athena's Document Link - any run of characters other than letters, digits, `_ . -` becomes one `_` (spaces too),
    stem capped at 120 characters, extension in lower case, `file` when nothing usable is left.
  - Two different files with the same name in one document: the second gets the attachment ID
    (`<document ID>-<attachment ID>_<name>`). The same file twice in one document is uploaded once.
  - The same file used by two documents is now uploaded once **per document** (before: once in total).
  - Same inputs give the same key: a re-run overwrites, never duplicates.
- **Files over athena's limits are shipped too** (user 2026-12-03): a file rejected only for UNSUPPORTED_FORMAT,
  OVER_SIZE_LIMIT, OVER_PAGE_LIMIT or PAGE_COUNT_UNREADABLE is uploaded as it is (no conversion) and stays `rejected`
  with its reason, S3 key, SHA-256, size and pages in the metadata part. Files over 200 MB are not shipped (still
  OVER_SIZE_LIMIT, size recorded). Copy time limit: 5 min per 50 MB.
- Size and pages are now recorded on rejected rows (was blank) - this is the size / pages fix held earlier.
- Reason code `DOCUMENT_KEY_INVALID`: the patient or document ID cannot be used in an S3 name - the file is not uploaded.

### Changed
- A document S3 key now holds the original file name, which can contain a patient name: document keys are PHI. A refused
  upload logs the document's IDs (`<SDID>:<EXTREFID>`) instead of the key (`upload_refused ... key=101:1`).
- Counts per batch unchanged (`rejected` includes the shipped ones).
- The old `extract_attachments` manifest path keeps content-addressed keys.

### ETL builder (documents_tool / athena_documents)
- `verify` checks every row with a file in S3 (uploaded and shipped rejects).
- `build` writes a second index, `documents_may_error/Documents_NNNN.csv`, for shipped rejects that S3 verified: same
  athena layout, the reason first in Internal Notes (`[athena may refuse: OVER_PAGE_LIMIT, 180 pages] ...`). athena
  may refuse these rows - the errors tell us up front. The main `documents/` index is unchanged. Counts get
  `may_error`; reconciliation lists `may_error_files`.
- `rejects` report: new columns Size (MB), Pages, File in S3 (Y/N); wording for DOCUMENT_KEY_INVALID.

### Deploy
- S3 self-update 2.1.2 -> 2.2.0, no pip, no RDP.
- Documents uploaded before 2.2.0 (content-addressed keys) are not moved: re-run the documents batches to write the new
  layout; the old objects are deleted separately (with the user's OK).

### Verified
- 2,347 tests pass (1 known flaky console test unrelated); changed files ruff-clean.

## 2.1.2 - 2026-12-03 - fix
raw pull: S06 / S08 back to the full term lists (sexual / abuse history never pulled); basics filtering moved to the ETL builder

### Changed
- Design (user 12/03): the extract pulls the full raw data; every keep / drop / map rule lives in the ETL builder, so a rule
  change is a rebuild - no new agent release, no new pull from the client database.
- `EHR_S06_social_history`: back to the wide term list - **75 terms** (tobacco, alcohol incl. AUDIT / CAGE, drugs incl.
  CRAFFT, caffeine, marital / education / occupation, exercise). Was 9 in 2.1.1.
- `EHR_S08_surgical_history`: back to **31 past-surgical-history OBS terms** + every S/P problem. Was 5 in 2.1.1.

### Removed
- Sexual history and abuse history (13 terms: sexual activity / orientation / partners / concerns, STD, HIV risk, abuse
  history) are **never pulled** - the client asked for basics only; holding them would break minimum necessary.

### ETL builder (athena_clinical)
- `SOCIAL_BASICS` (9 items: SMOK STATUS, TOBACCO USE, ORALTOBACUSE, VAPE_USE, ALCOHOL USE, ETOH USE, DRUG USE,
  MARITAL STAT, OCCUPATION#1) - other social items excluded `SOCIAL_NOT_BASIC` (defaults.csv `SOC_BASICS_ONLY`).
- `SURGICAL_BASICS` (5 OBS items: PAST SURG HX, PMH SURGERY, SURG COMM, SUR PROCNAME, DATEOFSURG) + every S/P problem -
  other surgical OBS excluded `SURGICAL_NOT_BASIC` (`SRG_BASICS_ONLY`).
- Both lists are our proposal for the client's "basics" - pending the ONA lead's confirmation.
- The builder now requires `src_obs_name` (S06) and `src_source` (S08): extracts made before 2.0.0 cannot be rebuilt -
  re-pull them.

### Deploy
- S3 self-update 2.1.1 -> 2.1.2, no pip, no RDP (installed 2026-12-03).

### Verified
- 2,311 tests + 128 etl tests pass; both SQL copies identical; agent answers ping as 2.1.2.
- Not yet run on Oracle: the restored S06 / S08 lists (the same lists 2.0.0 shipped, also not yet run).

## 2.1.1 - 2026-12-03 - fix
client 12/02-12/03: social history and surgical history cut to the basic items (S06 9 terms, S08 5 OBS terms + S/P problems)

Superseded the same day by 2.1.2 (filtering moved from the SQL to the ETL builder). No extract was run on 2.1.1.

### Changed
- `EHR_S06_social_history`: 92 -> 9 terms (tobacco, alcohol, drug use, marital status, occupation).
- `EHR_S08_surgical_history`: 31 -> 5 OBS terms + S/P problems.

### ETL builder (athena_clinical) - client rules of 12/02 (ONA lead)
- **Ruled out** (qualifier R/O, rule out, ruled out, ? of, question of; and problems removed with stop reason 'ruled out'):
  **not migrated** - excluded `PROBLEM_RULED_OUT`, defaults.csv `PRB_RULED_OUT_EXCLUDED`. Before: PROBLEMLIST note
  (`PRB_RULE_OUT_NOTE`, `PRB_REMOVED_RULED_OUT_NOTE` - both removed).
- **History of** (Hx of, H/O, History of): coded -> **structured problem** with its status (active; inactive / resolved
  stay inactive - client "inactive problems: YES, AS INACTIVE"), qualifier kept in Problem Note,
  `PRB_HISTORY_OF_STRUCTURED`. Uncoded -> PROBLEMLIST note as any uncoded problem. Before: PASTMEDICALHISTORY note.
- Symptoms of / hospitalized for / risk of: unchanged (PASTMEDICALHISTORY note, `PRB_HISTORY_NOTE`) - not decided by
  the client.
- Inactive problems: unchanged (structured inactive).

### Fixed
- Updater tests derived "newer" versions from a hard-coded 2.0.x; they now derive them from `AGENT_VERSION`.

### Deploy
- S3 self-update 2.1.0 -> 2.1.1, no pip, no RDP.

## 2.1.0 - 2026-12-03 - enhancement
document share roots shipped in the bundle (ref/document_roots.txt, 55 roots); an unreachable share fails only its files (ROOT_UNAVAILABLE)

### Added
- `ref/document_roots.txt` in the bundle (source `etl/ref/oregano/document_roots.txt`): every `\\server\share` the EHR's
  attached-file references use - **55 roots** from EHR_A8 Query D (2026-11-27), both server names (NSCIMS01 and
  NSCIMS01.NSC.LOCAL), plus NSCEMR01, WCVP01 and the small ones. Adding a share = edit the file + fix release, no RDP.
- `RootProbe`: a share is checked only when a batch's files use it, and the answer is kept 15 minutes (a dead server costs
  one network timeout per 15 minutes, not one per batch).
- Protocol reason code `ROOT_UNAVAILABLE`.

### Changed
- An unreachable share now fails **only its own files** (`failed` / `ROOT_UNAVAILABLE`, re-run the batch later); the
  rest of the batch continues. Before: the whole `extract_documents` command was refused (`DOCUMENT_ROOT_UNAVAILABLE`).
- `document_roots` in `agent_config.json` is optional: when set it replaces the bundled list (leave it out).
- Files outside every root are still never opened (`PATH_OUTSIDE_ROOT`).

### Deploy
- First real S3 self-update: 2.0.0 -> 2.1.0 on 2026-12-03 (signature check, install into `versions\2.1.0\`, self-check,
  restart; no pip). Deep health afterwards: EHR ok, PM ok. Rollback path not exercised (nothing failed).

## 2.0.0 - 2026-12-03 - feature
Documents extract (S11 + file copy to S3), signed self-update (update_agent + launcher with rollback), EHR time limits.

### Added
- **`extract_documents`** command: EHR attached files (`EHR_S11_attached_files`) for a batch of patients.
  - Scope: documents the client's users **own or signed** - the 400-user list `ref/ona_user_pvids.csv` (PVIDs only, no
    names; inactive users included - ONA IT 12/03: all users in the list).
  - athena limits: PDF and images only (pdf, tif, tiff, bmp, png, jpg, jpeg, gif), at most 50 MB and 175 pages; **no
    conversion**. Each accepted file goes to S3 as it is under a content-addressed key (a file referenced twice is
    uploaded once); one metadata part per batch (PHI, S3 only).
  - Per-row reasons: FILE_MISSING, FILE_LOCKED, FILE_READ_TIMEOUT, UNSUPPORTED_FORMAT, OVER_SIZE_LIMIT, OVER_PAGE_LIMIT,
    PAGE_COUNT_UNREADABLE, FILE_REF_NOT_SUPPORTED, PATH_OUTSIDE_ROOT. One bad file never stops the batch.
  - Our side: `documents_tool` (plan / send / status / retry / fetch / verify / build) and the athena Documents index
    builder (`Documents_NNNN.csv`, split at 50,000 rows).
- **`update_agent`** command + **launcher** (self-update from S3, no RDP):
  - Signed releases: HMAC-SHA256 with the query pack key over `agent-release\n` + `release.json` (a pack signature can never
    pass as a release); zip SHA-256, size and every file checked; unsafe zip paths refused.
  - Side-by-side install into `versions\<version>\`; pip only when `requirements.txt` changed (15 min limit); `selfcheck`
    in the new folder (3 min limit); then `current.json` switched atomically.
  - The agent answers, exits with code 3, the launcher starts the new version; no start within 180 s = automatic rollback
    (`update_rolled_back` in `%LOCALAPPDATA%\oregon_sync\launcher.log`).
  - The agent refuses a version that is not newer (`VERSION_NOT_NEWER`).
- **Version shown everywhere**: `version.py` `AGENT_VERSION`; `agent.log` (`agent_started ... version=`), tray tooltip,
  `ping` (`data.agent_version`, `data.release`), `health`, `launcher.log`, bundle README / MANIFEST.
- **Per-command time limits** (each EHR call, attempts, total budget):

  | Kind | Call timeout | Attempts | Total |
  |---|---|---|---|
  | extract_ehr batch | 5 min | 2 | 30 min |
  | light reports, change / watermark queries | 5 min | 2 | 10 min |
  | heavy reports (pack flag `heavy`) | 30 min | 1 | 45 min |
  | documents S11 query | 5 min | 2 | 30 min |
  | deep ping | 1 min | 1 | 2 min |

  A timeout (DPY-4024, ORA-03156, ORA-01013) is never retried: the command answers `COMMAND_TIMEOUT` with
  `failed_queries`. Before: a stuck query could hold the agent until the queue re-delivered it 5 times (the Q6 case).
- Query packs: optional `heavy` flag per query (default heavy: A2, A3, A5, A7, A8, A10, A11, Q5).
- New packages: `pypdf==7.2.0`, `pillow==13.0.0` (page counts).

### Changed
- `EHR_S02_medications`, `EHR_S05_vitals`: rows entered in a note later marked **Filed in Error** are left out
  (include_flag N, `note filed in error` -> builder `NOTE_FILED_IN_ERROR`; 2026-11-27 probe: 70 vitals, 1 medication).
- `EHR_S06_social_history`: `SMOK STATUS` only -> 92 social-history terms (narrowed again in 2.1.1 / 2.1.2).
- `EHR_S08_surgical_history`: S/P problems (127 rows) + the past-surgical-history observations (OBS `PAST SURG HX` alone:
  65,431 patients) - 31 terms, free text to the SURGICALHISTORY note; new column `src_source`.
- Scheduled task and Run key start the launcher instead of the agent; `2_check.cmd` and `6_restart.cmd` updated.

### Deploy
- One-time RDP install (the 1.x agent could not self-update): stop, unpack over the agent folder keeping
  `agent_config.json`, `setup.cmd` (new packages), `3_install_task.cmd`, `2_check.cmd`, start. Installed 2026-12-03 in the
  client's chosen agent folder; health: agent 2.0.0, EHR ok, PM ok.
- No IAM change: releases sit under `query-packs/`, which the agent user can already read and the operator write / list.

### Verified
- 2,284 tests + 128 etl tests at build time. Launcher restart / rollback proven only in tests at this point (restart then
  proven live by the 2.1.0 update).

## 1 - 2026-11 - first install
Patient / insurance / appointment extracts, EHR segment extracts, query pack reports (installed by hand, no self-update).

- Installed by RDP from `oregon_sync_agent_20261127.zip`; later the tray icon and the ping health check
  (`query_pack_tool health [--deep]`).
- Proven end to end 2026-11-27: Q5 through the agent = manual Q5, 1,224 / 1,224 rows identical.
