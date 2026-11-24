# Oregon Sync - client agent workflow (UML)

The agent is the only part installed on the client machine (ONA0067). It reads the PM and EHR databases read-only
(SELECT statements only), and talks to AWS over outbound HTTPS to SQS and S3 only. Diagrams are Mermaid: they render in
VS Code (Markdown preview with the Mermaid extension), GitHub, and <https://mermaid.live>.

Code: `oregon_sync/agent/` (`main.py`, `loop.py`, `handlers.py`, `uploader.py`, `journal.py`, `sources/`).

## 1. Component view - what runs where

```mermaid
flowchart LR
  subgraph CLIENT["Client network - ONA0067 (RDP session, no admin)"]
    direction TB
    AG["Sync agent<br/>python -m oregon_sync.agent.main run"]
    CFG[("agent_config.json<br/>.env.config (secrets)")]
    ST[("%LOCALAPPDATA%\\oregon_sync<br/>journal.jsonl - agent.log<br/>agent.lock - STOP - work\\")]
    PM[("PM - athenaPractice<br/>SQL Server (read-only)")]
    EHR[("EHR - athenaFlow<br/>Oracle 11g (read-only)")]
    DOCS[("Document drop folder<br/>+ metadata.csv")]
    AG --- CFG
    AG --- ST
    AG -- "SELECT only" --> PM
    AG -- "SELECT only<br/>read-only transaction" --> EHR
    AG -- "read files" --> DOCS
  end

  subgraph AWS["AWS us-east-1 (ours)"]
    direction TB
    CQ[["SQS command queue"]]
    RQ[["SQS result queue"]]
    S3[("S3 bucket<br/>oregano/sync/...")]
    CTRL["Controller (ECS)"]
    CTRL -- "commands" --> CQ
    RQ -- "results" --> CTRL
    CTRL -- "verify size + SHA-256" --> S3
  end

  AG -- "1. long-poll (443 outbound)" --> CQ
  AG -- "2. PutObject only<br/>(no read, list or delete)" --> S3
  AG -- "3. result: counts, codes,<br/>S3 keys, hashes" --> RQ
```

Nothing in AWS connects into the client network: every arrow from the agent is outbound.

## 2. Sequence - one command from receipt to result

```mermaid
sequenceDiagram
  autonumber
  participant C as Controller (ECS)
  participant CQ as SQS command queue
  participant A as Agent loop
  participant J as Journal (disk)
  participant H as Command handler
  participant DB as PM / EHR / drop folder
  participant S3 as S3
  participant RQ as SQS result queue

  C->>CQ: send Command (id, run, kind, params)
  A->>CQ: receive (long poll 20 s, 1 message)
  CQ-->>A: message
  A->>A: decode + validate (version, kind, fields)
  A->>J: seen this command_id?
  J-->>A: no

  par heartbeat every 60 s while the handler runs
    A->>CQ: extend visibility (900 s)
  and handler
    A->>H: handler(command, ctx)
    H->>H: validate params, check extraction window
    H->>DB: SELECT (ids as bind parameters)
    DB-->>H: rows (streamed)
    H->>H: write gzip CSV in fresh work dir, SHA-256
    H->>S3: PutObject with SHA-256 checksum
    S3-->>H: ok
    H->>H: delete work dir (always)
    H-->>A: Result (status, counts, artifacts)
  end

  A->>J: append result (fsync)
  A->>RQ: send Result
  A->>CQ: delete message
  RQ-->>C: Result
  C->>S3: HeadObject - verify size + SHA-256
```

Order on success is always **journal -> send result -> delete message**. A crash at any point leaves the message in the
queue; on redelivery the journal answers it without running the work again.

## 3. Activity - what the loop does with each message

```mermaid
flowchart TD
  S([run_once]) --> R{receive message}
  R -- "none" --> IDLE([idle])
  R -- "network / throttling / expired credentials" --> TR([transient: keep message,<br/>back off 2^n s + jitter, max 300 s])
  R -- "message" --> D{decodes and validates?}

  D -- "no" --> RJ1["send failed result if ids readable<br/>delete message"] --> REJ([rejected])
  D -- "yes" --> JN{command_id in journal?}

  JN -- "yes" --> RP["resend journaled result<br/>delete message"] --> REPL([replayed])
  JN -- "no" --> K{handler registered<br/>for this kind?}

  K -- "no" --> F1["failed result BAD_PARAMS"] --> W
  K -- "yes" --> X["run handler<br/>(heartbeat thread extends visibility)"]

  X -- "ok / partial" --> W["journal result"]
  X -- "bad params, outside window,<br/>query failed, manifest changed" --> F2["failed result with reason code"] --> W
  X -- "unexpected exception" --> F3["failed result with<br/>exception class name only"] --> W
  X -- "transient fault<br/>(connection, timeout, throttle)" --> TR

  W --> SND["send result"]
  SND -- "transient fault" --> TR
  SND --> DEL["delete message"] --> DONE([done])
```

`transient` never journals and never deletes: the same command is retried from the queue.

## 4. Commands the agent understands

```mermaid
flowchart LR
  REG{{"REGISTRY<br/>(one handler per kind)"}}
  REG --> P["ping<br/>version, free disk"]
  REG --> LP["list_patients<br/>patients.csv.gz -> S3"]
  REG --> SP["snapshot_pm<br/>row fingerprints per table -> S3"]
  REG --> SE["snapshot_ehr_mark<br/>EHR server time (watermark)"]
  REG --> CE["changed_ehr<br/>patients changed since watermark"]
  REG --> XP["extract_pm<br/>12 tables for <= 500 patients -> S3"]
  REG --> XE["extract_ehr<br/>segments S00-S09 for <= 500 patients -> S3"]
  REG --> XA["extract_attachments<br/>documents + attachments.csv.gz -> S3"]

  XP -. "window 19:00-06:00<br/>unless phase = delta" .- WIN[(extraction window)]
  XE -.- WIN
  XA -.- WIN
```

## 5. State - agent process lifecycle

```mermaid
stateDiagram-v2
  [*] --> Installed: setup.cmd (pip install)
  Installed --> Configured: 1_set_secrets.cmd + agent_config.json
  Configured --> Checked: 2_check.cmd - all PASS
  Configured --> Configured: any FAIL - fix and re-check
  Checked --> Scheduled: 3_install_task.cmd (logon task, Run-key fallback)

  Scheduled --> Starting: user logs on / task run
  Starting --> Refused: STOP file present
  Starting --> Refused: another agent holds agent.lock
  Starting --> Refused: config or secrets unreadable (exit 2)
  Refused --> [*]

  Starting --> Polling: lock taken, logging on
  Polling --> Working: command received
  Working --> Polling: result journaled, sent, message deleted
  Polling --> BackingOff: transient fault
  Working --> BackingOff: transient fault
  BackingOff --> Polling: after 2^n s + jitter (max 300 s)

  Polling --> Stopped: STOP file appears (4_stop.cmd)
  Polling --> Stopped: user signs out of Windows
  Stopped --> Starting: STOP deleted + next logon
  Stopped --> [*]: 5_uninstall.cmd
```

Disconnecting RDP keeps the agent running; signing out stops it. While it is stopped, commands wait in the queue and the
controller marks the run `agent_unavailable` after two hours without results.
