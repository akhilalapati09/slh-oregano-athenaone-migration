## Oregon shared context (written by `context_tool init`; change the template, not this block)
I am `{{person}}`. The shared team context lives in S3 and on disk at `{{local}}`; the SessionStart hook pulls it before the
first message (if AWS is unreachable it says so and we work from the local copy). Run the tool from `{{app}}`.

- **At start** read `{{local}}\README.md`, `rules.md`, `status.md`, `open-items.md` and the new entries the pull listed.
  A `MERGE NEEDED` line means a summary changed on both sides: merge `<name>.remote` into `<name>` with me, never choose
  silently.
- **Record every decision, finding, status change or open question when it is made**, one entry each:
  `{{tool}} push-entry --person {{person}} --type <type> --stream <stream> --slug <short-name> --text "..."`
  with type decision | finding | status | question and stream documents | stage3 | pm | clinical | general
  (or `--file note.md`; `--link` for a commit, sheet cell or file path; `--supersedes <entry key>` to correct an entry -
  entries are never edited).
- **Summaries** (`status.md`, `open-items.md`, `rules.md`, `README.md`): edit in `{{local}}`, then
  `{{tool}} push <name> --person {{person}}`. Refused with `CONTEXT_CHANGED_SINCE_PULL` = someone saved since my pull: run
  `pull`, merge the `.remote` copy, delete it, push again. Never a blind overwrite.
- **Before ending** the session `{{tool}} status` must say "nothing to push".
- Never put PHI, patient / document ids, dates of birth, AWS keys or passwords in the context; the tool refuses them. Counts,
  client staff names and decisions are fine.
- `/context-sync` pulls and brings my local PEND / handoff / memory up to date; `/context-update` pushes my changes after I
  confirm the list.
