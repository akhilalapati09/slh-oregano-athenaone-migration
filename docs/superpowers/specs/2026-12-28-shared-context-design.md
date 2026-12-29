# Shared project context in S3 - design (12/28/2026)

## Intent
Two people (the documents owner and the Stage 3 team member, later more) work on the Oregon migration, each with their own
Claude Code session. Today each session builds its own picture: 47 memory notes in one laptop's Claude memory folder, the
PEND log and handoff in `Plans`, and a 12/18 handoff zip the team member got (stale since). Decisions taken in one session are
unknown in the other, and the two pictures drift.

Goal: one shared, versioned context in S3. Every session pulls the latest at start and works from it; every decision is pushed
as it is made; nobody's change is ever lost or silently overwritten.

## Goals
- Every Claude session starts from the latest shared context, automatically (no "remember to pull").
- Both people write. Concurrent writes never lose a change.
- Full history: who recorded what, when; any older version can be read back.
- Works with what both already have: Python, the App repo, AWS profile `slh-oregano-agent`.

## Non-goals
- Not a chat or ticket system; not a replacement for the client sheets (decisions with the client stay in Excel/Drive).
- No real-time push between sessions; a session sees others' changes at its next pull.
- Not moving code, query results or documents - context only.

## Anti-goals (a failure even if it works)
- Any PHI, patient identifier, AWS key, password or `.env` content in the context. Counts, names of client staff and decisions
  are fine (the memory notes already hold those).
- A save that silently overwrites the other person's change.
- Each session reading something different from what the other wrote (local edits left unpushed).

## Constraints
- Bucket `slh-rpa-intg` (INTG), prefix `migration/Oregon/context/`. Both people use the same IAM user
  (`slh-migration-oregano-sync-agent` via profile `slh-oregano-agent`), so the author comes from a local setting, not IAM.
- Conditional writes are available (boto3 1.40.54: `PutObject` `IfMatch` / `IfNoneMatch`).
- Bucket versioning: not verifiable with our user (no `s3:GetBucketVersioning`). The AWS admin must confirm it is on (or turn
  it on) - until then the history is only what the entry files themselves hold.
- Line length 130; tests first; no PHI in tests (synthetic text).

## Approaches considered
- **A. S3, one file per entry + guarded summaries (chosen).** Each decision/finding/status change is its own object, so two
  writers never touch the same key; the few shared summaries use a guarded save (`IfMatch` on the ETag read at pull). Pull at
  session start via a hook. Picked by the user ("leave that to you"): no merge conflicts for the common case, protected
  summaries, history via versioning, matches the S3 ask.
- **B. A `context/` folder in the App git repo.** History and merges for free, but every decision needs commit + push from the
  session, and two edits to one paragraph stop on a merge conflict a person must resolve. Not the S3 the user asked for.
- **Dropped: a Google Doc / Drive sheet** - a session cannot reliably pull, diff and merge it.

## Layout (S3 `s3://slh-rpa-intg/migration/Oregon/context/`)
```
README.md                 how to use it (also the first thing a session reads)
rules.md                  standing rules (PHI, no pulls without OK, publish only with OK, client-sheet rules ...)  [summary]
status.md                 current state per stream: documents, Stage 3, PM/clinical; who owns what            [summary]
open-items.md             open items with owner and needed-by date (replaces PEND as the shared list)          [summary]
entries/YYYY/MM/YYYY-MM-DDTHHMMSS_<person>_<slug>.md   one decision / finding / status change each        [append-only]
```
Entry file: front matter `type: decision|finding|status|question`, `person`, `time` (local ISO), `stream`
(documents|stage3|pm|clinical|general), `links` (commit, sheet cell, file path - never patient data); then the text.
Entries are never edited; a correction is a new entry that names the one it replaces (`supersedes:`).

## How it works
- `py -m oregon_sync.tools.context_tool pull` - downloads everything under the prefix into a local folder (default
  `<App>/../_context/`, outside git), keeps each object's ETag in a local state file, prints what is new since the last pull
  (entries by the other person first).
- `push-entry --type decision --stream documents --slug <slug> --file note.md` (or `--text`) - writes a new entry with
  `IfNoneMatch: *`, so an existing key is never replaced.
- `push <summary file>` - saves a summary with `IfMatch: <ETag from the pull>`. If S3 refuses (someone saved since): pull again,
  show both versions, the session merges, push again. Never a blind overwrite.
