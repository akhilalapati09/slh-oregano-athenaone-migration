# Oregon Documents -> S3 + athena Documents Index Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Copy every in-scope attached document file of the ONA practice, as it is, from the client file shares to our S3
bucket, verified byte-for-byte, and build the athena Documents import file (one row per file, `Document Link = s3://...`).

**Architecture:** A new EHR query (S11) lists one row per attached file (`ML.EXTREFERENCES`), carrying the parent document's
S09 attributes. A new agent command `extract_documents` runs S11 for a batch of patients on ONA0067, checks each file
(allowed share, exists, format, size, pages), uploads accepted files to the existing content-addressed key
(`keys.document_key`), and uploads a per-batch metadata part. The controller plans the step, verifies every reported object in
S3 (HeadObject + SHA-256) and builds the athena Documents files plus an exceptions file and reconciliation counts.
Patterns: Command + Strategy registry (agent handlers, existing), Template Method (`handlers._handler`, existing),
content-addressed storage for idempotent re-runs, pure-function mapper for the athena row (`athena_documents.to_row`).

**Tech Stack:** Python 3.15 on ONA0067 (agent, boto3, oracledb, + `pypdf`, `Pillow` for page counts), Python 3.12 controller,
Oracle 11g SQL, SQS, S3, pytest, ruff, deptry (`oregon_sync/tools/check_deps.py`).

**Spec / background (read first, in this order):**
1. `C:\Users\lovin\Akhil\Jobs\Oregano\Plans\2026-11-30-documents-to-s3-plan.md` - goals, decisions, web findings, risks.
2. `C:\Users\lovin\Akhil\Jobs\Oregano\Plans\2026-11-27-session-handoff.md` - project rules, gotchas (Oracle 11g, IDs as text).
3. athena spec: `C:\Users\lovin\Akhil\Jobs\Nimbus\SpecFiles\Document Specifications.xlsx` (sheets Header Details,
   Headers - Document, Document category).
4. Code: `oregon_sync/agent/handlers.py` (`_extract_attachments` is the closest existing handler - copy its shape),
   `oregon_sync/agent/uploader.py`, `oregon_sync/common/{keys,protocol}.py`, `oregon_sync/agent/sources/ehr.py`,
   `ehr_bridge/clinical_extract.py`, `oregon_sync/controller/{planner,items,verify,loads,delta_loads,row_hash}.py`,
   `sql/oregon_migration_queries/3_ehr_extract/EHR_S09_documents_index.sql`,
   `sql/oregon_migration_queries/4_ehr_audit/EHR_A8_document_file_types.sql` (Query D shows how MONIKER paths look).

## Context the implementer cannot derive from code
- Repo: `C:\Users\lovin\Akhil\Jobs\Oregano\Oregon\Client\App` (git). Current branch `oregon-agent-query-packs` (2 commits,
  NOT pushed). Create `oregon-documents-s3` from it. The working tree has user changes that are NOT yours
  (`Plans/oregon-sync-runbook.md`, `requirements-dev.txt`, `Query console.cmd`, `oregon_sync/tools/make_console_shortcut.py`):
  never stage, revert or commit them. Commit only files you changed. Never push.
- SQL lives in TWO copies: App repo and the Oregano root (`C:\Users\lovin\Akhil\Jobs\Oregano\sql\oregon_migration_queries`).
  Every query change goes to both. v2 all-patient queries are generated: `python ehr_bridge/build_all_patient_queries.py`
  (never hand-edit `3_ehr_extract_all_patients/`).
- Files: ~3.46 M attached-file references for PM-linked patients; ~92.5 % on `\\NSCIMS01.NSC.LOCAL\READDOCS1$` and
  `\\NSCIMS01.NSC.LOCAL\READDOCS$` (+ other NSCIMS01 shares). Web links, `C:\` paths and mapped drives also exist - they
  are NOT uploaded (reason `FILE_REF_NOT_SUPPORTED`). ~1.2 TB on the 4 tested shares.
- Scope: owner **or** signer is a practice user (S09 rule R7, `ona` CTE placeholder `PVID IN (NULL)` until the client's user
  list arrives). Only rows with `include_flag = 'Y'` are uploaded. No location filter.
- **No conversion** (user decision 2026-11-27): RTF notes (S10), DOC/DOCX/TXT files and DB-embedded images (`ML.DOCIMAGES`)
  are NOT converted; non-accepted formats are reported, not uploaded.
- athena rules (Header Details): link `s3://bucket/path/file`; accepted types PDF, TIFF, BMP, PNG, JPG, JPEG, GIF; row errors
  if file > 50 MB or > 175 pages; Document Date/Time `MM/DD/YYYY HH24:MI`, not in the future; Identity Name = name of our
  bucket keys in athena's vault (value comes from the athena Imports PM - not known yet, so it is a required build parameter).
