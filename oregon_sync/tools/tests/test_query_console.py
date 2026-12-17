"""Smoke test for the query console window: builds it on synthetic folders with a fake AWS facade and walks the pipeline
(edit + save, build, publish, run). Dialogs are answered by monkeypatching messagebox. Skipped where Tk has no display.
   py -m pytest oregon_sync/tools/tests/test_query_console.py -q"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

tk = pytest.importorskip("tkinter")

from oregon_sync.common import query_pack as qp
from oregon_sync.tools import query_console as ui
from oregon_sync.tools import query_console_core as core
from oregon_sync.tools.tests.test_query_pack_tool import KEY, _queries


class FakeAws:
    bucket, client = "slh-rpa-intg", "migration/Oregon"

    def __init__(self):
        self.live: set[str] = set()
        self.ran: list[tuple[str, str]] = []

    def published(self):
        return set(self.live)

    def publish(self, pack_dir: Path):
        self.live.add(pack_dir.name)
        return ["x"]

    def run_report(self, pack, report, out_dir: Path, wait_s):
        self.ran.append((pack, report))
        if report == "A0":
            raise RuntimeError("A0 failed on the agent: OUTSIDE_WINDOW")
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{report}_x.csv"
        path.write_text("n\n1\n2\n", encoding="utf-8")
        return path

    def health(self, deep, wait_s=90):
        return ["agent RUNNING (version 1, up 0h05m)", "inside the night window: yes"]

    versions = ("2.5.0", "2.6.0")
    updated: list = []

    def agent_versions(self, wait_s=90):
        return self.versions

    def update_agent(self, version):
        self.updated.append(version)
        return [f"agent updated 2.5.0 -> {version} (pip: no)", f"agent restarted: running {version}"]

    published_releases: list = []

    def publish_release(self, release_dir):
        self.published_releases.append(release_dir.name)
        return [f"published {release_dir.name}"]


@pytest.fixture
def app(tmp_path, monkeypatch):
    fake = FakeAws()
    monkeypatch.setattr(core.ConsoleAws, "from_profile", classmethod(lambda cls, p, b: fake))
    for name in ("showinfo", "showerror", "showwarning"):
        monkeypatch.setattr(ui.messagebox, name, lambda *a, **k: None)
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(ui.core, "newest_built_release", lambda folder: None)   # never the real dist folder
    key = tmp_path / "pack.key"
    key.write_text(KEY.hex(), encoding="ascii")
    root = _queries(tmp_path / "q")
    for attempt in range(3):          # Windows Tcl now and then fails to read its own init files when a process makes
        try:                          # several interpreters (tests only; the app makes one)
            window = ui.ConsoleApp(root, tmp_path / "packs", tmp_path / "results", key, tmp_path / "console.json",
                                   core.History(tmp_path / "h.jsonl"))
            break
        except tk.TclError as exc:
            if attempt == 2:
                pytest.skip(f"Tk not usable here: {exc}")
            time.sleep(0.2)
    window.withdraw()
    window.fake = fake
    pump(window, lambda: hasattr(window, "q_stats"))
    yield window
    window.destroy()


def pump(window, until, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        window.update()
        if until():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached")


def test_pipeline_end_to_end(app, tmp_path):
    pump(app, lambda: app.published is not None)
    assert app.q_stats == (3, 3, 0)                                        # 3 files, none in a pack yet

    sql = tmp_path / "q" / "5_ehr_reports" / "Q5_term_values.sql"     # edit + save in the built-in editor
    app.q_tree.selection_set(app._iid(sql))
    pump(app, lambda: app.current_file == sql)
    app.editor.delete("1.0", "end")
    app.editor.insert("1.0", "SELECT 7 AS n FROM DUAL;\n")
    assert app._dirty() and app._save()
    assert sql.read_text(encoding="utf-8") == "SELECT 7 AS n FROM DUAL;\n"

    app.daytime = {"A0"}
    app._build_pack()                                                    # build
    version = app.version_var.get()
    assert [p.version for p in app.local] and app.local[0].daytime == ("A0",) and app.q_stats[1] == 0
    built = app.local[0].version
    manifest = qp.parse_manifest((tmp_path / "packs" / built / qp.MANIFEST).read_bytes())
    assert {q.id for q in manifest.queries if q.heavy} == {"Q5"}           # same heavy list as the command line

    app.pack_tree.selection_set(built)                                   # publish
    app._publish()
    pump(app, lambda: app.published == {built})
    assert app.run_pack_var.get() == built and version != built

    app.report_tree.selection_set(("Q5", "A0"))                          # run: one ok, one failed, both reported
    app._run()
    pump(app, lambda: "run" not in app.busy and all(r["status"] in ("done",) or r["status"].startswith("failed")
                                                     for r in app.runs))
    status = {r["report"]: r["status"] for r in app.runs}
    assert status["Q5"] == "done" and "OUTSIDE_WINDOW" in status["A0"]
    assert next(r for r in app.runs if r["report"] == "Q5")["rows"] == 2
    kinds = [r["kind"] for r in app.history.read()]
    assert kinds.count("run_report") == 2 and "publish" in kinds and "build" in kinds


def test_health_light(app):
    app._health(True)
    pump(app, lambda: app.health_state == "ok")
    assert app.in_window is True and app.health_lbl.cget("text") == "Agent: running"


def test_refuses_saving_a_failing_query_when_declined(app, tmp_path, monkeypatch):
    sql = tmp_path / "q" / "5_ehr_reports" / "Q5_term_values.sql"
    before = sql.read_text(encoding="utf-8")
    app.q_tree.selection_set(app._iid(sql))
    pump(app, lambda: app.current_file == sql)
    app.editor.delete("1.0", "end")
    app.editor.insert("1.0", "DELETE FROM ML.PERSON;")
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda *a, **k: False)
    assert app._save() is False and sql.read_text(encoding="utf-8") == before


def test_console_logo_is_its_own_square_icon():
    pytest.importorskip("PIL")
    for size in (16, 32, 64):
        img = ui.console_logo(size)
        assert img.size == (size, size) and img.mode == "RGBA"
        assert img.getpixel((0, 0))[3] == 0 and img.getpixel((size // 2, size // 2))[3] == 255   # rounded tile, solid middle


def test_update_agent_restarts_it_on_the_latest_release_after_a_yes(app, monkeypatch):
    app.fake.updated = []
    asked = []
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda title, msg, **k: asked.append(msg) or True)
    app._update_agent()
    pump(app, lambda: app.fake.updated and app.health_state == "ok")
    assert app.fake.updated == ["2.6.0"] and "2.5.0" in asked[0] and "2.6.0" in asked[0]
    assert app.health_lbl.cget("text") == "Agent: running 2.6.0"


def test_update_agent_does_nothing_when_the_agent_already_runs_the_latest(app, monkeypatch):
    app.fake.updated, app.fake.versions = [], ("2.6.0", "2.6.0")
    told = []
    monkeypatch.setattr(ui.messagebox, "showinfo", lambda title, msg, **k: told.append(msg))
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda *a, **k: pytest.fail("nothing to update"))
    app._update_agent()
    pump(app, lambda: told)
    assert "already runs 2.6.0" in told[0] and app.fake.updated == []



def test_update_agent_publishes_a_built_release_then_updates_in_one_go(app, monkeypatch):
    app.fake.updated, app.fake.versions, app.fake.published_releases = [], ("2.5.0", "2.5.0"), []
    monkeypatch.setattr(ui.core, "newest_built_release", lambda folder: "2.6.0")
    asked = []
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda title, msg, **k: asked.append(msg) or True)
    app._update_agent()
    pump(app, lambda: app.fake.updated and app.health_state == "ok")
    assert "Publish 2.6.0" in asked[0] and app.fake.published_releases == ["2.6.0"] and app.fake.updated == ["2.6.0"]
    assert app.health_lbl.cget("text") == "Agent: running 2.6.0"


def test_update_agent_declined_publishes_nothing(app, monkeypatch):
    app.fake.updated, app.fake.versions, app.fake.published_releases = [], ("2.5.0", "2.5.0"), []
    monkeypatch.setattr(ui.core, "newest_built_release", lambda folder: "2.6.0")
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda *a, **k: False)
    app._update_agent()
    pump(app, lambda: "health" not in app.busy)
    assert app.fake.published_releases == [] and app.fake.updated == []
