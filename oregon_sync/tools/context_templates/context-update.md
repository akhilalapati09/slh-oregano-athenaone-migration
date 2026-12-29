---
description: Push what I decided or changed since my last push to the shared Oregon context (after I confirm)
---
Push my changes to the shared Oregon context (person `{{person}}`, local copy `{{local}}`).

1. Run `{{tool}} pull --person {{person}}` from `{{app}}` first, so summaries are current.
2. Gather what I decided or changed since my last push: new or changed PEND-1214 lines, handoff section 0 rows, memory
   notes, and the decisions, findings, status changes and open questions of this session. Leave out anything already in a
   shared entry (check the entries in `{{local}}\entries`).
3. Draft one entry per item: type (decision | finding | status | question), stream (documents | stage3 | pm | clinical |
   general), a short slug, the text, and links (commit, sheet cell, file path - never patient data). A correction names the
   entry it replaces with `--supersedes`.
4. Draft the changes to `status.md` / `open-items.md` (and `rules.md` if a standing rule changed) in `{{local}}`.
5. Show me the full list - entries and summary changes - and wait. Push only after I confirm.
6. Then push each entry: `{{tool}} push-entry --person {{person}} --type <type> --stream <stream> --slug <slug> --file <draft>`
   and each summary: `{{tool}} push <name> --person {{person}}`. If a summary push is refused (changed since pull): pull,
   merge the `.remote` copy with my change, show me the merge, delete the `.remote` file, push again.
7. Finish with `{{tool}} status` and report what was pushed; anything refused by the guard is reported with its code and
   left local.