- Bucket: test `slh-rpa-intg`, prod `slh-rpa`, client folder `migration/Oregon`. Document keys already defined:
  `migration/Oregon/sync/documents/<sha[:2]>/<sha><ext>` (`keys.document_key`); the agent policy already allows
  `s3:PutObject` on `migration/Oregon/sync/*`. The agent has NO Get/List/Head - verification is the controller's job.
- Department crosswalk `etl/ref/oregano/department.csv` is still empty (client crosswalk pending) - see Task 6.
- Rows-per-file limit for athena is unknown; default 50,000, configurable.

## Global Constraints
- Line length 130; ruff clean; match surrounding style (module docstring with usage lines, frozen dataclasses, typed errors
  carrying codes only).
- PHI: no patient name, DOB, MRN, file path or file name in logs, SQS messages, result items, exceptions files, test
  fixtures or commits. Result items carry `ref = "<SDID>:<EXTREFID>"`, status and a `protocol.REASONS` code only. The
  per-batch metadata part in S3 may hold PHI (same as the existing EHR parts).
- Oracle SQL: 11g only (ROWNUM, no FETCH FIRST / LATERAL / APPLY; no WITH name equal to a table it reads; no ampersand -
  use `CHR(38)`; backslash as `CHR(92)`; placeholder lists `IN (NULL)`, never `-1`).
- Every new agent dependency goes in `oregon_sync/agent/requirements.txt` with a pinned version that has a cp315 Windows
  wheel or is pure Python; `python -m oregon_sync.tools.check_deps` must pass.
- Network/IO: every S3 call through the injected clients (timeouts already set); one bad file never fails the batch;
  transient S3 errors raise `TransientFailure` (whole command retried, uploads are idempotent).
- Test runner: `python -m pytest -q` from the repo root; full suite must stay green (1,750+ tests on 2026-11-27).

## Review Focus
1. A `MONIKER` with a UNC path under an allowed share but containing `..` or a different share after normalisation
   (`\\NSCIMS01.NSC.LOCAL\READDOCS$\..\C$\x.pdf`, forward slashes, mixed case server name) -> must be `PATH_OUTSIDE_ROOT`,
   never read. Test in Task 2.
2. The same file referenced by two documents (or twice in one batch) -> uploaded once (same key), two athena rows. Test in
   Task 3 and Task 7.
3. A file whose extension says `.pdf` but bytes are not a PDF, or a password-protected / corrupt PDF -> uploaded only if the
   page count can be read; otherwise `PAGE_COUNT_UNREADABLE`, not uploaded, reported. Test in Task 2.
4. Document Date/Time in the future or blank (bad CLINICALDATE) -> athena would reject: row goes to exceptions with
   `DATE_INVALID`, not into the import file. Test in Task 7.
5. A re-run of the same batch after a crash mid-upload -> same keys, same metadata part key overwritten, controller counts
   not doubled. Test in Task 4.

---

### Task 1: S11 attached-files query

**Files:**
- Create: `sql/oregon_migration_queries/3_ehr_extract/EHR_S11_attached_files.sql` (both copies)
- Modify: `ehr_bridge/clinical_extract.py` (`segment_files`: today it globs `EHR_S0*.sql`, which silently excludes S10 *and*
  would exclude S11)
- Modify: `ehr_bridge/build_all_patient_queries.py` only if it hard-codes S00-S09; regenerate
  `3_ehr_extract_all_patients/` (both copies)
- Test: `ehr_bridge/tests/test_s11_attached_files.py`, existing 11g container test harness (see handoff section 6)

