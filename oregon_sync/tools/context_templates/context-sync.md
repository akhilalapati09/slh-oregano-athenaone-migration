---
description: Pull the shared Oregon context and bring my local PEND log, handoff and memory up to date
---
Pull and sync the shared Oregon context (person `{{person}}`, local copy `{{local}}`).

1. Run `{{tool}} pull --person {{person}}` from `{{app}}`. If it says "pull skipped", tell me why and stop.
2. List what the other people added or changed since my last pull: each new entry (key, type, stream, one-line gist) and
   each changed summary (`status.md`, `open-items.md`, `rules.md`, `README.md`) with what changed in it.
3. For each item, update my local copies where it is new to them:
   - the PEND-1214 log: add or close the matching PEND line (owner, needed-by date);
   - the 12/16 handoff section 0: add or update the matching row;
   - my Claude memory: add or update the matching note (project facts only, no personal preferences).
   Keep each update minimal and in the style of the file; back up a file to `_history` before its first edit of the day.
4. Report what you changed, file by file. Anything that conflicts with my local version (a different decision, owner,
   date or count, or a `MERGE NEEDED` line from the pull): show both versions and ask me - never choose silently.
5. Do not push anything in this command.
