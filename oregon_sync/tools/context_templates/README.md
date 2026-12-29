# Oregon shared context

One shared, versioned picture of the Oregon migration for everyone's Claude session. S3:
`s3://slh-rpa-intg/migration/Oregon/context/`; local copy: `_context` next to the App repo (outside git).

## Layout
- `README.md` - this file.
- `rules.md` - standing rules (PHI, no pulls without OK, publish only with OK, client-sheet rules ...).
- `status.md` - current state per stream (documents, Stage 3, PM / clinical) and who owns what.
- `open-items.md` - open items with owner and needed-by date (the shared list next to PEND-1214).
- `entries/YYYY/MM/<time>_<person>_<slug>.md` - one decision / finding / status / question each; never edited, a correction
  is a new entry with `supersedes:`.
- `history/<summary>/<time>_<person>.md` - an immutable copy of every summary save.
- `index.json` - the catalogue (key -> ETag); kept by the tool, never edited by hand.

## Use (from the App folder; author = `--person` or `OREGON_CONTEXT_PERSON`)
- `py -m oregon_sync.tools.context_tool pull` - runs at session start (SessionStart hook); lists new entries, others' first.
- `py -m oregon_sync.tools.context_tool push-entry --type decision --stream documents --slug <slug> --text "..."`
- `py -m oregon_sync.tools.context_tool push status.md` - guarded: refused if someone saved since your pull. Then pull (your
  file is kept, theirs is saved as `status.md.remote`), merge, delete the `.remote` file, push again.
- `py -m oregon_sync.tools.context_tool status` - what is not pushed yet; must be empty before a session ends.
- `py -m oregon_sync.tools.context_tool init --app <path to App> --person <name>` - once per machine, in the folder Claude is
  started from: CLAUDE.md block, SessionStart hook, the two slash commands below.

Never put PHI, patient / document ids, dates of birth, AWS keys or passwords here; the tool refuses them.

## The two prompts (installed by init as `/context-sync` and `/context-update`; paste them if you have no init)

### /context-sync
{{sync_prompt}}

### /context-update
{{update_prompt}}
