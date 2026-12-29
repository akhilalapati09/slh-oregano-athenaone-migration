# Shared context tool Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to
> implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `context_tool` keeps one shared Oregon team context in S3 (pull, append-only entries, guarded summaries, PHI guard, init,
seeding) so two Claude sessions work from the same picture.

**Architecture:** One module `oregon_sync/tools/context_tool.py` (CLI + logic) over a small `Store` adapter around the boto3 S3
client (Adapter pattern; tests use an in-memory fake with ETag and `IfMatch` / `IfNoneMatch` semantics). No ListBucket: an
`index.json` (key -> ETag, version) is the catalogue, updated with a guarded save. Prompts and CLAUDE.md text are templates in
`oregon_sync/tools/context_templates/`.

**Tech Stack:** Python 3.11+, boto3/botocore (already in the repo), argparse, pytest.

**Spec:** `docs/superpowers/specs/2026-12-28-shared-context-design.md`

## Global Constraints
- Bucket `slh-rpa-intg`, prefix `migration/Oregon/context/`; AWS profile default `slh-oregano-agent`.
- S3 client: `Config(connect_timeout=10, read_timeout=60, retries={"mode": "standard", "total_max_attempts": 3})` (as
  `query_pack_tool._session`).
- Never delete or overwrite an S3 object without a precondition: new keys `IfNoneMatch="*"`, summaries/index `IfMatch=<etag>`.
- Author = `--person` or env `OREGON_CONTEXT_PERSON`; person and slug match `[a-z0-9-]{1,40}`.
- Entry `type`: decision|finding|status|question. `stream`: documents|stage3|pm|clinical|general.
- Errors: `ContextError(code, detail)`; CLI prints `ERROR <code>: <detail>` and exits 2. Never print object bodies of others' files
  beyond names/titles in the pull report.
- No PHI in tests (synthetic text). Line length 130. Match `query_pack_tool.py` style (module docstring with usage, `main(argv)`).

## Review Focus
- Pull when AWS is unreachable or the profile is missing: warn one line, exit 0, local copy untouched (session must not block).
- Two pushes racing on `index.json`: the loser re-reads and retries (max 5) - neither entry lost.
- A summary changed remotely since my pull: push refuses with `CONTEXT_CHANGED_SINCE_PULL`, writes nothing (no history copy
  either), local file kept.
- Guard false positives on normal project text: counts with commas (`1,886,030`), dates `12/28/2026`, commit SHAs, file names like
  `Q39_20261228_203837.csv`, the word `oregon_work` in prose - all must pass.
- `init` on a folder that already has `CLAUDE.md` / `.claude/settings.json` with other content: only the marked block / one hook
  entry is added; running `init` twice changes nothing.

---

### Task 1: Guard, names and entry text (pure functions)

**Files:** Create `oregon_sync/tools/context_tool.py`; Test `oregon_sync/tools/tests/test_context_tool.py`

**Interfaces - Produces:**
- `class ContextError(Exception)` with `.code: str`, `.detail: str`
- `guard(text: str, source: Path | None = None) -> None` - raises `CONTEXT_SECRET` (AWS key id `AKIA|ASIA[0-9A-Z]{16}`,
  `aws_secret_access_key`, a `password|passwd|pwd` `:`/`=` value line), `CONTEXT_PHI_IDS` (a standalone number of 9+ digits, or
  3+ standalone numbers of 6+ digits; "standalone" = not touching letters, digits, `_`, `,` or `.`), `CONTEXT_PHI_DOB`
  (`dob|date of birth|birth ?date` followed within 20 chars by a date), `CONTEXT_PHI_PATH` (`source` resolved path has an
  `oregon_work` part).
- `entry_key(when: datetime, person: str, slug: str) -> str` -> `entries/2026/12/2026-12-29T101500_akhil_q40-findings.md`;
  bad name -> `CONTEXT_BAD_NAME`.
- `entry_text(kind: str, person: str, when: datetime, stream: str, body: str, links: list[str], supersedes: str = "") -> str`
  front matter `---\ntype: ..\nperson: ..\ntime: <iso seconds>\nstream: ..\nlinks: [..]\n[supersedes: ..]\n---\n\n<body>\n`;
  bad type/stream -> `CONTEXT_BAD_FIELD`.

- [ ] Step 1: tests: `test_guard_refuses_aws_key_id`, `test_guard_refuses_password_line`, `test_guard_refuses_long_id`,
  `test_guard_refuses_id_list`, `test_guard_refuses_dob`, `test_guard_refuses_file_under_oregon_work`,
  `test_guard_passes_project_text` (the Review Focus strings), `test_entry_key_layout`, `test_entry_key_bad_name`,
  `test_entry_text_front_matter`, `test_entry_text_bad_type`.
- [ ] Step 2: run `py -m pytest oregon_sync/tools/tests/test_context_tool.py -q` - FAIL (module missing).
- [ ] Step 3: implement. Step 4: run - PASS.

### Task 2: Store adapter + index

**Interfaces - Produces:**
- `class Store` (`__init__(self, s3, bucket=BUCKET, prefix=PREFIX)`): `get(key) -> tuple[bytes, str] | None` (None on NoSuchKey),
  `put_new(key, body: bytes) -> str` (etag; `PreconditionFailed`/412 -> `CONTEXT_EXISTS`),
  `put_if(key, body: bytes, etag: str | None) -> str` (None = must not exist; 412 -> `CONTEXT_CHANGED_SINCE_PULL`).
  Any other ClientError/EndpointConnectionError -> `CONTEXT_S3_FAILED` (root cause chained).