**Interfaces:**
- Produces: query key `EHR_S11_attached_files`; columns, in this order:
  `Record Number Category 1, Client Record Number 1, Last Name, First Name, Middle Name, DOB, Legal Sex, Department,
  Document Date/Time, Document Category, Document Label, Internal Notes/Description, Notes, src_ehr_mrn, src_document_id,
  src_extref_id, src_master_document_id, src_reference_type, src_file_ref, src_file_extension, src_doc_type, src_status,
  practice_owned, include_flag, exclude_reason`.
  `src_file_ref` = `TRIM(x.MONIKER)` (PHI - only ever written to the S3 part), `src_file_extension` = lower-case extension
  like Query D. `include_flag`/`exclude_reason`/`practice_owned` are computed exactly as S09 does for the parent document.
- Produces: `clinical_extract.segment_files(directory, segments)` matches `EHR_S\d\d_*.sql` and never returns S10.

- [ ] **Step 1: Write failing tests**
  - `test_segment_files_includes_s11_excludes_s10`: folder with S00, S09, S10, S11 files -> all-segments call returns
    S00, S09, S11; `["S11"]` returns S11 only.
  - `test_s11_dmap_identical_to_s09`: the text of the `dmap` CTE in S11 equals the one in S09 (whitespace-normalised) -
    one category mapping, enforced.
  - `test_s11_ona_placeholder`: S11 contains `PVID IN (NULL)` (the bundle's placeholder detection relies on it).
  - `test_s11_no_ampersand_and_11g_rules`: reuse the existing rule checks the other segments use (find them in
    `ehr_bridge/tests`) and add S11 to their parametrisation.
  - 11g container test (existing harness, `ml_stub.sql`): add stub rows - one patient, one signed document owned by a
    listed user with 2 EXTREFERENCES rows (pdf + doc), one unsigned document with 1 file -> S11 returns 3 rows,
    `include_flag` Y, Y, N.
- [ ] **Step 2: Run** `python -m pytest ehr_bridge/tests -q` -> new tests FAIL (file missing / S11 not matched).
- [ ] **Step 3: Implement** S11 by copying S09's `ona`, `onaset`, `link`, `pat`, `dmap` CTEs verbatim, joining
  `ML.EXTREFERENCES x ON x.DOCID = d.SDID`; same `:pm_patient_id` bind and header comment style (purpose, rules, HOW TO RUN,
  "OUTPUT IS PHI"). Fix `segment_files` with a regex and an explicit `EXCLUDED_SEGMENTS = ("S10",)`. Copy the SQL to the
  Oregano root copy; regenerate v2 in both copies.
- [ ] **Step 4: Run** unit tests + 11g container run of S11 (v1 single, v1 batch, v2) -> PASS; full suite green.
- [ ] **Step 5: Commit** `feat(sql): EHR_S11 attached files index (one row per EXTREFERENCES file)`.

### Task 2: File checks on the client machine

**Files:**
- Create: `oregon_sync/agent/sources/document_files.py`
- Modify: `oregon_sync/agent/requirements.txt` (pin `pypdf`, `Pillow`), `oregon_sync/common/protocol.py` (`REASONS`)
- Test: `oregon_sync/agent/tests/test_document_files.py` (synthetic files created in `tmp_path`; a fake share root via
  `tmp_path`, never a real UNC path)

**Interfaces:**
- Produces:
  ```python
  ACCEPTED = (".pdf", ".tif", ".tiff", ".bmp", ".png", ".jpg", ".jpeg", ".gif")
  MAX_BYTES = 50 * 1024 * 1024
  MAX_PAGES = 175
  @dataclass(frozen=True)
  class FileCheck:
      path: Path | None        # set only when accepted
      size: int | None
      pages: int | None
      reason: str | None       # None = accepted
  def check_file(file_ref: str, roots: Sequence[str]) -> FileCheck
  ```
- New `protocol.REASONS`: `FILE_REF_NOT_SUPPORTED`, `UNSUPPORTED_FORMAT`, `OVER_SIZE_LIMIT`, `OVER_PAGE_LIMIT`,
  `PAGE_COUNT_UNREADABLE` (existing `PATH_OUTSIDE_ROOT`, `FILE_MISSING`, `FILE_EMPTY`, `FILE_LOCKED` are reused).

Rules, in order (first failing rule wins; the filesystem is touched only after the string rules pass):
1. blank, web address (`scheme://`), drive path (`X:`), anything not starting with `\\` (after `/` -> `\`) ->
   `FILE_REF_NOT_SUPPORTED`.
2. Normalised path (case-insensitive server/share, `..` resolved by `ntpath.normpath`) not under one of `roots` ->
   `PATH_OUTSIDE_ROOT`.
3. Extension not in `ACCEPTED` (case-insensitive) -> `UNSUPPORTED_FORMAT`.
4. Not a file -> `FILE_MISSING`; `PermissionError` -> `FILE_LOCKED`; size 0 -> `FILE_EMPTY`; size > `MAX_BYTES` -> `OVER_SIZE_LIMIT`.
5. Pages: PDF via `pypdf.PdfReader(...).pages` (encrypted -> `PAGE_COUNT_UNREADABLE`); TIFF/GIF via `PIL.Image.open().n_frames`
   (default 1); BMP/PNG/JPG = 1 without decoding. Any parse error -> `PAGE_COUNT_UNREADABLE`. > `MAX_PAGES` -> `OVER_PAGE_LIMIT`.

- [ ] **Step 1: Write failing tests**, one per rule: `test_web_link_not_supported`, `test_drive_path_not_supported`,
  `test_dotdot_escapes_root` (`<root>\..\other\a.pdf` -> `PATH_OUTSIDE_ROOT`), `test_forward_slashes_and_case_normalised`,
  `test_docx_unsupported_format`, `test_missing_file`, `test_empty_file`, `test_size_over_50mb` (sparse file or monkeypatched
  `stat`), `test_pdf_page_count` (pypdf-written 3-page PDF -> pages 3), `test_pdf_over_175_pages`,
  `test_fake_pdf_unreadable` (bytes `b"hello"` named `.pdf`), `test_encrypted_pdf_unreadable`, `test_multipage_tiff`
  (Pillow-written 2 frames -> 2), `test_png_one_page`, `test_accepted_returns_path_and_size`.
  Roots in tests are `tmp_path`-based strings; `check_file` must accept a local root for tests and a UNC root in production.
- [ ] **Step 2: Run** `python -m pytest oregon_sync/agent/tests/test_document_files.py -q` -> FAIL (module missing).
- [ ] **Step 3: Implement** `check_file` (pure apart from the file reads); add reasons to `protocol.REASONS`; pin deps.
- [ ] **Step 4: Run** the tests, `python -m oregon_sync.tools.check_deps`, ruff -> PASS.
- [ ] **Step 5: Commit** `feat(agent): document file checks for athena limits`.

### Task 3: Agent command `extract_documents`

**Files:**
- Modify: `oregon_sync/common/protocol.py` (`KINDS` += `"extract_documents"`), `oregon_sync/agent/handlers.py`
  (handler + `REGISTRY`; `AgentContext` += `document_roots: tuple[str, ...]`), `oregon_sync/agent/config.py` +
  `agent_config.example.json` (`document_roots`, default empty = command refused `BAD_PARAMS`),
  `oregon_sync/agent/sources/ehr.py` (`DOCUMENT_SEGMENTS = ("S11",)`; `check_segments` accepts RUNNER_SEGMENTS +
  DOCUMENT_SEGMENTS; `_extract_ehr` keeps its own `RUNNER_SEGMENTS` check, so it still refuses S11), `oregon_sync/common/keys.py` (no change expected: use `part_key(..., "attachments",
  "documents.csv.gz")`)
- Test: `oregon_sync/agent/tests/test_extract_documents.py` (fake `EhrSource` writing a gz CSV with synthetic S11 rows; fake
  uploader recording keys; synthetic files in `tmp_path`)

**Interfaces:**
- Consumes: `document_files.check_file`, `FileCheck`; `uploader.sha256_file`, `Uploader.put`; `keys.document_key`,
  `keys.part_key`; `ctx.ehr.extract(ids, out_dir, ["S11"])`.
- Produces: command `extract_documents` with params `batch_id: str`, `pm_patient_ids: list[str]`, optional `phase`.
  Metadata part key `keys.part_key(client, run_id, batch_id, "attachments", "documents.csv.gz")`, columns = all S11 columns
  + `METADATA_DOC_EXTRA = ("s3_key", "sha256", "size", "pages", "status", "reason")`; `status` in
  `uploaded | excluded | rejected | failed` (`excluded` = include_flag not Y, reason blank).
  Result counts `{"rows", "uploaded", "excluded", "rejected", "failed"}`; artifacts = the metadata part; items = rejected +
  failed rows only (`ref = f"{src_document_id}:{src_extref_id}"`).

- [ ] **Step 1: Write failing tests**
  - `test_uploads_accepted_and_reports_rejects`: 4 rows (accepted pdf, docx, missing file, include_flag N) -> counts
    uploaded 1, rejected 2, excluded 1; one `put` call with `document_key` of the pdf's sha; part has 4 rows.
  - `test_same_file_two_rows_uploaded_once`: two rows, same file -> one `put`, both rows `uploaded` with the same `s3_key`.
  - `test_transient_upload_error_raises_transientfailure` and `test_permanent_upload_error_fails_row_only`.
  - `test_outside_window_refused` and `test_delta_phase_ignores_window` (copy the extract_attachments tests).
  - `test_no_document_roots_refused_bad_params`.
  - `test_result_has_no_file_ref_or_names`: encode the Result; assert no synthetic path/name substring appears.
  - `test_extract_ehr_still_refuses_s11`.
  - `test_rerun_same_batch_same_keys` (Review Focus 5): run twice with fresh work dirs -> identical part key and document keys.
- [ ] **Step 2: Run** -> FAIL (unknown kind).
- [ ] **Step 3: Implement** `_extract_documents(command, ctx, work) -> Outcome` following `_extract_attachments`: validate
  params, `_require_window`, extract S11 to `work/"s11"`, stream the gz CSV row by row (do not load all rows in memory), cache
  `sha256` per resolved path within the command, upload, write the part, upload it, build items. Keep `_upload_document`'s
  error classification (reuse it by generalising its argument to a `Path`).
- [ ] **Step 4: Run** the new tests + full agent suite -> PASS.
- [ ] **Step 5: Commit** `feat(agent): extract_documents uploads attached files and a per-batch index part`.

### Task 4: Controller plans and tracks the documents step

**Files:**
- Modify: `oregon_sync/controller/planner.py` (`KIND["documents"] = "extract_documents"`, `_documents_params`,
  `plan_batches(..., with_documents: bool = False)`), `oregon_sync/controller/items.py` (`STEPS` += `"documents"`),
  `oregon_sync/controller/main.py` + `service.py` + `bootstrap.py` + `delta_runs.py` (run option `--with-documents`, stored
  on the run like `manifest_sha256`), `oregon_sync/controller/state.py` if the run record needs the flag
- Test: existing `oregon_sync/controller/tests/test_planner.py`, `test_items.py`, `test_service.py` (add cases)

**Interfaces:**
- Produces: `Run.with_documents: bool`; batches carry a `documents` step whose result is processed like `attachments`
  (counts recorded; artifacts verified with `verify.verify_artifact`).

- [ ] **Step 1: Failing tests**: `test_plan_with_documents_adds_step`, `test_plan_without_documents_unchanged` (existing
  plans byte-identical), `test_documents_result_recorded_once_on_redelivery` (same result message twice -> counts not doubled),
  `test_start_run_with_documents_flag_persisted`.
- [ ] **Step 2: Run** -> FAIL.
- [ ] **Step 3: Implement.** Keep `with_attachments` working (removal is Task 9).
- [ ] **Step 4: Run** controller suite -> PASS.
- [ ] **Step 5: Commit** `feat(controller): documents step in migration and delta runs`.

### Task 5: Verify every uploaded document in S3

**Files:**
- Create: `oregon_sync/controller/document_verify.py`
- Test: `oregon_sync/controller/tests/test_document_verify.py` (`botocore.stub.Stubber` or the existing fake object store)

**Interfaces:**
- Consumes: metadata parts from Task 3 (`status == "uploaded"` rows: `s3_key`, `sha256`, `size`).
- Produces: `verify_documents(s3, bucket, rows: Iterable[DocRef]) -> dict[str, str]` mapping `s3_key -> verified | missing |
  mismatch`, each distinct key checked once (`head_object(..., ChecksumMode="ENABLED")`, size + `ChecksumSHA256`; fall back
  to `Metadata["sha256"]` when the checksum is composite, as `verify._server_sha256` does). `DocRef = (s3_key, sha256, size)`.
  Bounded concurrency (thread pool, default 16) - 2.8 M HEADs must not run serially.

- [ ] **Step 1: Failing tests**: `test_verified`, `test_missing_404`, `test_size_mismatch`, `test_sha_mismatch`,
  `test_duplicate_keys_checked_once`, `test_other_s3_error_propagates`.
- [ ] **Step 2: Run** -> FAIL. **Step 3: Implement** (reuse `verify._server_sha256`; do not copy it). **Step 4: Run** -> PASS.
- [ ] **Step 5: Commit** `feat(controller): verify uploaded documents by size and SHA-256`.

### Task 6: athena Documents spec, categories and validation rules

**Files:**
- Modify: `etl/meta/athena_specs.json` (add key `Document` with `headers` = the 26 columns of sheet "Headers - Document" in
  that exact order, and `columns` with requirement + max_len from "Header Details")
- Create: `etl/meta/athena_document_categories.csv` (sheet "Document category", non-PHI)
- Modify: `etl/validate/rules.py` / `etl/validate/spec.py` (rules below), `etl/validate_load.py` (recognise the Documents file)
- Test: `etl/tests/test_validate_documents.py`

Exact headers (from the spec):
`Last Name, First Name, Patient ID, Middle Name, Legal Sex, DOB, SSN, Address, Address Line 2, City, State, ZIP Code,
Home Phone, Work Phone, Mobile Phone, Department, Document Date/Time, Document Category, Document Label, Document Link,
Identity Name, Internal Notes/Description, Notes, Deleted Y/N, Record Number Category 1, Client Record Number 1`.

Rules: Document Date/Time, Document Category, Document Link required; date `MM/DD/YYYY HH:MM` 24 h and not after build time;
category in the category list; link matches `^s3://[a-z0-9.-]+/.+\.(pdf|tif|tiff|bmp|png|jpg|jpeg|gif)$` (case-insensitive);
Document Label blank when category starts with `Encounter`, `Medical Record`, `Coversheet` or `Prescription`;
max lengths from the spec. Department: value must be in `etl/ref/oregano/department.csv` `athena_value` **when the crosswalk
has rows**; while it is empty the validator reports `DEPARTMENT_CROSSWALK_EMPTY` once as a warning (not per row).

- [ ] **Step 1: Failing tests**, one per rule + `test_document_headers_match_spec_order`.
- [ ] **Step 2: Run** -> FAIL. **Step 3: Implement** (extract the xlsx sheets with a one-off script; do not commit the script
  unless it already has a home in `etl/meta/`). **Step 4: Run** -> PASS.
- [ ] **Step 5: Commit** `feat(etl): athena Documents spec and validation rules`.

### Task 7: Build the athena Documents import files

**Files:**
- Create: `oregon_sync/controller/athena_documents.py`
- Modify: `oregon_sync/controller/loads.py` (`build_full_load`) and `oregon_sync/controller/delta_loads.py`: when
  `run.with_documents`, call the builder instead of `documents_file`; `row_hash.py` (new spec `"documents_s11"` keyed on
  `("src_document_id", "src_extref_id")` for delta change detection; the old `"documents"` spec stays until Task 9)
- Test: `oregon_sync/controller/tests/test_athena_documents.py`

**Interfaces:**
- Consumes: metadata parts (Task 3), `verify_documents` (Task 5), spec `Document` (Task 6).
- Produces:
  ```python
  def to_row(meta: Mapping[str, str], bucket: str, identity_name: str, now: datetime) -> list[str] | str
      # athena row in spec header order, or an exception reason code
  def build_documents(objects, s3, bucket: str, sources: list[str], identity_name: str, out_dir: Path,
                      max_rows: int = 50_000, now: datetime | None = None) -> DocumentCounts
  ```
  Outputs under the load: `documents/Documents_0001.csv`, `_0002`, ... (split at `max_rows`), `documents/exceptions.csv`
  (columns `src_document_id, src_extref_id, status, reason` - no PHI), counts merged into `reconciliation.json`
  (`rows, delivered, excluded, rejected, failed, missing, mismatch, date_invalid, category_missing`).
  Mapping: names/DOB/sex/category/date/department/label/internal notes/notes/RNC 1/CRN 1 from the part; `Document Link =
  f"s3://{bucket}/{s3_key}"`; `Identity Name = identity_name`; `Deleted Y/N = "N"`; Patient ID and address/phone columns blank.
  A row is delivered only if `status == uploaded` and verify == `verified` and date valid and category present.
  `identity_name` blank -> `LoadError("IDENTITY_NAME_MISSING", "documents")` before anything is written.

- [ ] **Step 1: Failing tests**: `test_to_row_header_order_and_link`, `test_future_date_is_date_invalid`,
  `test_blank_date_is_date_invalid`, `test_unmapped_category_excluded`, `test_not_verified_goes_to_exceptions`,
  `test_same_file_two_documents_two_rows` (Review Focus 2), `test_split_at_max_rows`, `test_identity_name_required`,
  `test_exceptions_file_has_no_phi_columns`, `test_reconciliation_counts_add_up` (rows = delivered + every other bucket),
  `test_output_passes_validator` (run Task 6 validator on the built file).
- [ ] **Step 2: Run** -> FAIL. **Step 3: Implement** (`to_row` pure; streaming read/write like `loads.documents_file`).
- [ ] **Step 4: Run** controller + etl suites -> PASS.
- [ ] **Step 5: Commit** `feat(controller): athena Documents import files with exceptions and reconciliation`.

### Task 8: IAM for athena, bundle, runbook

**Files:**
- Create: `aws/athena-import-read-policy.json` - IAM user policy: `s3:GetObject` on
  `arn:aws:s3:::slh-rpa-intg/migration/Oregon/sync/documents/*` and `arn:aws:s3:::slh-rpa/migration/Oregon/sync/documents/*`;
  `s3:ListBucket` on both buckets with condition `s3:prefix` = `migration/Oregon/sync/documents/*`; nothing else.
  If the bucket uses SSE-KMS, add `kms:Decrypt` on that key only (check `aws/shared-s3-stack.yaml`).
- Modify: `aws/tests/` (policy tests exist for the other policies - add: no Put/Delete, resources only under `documents/`),
  `ehr_bridge/build_bundle.py` / agent package build (S11 query + new deps included), `Plans/oregon-sync-runbook.md`
  **only by appending a new section** (the file has uncommitted user edits - read it first, do not touch other sections).
- Runbook section must cover: setting `document_roots` on ONA0067; 1-patient pilot command sequence
  (`start --with-documents` for one PM PatientId in `slh-rpa-intg`); reading `reconciliation.json` / `exceptions.csv`;
  creating the athena IAM user and handing keys over only through the channel the athena Imports PM names; switching to
  `slh-rpa` for the full run; disabling the athena keys after athena confirms the load.

- [ ] **Step 1: Failing policy tests.** **Step 2: Run** -> FAIL. **Step 3: Implement.** **Step 4: Run** full suite +
  ruff + `check_deps` -> PASS; build the agent package and confirm S11 + deps are in `MANIFEST`.
- [ ] **Step 5: Commit** `feat(aws): read-only athena import policy; runbook for document migration`.

### Task 9 (needs user OK before starting): retire the manifest-drop path
The client-drop path (`extract_attachments`, `agent/sources/attachments.py`, `loads.documents_file`,
`run.manifest_sha256`, `--manifest-sha256`) is superseded by S11 + `extract_documents`. Ask the user before removing it; if
approved: remove code + tests, keep protocol decoding of old results tolerant only if any are still queued
(check with the user). Commit `refactor: remove superseded manifest-drop attachments path`.

---

## Out of scope / waiting (do not build)
- Converting RTF notes (S10), DOC/DOCX/TXT files or `ML.DOCIMAGES` blobs - client/athena decision first.
- Bandwidth throttling inside the agent - the agent's time window already keeps uploads outside clinic hours; revisit after
  the pilot measures the client's uplink.
- Filling the `ona` allowlist (client user list B1), department crosswalk, Identity Name - inputs from the client / athena.
- Deploying the controller stack (not deployed yet) - the pilot can run the controller locally as today.

## Manual steps for the user after the code is done
1. On ONA0067: install the new agent package, set `document_roots` to the NSCIMS01 share roots, run `2_check.cmd`; confirm the
   agent's Windows account (scheduled task user) can read a sample file on each share.
2. Pilot: one test patient to `slh-rpa-intg`; review `exceptions.csv` counts; send athena one Documents file + test keys.
3. After athena confirms: full run to `slh-rpa` outside clinic hours, then Phase 2 deltas until cutover.
