# Oregon Sync - M0 findings (prerequisites and recon)

Status as of 2026-11-23. Nothing below contains secrets or patient data. `PENDING` = needs the user or a live run on the
client machine; each row says who runs what, where, and what to paste back (counts/metadata only).

## 1. Access and decisions (Task 0.1 Step 1)

| Item | Status | Detail |
|---|---|---|
| (a) Read-only access to the live PM database | CONFIRMED 2026-11-23 | Granted by the user. M2 may proceed on this. |
| (b) PM and EHR passwords in Windows Credential Manager on ONA0067 for unattended runs | CONFIRMED 2026-11-23 | Approved by the user. |
| (c) AWS permissions (deployer-policy additions in Task 3.1 + IAM user `slh-migration-oregano-sync-agent`) | CONFIRMED 2026-11-23 | The user applies them as AWS admin. Not done by this project. |
| PM server name, port, database name, read-only login name, as seen from ONA0067 | PENDING | User reads them from the PM connection on ONA0067 and tells us. Never the password. Port default 1433. Run `preflight.py --pm` (section 4) to prove they work. |
| Extraction window | DEFAULT, PENDING CONFIRMATION | `19:00-06:00` local (plan default `EXTRACT_WINDOW`). User confirms or gives the window the client allows. |

## 2. PM change-detection columns (Step 2) - DONE 2026-11-23 (database name to confirm)

Script: `sql/tools/pm_change_columns.sql` (T-SQL, SELECT only, counts and metadata only).
It creates nothing in the source: no table, temp table or table variable, and no write statement of any kind.
The 11 tables were checked against `etl/sql/10_src_views.sql` and match the plan: PatientProfile, PatientRace, Guarantor,
Employer, PatientContacts, PatientRelationship, PatientInsurance, Appointments, PatientVisit, PatientVisitDiags, PatientVisitProcs
(the other tables in that file - MedLists, DoctorFacility, InsuranceCarriers, ApptType, Language - are lookups, not in scope).

| PENDING | Who / where | Paste back |
|---|---|---|
| Run `pm_change_columns.sql` against `athenapm_oregano` (restored copy) | User, monitor app SQL tab on the box | The 4 result sets as text or screenshot: database name, tables found (expect 11 rows), candidate columns (table, column, type, nullable), row_count and null_count per candidate |

Decision rule to apply to the result: a column is a trustworthy change column only if it is a date/time or rowversion type and
has 0 NULLs (or an explained NULL count). Tables without one, or with unreliable ones, use the row-fingerprint diff (plan D4).

### Result (user run 2026-11-23, counts and metadata only)

Database reported by the script: `Neurology` (expected `athenapm_oregano`) - OPEN: user to confirm which server/database this was
(restored copy under another name, or the live PM).

All 11 tables exist. Every one has `Created` and `LastModified` (`datetime`, `datetime2` on PatientRace), NOT NULL, 0 NULLs:

| Table | Rows | `LastModified` NULLs |
|---|---|---|
| PatientProfile | 98,160 | 0 |
| PatientRace | 2,852 | 0 |
| Guarantor | 97,462 | 0 |
| Employer | 2,104 | 0 |
| PatientContacts | 6,908 | 0 |
| PatientRelationship | 356,327 | 0 |
| PatientInsurance | 159,390 | 0 |
| Appointments | 486,689 | 0 |
| PatientVisit | 396,032 | 0 |
| PatientVisitDiags | 985,250 | 0 |
| PatientVisitProcs | 631,513 | 0 |

No `rowversion`/`timestamp` column on any table. `PatientVisitProcs.AUCDataLastUpdatedDatetime` is 92% NULL - rejected.

Trustworthy change column per table: `LastModified` on all 11 tables (complete, typed, never NULL). Limits: it cannot show
deleted rows, and 0 NULLs does not prove every write path (bulk jobs, interfaces, direct SQL) maintains it.

Decision for M2/M6 (plan D4 stands): the row-fingerprint snapshot diff stays the source of truth for PM changes because it is
the only mechanism that catches deletes (Review Focus 3) and unmaintained timestamps. `LastModified` is used as the optimisation
D4 allows: (1) a cross-check - a row whose fingerprint changed while `LastModified` did not is counted and reported, which tells
us after a few cycles whether the column can be trusted; (2) later, if that count stays 0, hash only rows with
`LastModified >= watermark - overlap` and take the rest from the previous snapshot, with a full-hash cycle weekly.
Sizing: ~3.2 million rows across the 11 tables per full snapshot (PatientVisitDiags 985k is the largest).

## 3. EHR appointment link (Step 3) - script ready, run PENDING

Script: `sql/tools/ehr_appt_link_probe.sql` (Oracle 11g, counts and format masks only). SELECT statements only; it creates nothing in the source.

Known now, from the data dictionary (`etl/meta/emr_dictionary/columns.csv`):
- `ML.APPT` has **no column named like a PM appointment id**. Its columns relevant to linking are `PID`, `APPTDATE`,
  `APPTSTATUS`, `EXTAPPTID`, `DOCID`, `VISITID`.