- `add_to_index(store, entries: dict[str, str]) -> int` - read `index.json` (`{"version": n, "objects": {key: etag}}`,
  missing = version 0), merge, `put_if` on its etag; on `CONTEXT_CHANGED_SINCE_PULL` re-read and retry, max 5 then
  `CONTEXT_INDEX_BUSY`. Returns the new version.
- Test helper `FakeS3` in the test file: dict of key -> (body, etag=md5 hex quoted), honours `IfMatch`/`IfNoneMatch`, raises
  botocore `ClientError` codes `NoSuchKey` / `PreconditionFailed`; option to fail the next N index puts with 412.

- [ ] tests: `test_put_new_refuses_existing_key`, `test_put_if_refuses_stale_etag`, `test_add_to_index_retries_after_race`,
  `test_add_to_index_gives_up_after_five`, `test_s3_fault_is_context_s3_failed`. Red -> implement -> green.

### Task 3: pull, push-entry, push (summary), push-local, status

**Interfaces - Produces:** (local folder `local: Path`, state file `local/.state.json`:
`{"etags": {key: etag}, "hashes": {key: sha256 of pulled body}, "pulled_version": n, "pushed_version": n, "unindexed": [keys]}`)
- `pull(store, local, person) -> PullReport` dataclass `(new_entries: list[str], changed: list[str], version: int)`;
  downloads every index key whose etag differs from state; `new_entries` = new `entries/` keys, other people's first.
- `push_entry(store, local, person, kind, stream, slug, body, links=(), supersedes="", now=None) -> str` - guard, `put_new`,
  write the same file locally, `add_to_index`; if the index step fails, the key goes to `unindexed` and the next push adds it.
- `push_summary(store, local, person, name, now=None) -> str` - `name` in `SUMMARIES = ("README.md", "rules.md", "status.md",
  "open-items.md")` else `CONTEXT_BAD_FIELD`; guard; `put_if(name, body, state etag)`; only after success write
  `history/<name without .md>/<YYYY-MM-DDTHHMMSS>_<person>.md` with `put_new`; index both; update state.
- `push_local(store, local, person) -> list[str]` - pushes local `entries/**.md` and summaries not in the index (first push /
  seeding), each through the same guard and preconditions.
- `status(local) -> list[str]` - summaries whose local sha256 differs from `hashes`, plus local entries not in the index.
- `pull` CLI: any `CONTEXT_S3_FAILED`, `NoCredentialsError`, `ProfileNotFound` -> print `context: pull skipped (<code>) - working
  from the local copy` and exit 0.

- [ ] tests: `test_pull_downloads_new_and_reports_others_first`, `test_pull_twice_reports_nothing_new`,
  `test_push_entry_writes_and_indexes`, `test_push_entry_guard_blocks_upload` (FakeS3 untouched),
  `test_push_summary_guarded_and_history_copy`, `test_push_summary_stale_writes_nothing`, `test_push_local_seeds_once`,
  `test_status_lists_unpushed_edits`, `test_cli_pull_offline_exits_zero`, `test_cli_push_without_person`. Red -> green.

### Task 4: init + templates (CLAUDE.md block, SessionStart hook, /context-sync, /context-update)

**Files:** Create `oregon_sync/tools/context_templates/{claude_block.md,context-sync.md,context-update.md,README.md}`.

**Interfaces - Produces:** `init(app: Path, person: str, start: Path, confirm: Callable[[str], bool]) -> list[Path]`
- `CLAUDE.md`: block between `<!-- oregon-context:start -->` / `<!-- oregon-context:end -->` (replaced if present, appended
  otherwise); `.claude/settings.json`: one `hooks.SessionStart` entry whose command is
  `powershell -NoProfile -Command "Set-Location '<app>'; py -m oregon_sync.tools.context_tool pull --person <person>"`
  (not added twice; other keys kept); `.claude/commands/context-sync.md` and `context-update.md` from the templates.
- `confirm` gets the full text of the planned changes; False -> nothing written, returns [].
- Template text follows the spec section "Local sources stay up to date alongside" word for word in intent: sync = pull, list
  others' new entries, update PEND / handoff section 0 / memory, ask on conflicts; update = gather my changes since last push,
  one entry each, guarded summaries, show list and push only after confirmation.

- [ ] tests: `test_init_writes_block_hook_and_commands`, `test_init_twice_is_unchanged`, `test_init_keeps_existing_content`,
  `test_init_declined_writes_nothing`. Red -> green.

### Task 5: seed + verify

- `seed(memory: Path, local: Path, person: str) -> list[Path]` - one local entry per memory note (`*.md` except `MEMORY.md`),
  `type: finding`, `stream: general`, time = file mtime, slug = note file stem, body = the note text; each through `guard`
  (a refused note is listed, not written). Summaries are written by hand from the handoff section 0 and PEND, then reviewed.
- [ ] tests: `test_seed_one_entry_per_note`, `test_seed_skips_guarded_note`.
- [ ] Full suite `py -m pytest -q`, `ruff check oregon_sync/tools/context_tool.py oregon_sync/tools/tests/test_context_tool.py`.
- [ ] No push to S3 and no `init` in a real folder until the user has reviewed the seeded local copy.
