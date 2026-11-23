"""Local demo of the Oregon sync app: the REAL agent loop and handlers + the REAL controller service and operator commands,
wired through in-memory queues / object store / state, on synthetic data. No AWS, no database, no network.
The staging load and the ETL are stand-ins, so this shows the flow and the logic, not the real SQL.

    py -B -m oregon_sync.tools.run_local_demo
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from oregon_sync.tests import test_e2e as e2e
from oregon_sync.tools import make_synthetic_source as gen


def show(h: e2e.Harness, title: str) -> None:
    print(f"\n=== {title}")
    for line in h.operator.status(None):
        print("   ", line)


def files(h: e2e.Harness, load_id: str) -> None:
    load = h.state.loads[load_id]
    print(f"    load {load_id}: status={load.status} balanced={load.balanced}")
    for name, rows in sorted(load.files.items()):
        print(f"      {name:45s} {rows:4d} rows")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        ds = gen.build_dataset(1)
        ehr = e2e.DatasetEhr(ds, datetime(2026, 11, 23, 19, 30))
        h = e2e.Harness(Path(tmp), ds, e2e.DatasetPm(ds), ehr)
        print(f"synthetic source: {len(ds.pm['PatientProfile'])} patients, {len(ds.pm['Appointments'])} appointments")

        run = h.controller.start_run(h.manifest_sha256, "migration")
        show(h, f"start-run --phase migration  ->  run {run.run_id}")
        print(f"    commands waiting for the agent: {len(h.queue.inbox) if hasattr(h.queue, 'inbox') else '?'}")
        handled = h.drain_agent()
        print(f"    agent handled {handled} bootstrap commands (ping, list_patients, snapshot_pm, snapshot_ehr_mark)")

        h.pump({"building"})
        show(h, "after extract + verify + staging load  (waiting for the operator's ETL)")
        h.etl(1)
        print("\n    operator: ETL run 1 exported, etl-done --etl-run 1")
        h.pump({"awaiting_approval"})
        show(h, "load built")
        files(h, "L001")
        recon = h.reconciliation("L001")
        print(f"    reconciliation: balanced={recon['balanced']} population={recon['population']}")
        print(f"    documents not uploaded (by reason): {recon['documents']['not_uploaded']}")
        copied = h.operator.approve_load("L001", "Local Demo")
        show(h, f"approve-load L001  ->  {copied} files copied to approved/")

        after = gen.mutate(ds)
        h.agent.pm.dataset = after
        ehr.now += timedelta(days=1)
        ehr.apply(after)
        print("\n--- source changes: 1 new patient, 1 rescheduled appointment, 1 deleted appointment, 1 edited problem ---")
        delta = h.pump({"building"})
        show(h, f"scheduled delta  ->  run {delta.run_id}")
        h.etl(2)
        print("\n    operator: ETL run 2 exported, etl-done --etl-run 2")
        run = h.pump({"awaiting_approval"})
        show(h, "delta load built")
        files(h, run.load_id)
        h.operator.approve_load(run.load_id, "Local Demo")
        show(h, f"approve-load {run.load_id}")

        h.operator.sync_now()
        run = h.pump({"empty", "building"})
        if run.status == "building":
            h.etl(3)
            run = h.pump({"empty"})
        show(h, "sync-now with nothing changed")
        objs = sorted(h.objects.data)
        print(f"\nobject store: {len(objs)} objects; approved files:")
        for key in objs:
            if "/approved/" in key:
                print("   ", key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