- `EXTAPPTID` (VARCHAR2(75)) is the only candidate: "a unique ID assigned by the EMR application and used by LinkLogic to match
  on external appointment identifiers". It may be empty, or an EMR-generated value rather than the PM `AppointmentsId`. The probe
  shows its fill rate and format mask; the user compares the mask with the PM `Appointments` key.
- `APPT.DOCID` holds the `DOCUMENT.SDID` of the note created when the patient arrived (0 = none). It is a direct appointment-to-note
  key inside the EHR, independent of the PM. The probe counts how many signed notes are reachable this way.

| PENDING | Who / where | Paste back |
|---|---|---|
| Run `ehr_appt_link_probe.sql` (F5) | User, SQL Developer on ONA0067, connection `cpoemr` | Result grids A1, A2, B1, B2 (all counts, shares and masks - no patient rows) |
| Choose and record the link rule for M5 | Us, after the results | Rule below, to be filled in |

Link rule M5 will use: PENDING. Candidate order once results are in: (1) `EXTAPPTID` equals the PM appointment key, if A1/A2 show
it is filled and the same shape; (2) otherwise same patient + same day with exactly one live appointment (B1 `live_exactly_1_pct`,
by document type in B2), with `APPT.DOCID` as the direct EHR-side tie; (3) otherwise the entry stays patient-level (plan rule).

## 4. Preflight `--pm` (Step 4) - built and unit-tested, live run PENDING

`ehr_bridge/preflight.py --pm` checks, on ONA0067: TCP to the PM server (10 s timeout); the login-encryption state (printed
before the password prompt); login (15 s; password prompted with `getpass`, never on the command line or in the report); then, on
a session set to READ COMMITTED with `LOCK_TIMEOUT` 30 s (queries time out at 60 s, so a read blocked by a PM writer fails with
SQL error 1222 and the session survives); then a 1-row read of each of the 11 tables (Y/N). Output is PASS/FAIL lines only.

What the write-permission line proves: `HAS_PERMS_BY_NAME` returns the login's effective INSERT, UPDATE and DELETE permission
at database scope and, separately, on each of the 11 tables (this catches grants on the `dbo` schema or on a single table, which
the database-scope answer alone misses). It reports PASS only when all 36 answers come back as 0. Any 1 is a FAIL naming the
permission; a missing or NULL answer is a FAIL (UNVERIFIED), never "read-only". It covers the 11 tables the ETL reads and these
three permissions only; it does not prove the login lacks other rights (e.g. EXECUTE on procedures that write, ALTER, or
membership of `db_owner` through a path the function does not reflect) - ask the client's DBA for the login's role list if that
matters.

Driver: `python-tds==1.17.1` (pure Python, `py3-none-any` wheel, no dependencies), pinned in `ehr_bridge/requirements.txt`.

### PM login encryption - PENDING user decision (required before any live `--pm` run)

Read from the python-tds 1.17.1 source (wheel unpacked, not installed): `pytds/__init__.py` lines 235-248,
`pytds/tls.py` lines 7-12 and 144-153, `pytds/tds_session.py` lines 1286-1318.
- TLS is switched on only when `cafile` is passed to `connect`, and it needs `pyOpenSSL`. `pyOpenSSL` is NOT a declared
  dependency of python-tds (the wheel has no `Requires-Dist`) and is not in our requirements. With `cafile` but no `pyOpenSSL`,
  `connect` raises ValueError.
- Without `cafile` the client advertises "encryption not supported": the login packet goes unencrypted (the password is only
  obfuscated by TDS) and so does all traffic. If the server requires encryption (`ENCRYPT_REQ`) the connect fails with
  "Client does not have encryption enabled but it is required by server".
- With `cafile` the whole connection is encrypted (`ENCRYPT_ON`) and the server certificate is verified against that CA file with
  host-name validation on by default. Mandatory TLS = always pass `cafile`. (`enc_login_only` would encrypt only the login; not used.)
- Options: (1) TLS with the client's CA file (`--pm-cafile`): needs `pyOpenSSL` pinned and a CA PEM from the client's DBA.
  (2) Unencrypted (`--pm-allow-unencrypted`): works only if the server does not force encryption; the password and every
  query/result cross the network readable. Recommendation: option 1, since the data is PHI and the path goes over the VPN to a
  client server; use option 2 only if the user accepts it for a test run inside the RDP/VPN. Preflight now prints the state before
  the password prompt and refuses to log in unencrypted unless `--pm-allow-unencrypted` is given.

| PENDING | Who / where | Paste back |
|---|---|---|
| `py -m pip install --user -r requirements.txt` then `python preflight.py --skip-db --pm --pm-server <server> --pm-database <database> --pm-user <login> [--pm-cafile <ca.pem> or --pm-allow-unencrypted]` (after the encryption decision above) | User, ONA0067 (needs the PM server details from section 1) | The saved report text (it contains no patient data) |

## 5. Gates

- M2 depends on 1(a): satisfied.
- M2 also needs the PM connection details (section 1), the encryption decision (section 4) and a green `--pm` run.
- M5 depends on Step 3 results (section 3).
- Step 5: stop here and show this note to the user.