- `status` - local changes not pushed yet (so a session can't end with unpushed edits unnoticed).
- Author: `--person` or `OREGON_CONTEXT_PERSON` in the user's environment (set once per machine).
- PHI / secret guard before every push: refuse text that looks like an AWS key, a password line, a long digit run that could
  be a patient/document id list, a date of birth pattern, or a file under `oregon_work`. Refuse with a code; never upload.
- Retries: bounded backoff on throttling/network only; timeouts on every S3 call.

## Session wiring
- A `CLAUDE.md` in the folder each person starts Claude from: "At start, read `_context/README.md`, `status.md`,
  `open-items.md`, `rules.md` and the new entries. Record every decision with `context_tool push-entry` when it is made.
  Update summaries with `context_tool push` (guarded)."
- A `SessionStart` hook in that folder's `.claude/settings.json` runs `context_tool pull` so the latest is on disk before the
  first message. `context_tool init` writes both files for a person (asks before writing; once per machine).

## Seeding (one time)
- Build `rules.md`, `status.md`, `open-items.md` from the current memory notes, the 12/16 handoff (section 0) and PEND-1214;
  the 47 memory notes become entries dated as written. Review by the user before the first push.
- Afterwards the local Claude memory keeps only personal preferences; project facts live in the shared context.

## Calls made after the builder check (12/28, SLH - check these)
- **History without depending on bucket versioning.** Every summary save also writes an immutable copy
  `history/<summary>/<time>_<person>.md` (`IfNoneMatch: *`). Versioning, if the admin turns it on, is a second safety net,
  not a requirement. Building and seeding can start before the admin answers.
- **No ListBucket on our user** (checked 12/28: `s3:ListBucket` and `s3:GetBucketVersioning` are denied on `slh-rpa-intg`).
  So pull cannot list the prefix. An `index.json` (all entry/summary/history keys + ETags) is kept next to the files and
  updated with a guarded save after every push; pull reads the index, then gets what is new. Admin ask anyway:
  Get/Put/List on `migration/Oregon/context/*` for the user (Put/Get on this prefix are not verifiable without a test write).
- **Seeding:** one entry per memory note, dated by the note's file time, plus the three summaries built from the notes, the
  handoff section 0 and PEND. A script builds it locally; the user reviews the local copy before the first push.
- **Nothing is deleted.** Memory notes, PEND-1214 and the handoff stay where they are; their tops get a pointer line to the
  shared context (backup to `_history` first).
- **Any machine layout.** `init --app <path to App> --person <name>` writes `CLAUDE.md` and the SessionStart hook in the folder
  it is run from; an existing `CLAUDE.md` / `.claude/settings.json` is merged into (a marked block), never replaced; it shows
  the change and asks before writing. Pull at start warns and goes on if AWS is unreachable (never blocks the session).
- **Same IAM user on both machines** is already the case (handoff step 3 gives the team member profile
  `slh-oregano-agent`); a person-level identity is a later hardening item, not part of this build.

## Local sources stay up to date alongside (user decision 12/28)
PEND-1214, the 12/16 handoff and each person's local Claude memory keep being maintained; the shared context is where the two
people's pictures meet. To keep them from drifting, two ready-made prompts do the round trip (installed by `init` as Claude Code
slash commands in the start folder's `.claude/commands/`, and printed in `README.md` for pasting):
- **`/context-sync` (pull and sync):** pull the shared context; list the other person's new entries and summary changes since my
  last pull; for each, update my local copies (PEND line, handoff section 0 row, memory note) where it is new to them; report
  what changed and anything that conflicts with my local version (asking, never choosing silently).
- **`/context-update` (push my changes):** look at what I decided or changed since my last push (PEND lines, handoff rows, memory
  notes, this session's decisions); write one entry per item with `push-entry`; update `status.md` / `open-items.md` with a
  guarded `push` (merge on refusal); show the list before pushing and push only after I confirm.
- The SessionStart hook runs only the pull (fast, read-only); `/context-sync` does the local updates, so a session start never
  edits local files on its own.
- `state.json` remembers per person the last pulled and last pushed index version, so both prompts work on "since last time".

## Left to the builder
- Exact CLI option names, local state file format, the PHI-guard patterns (tests decide), how "new since last pull" is shown.
