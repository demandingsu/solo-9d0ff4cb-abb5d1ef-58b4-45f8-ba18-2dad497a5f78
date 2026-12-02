"""End-to-end tests for measurement rounds（实测轮次 / 中段重走 / 旧轮补报）.

These exercise the real FastAPI app, SQLite file and background worker, and
encode every rule from the task:

* rounds only attach to feasible schedules; round 1 owns every change;
* a new round may start from any round's cue even while reports are incomplete;
* return_cue >= start_cue -> re-measured by the new round; exit_cue < start_cue
  -> the exit cue is marked; everything else inherits the selected round's
  measurement round (root-reference propagation, including late reports);
* reports are whole seconds, accepted only for the round's own items;
  same seconds replay the original record, different seconds are rejected;
* queries by round number show measurement round + seconds, unreported = 待测;
* rows persist in the SQLite file (restart safety is additionally verified by
  the scripts/rounds_demo.sh + a real uvicorn restart).
"""
from __future__ import annotations

import os
import time

import pytest


# Six cues on a roughly realistic axis; the four changes span early/middle/late
# segments so the start-cue classification has every branch.
CUES = [
    {"scheduled_second": 0, "extra_cap": 20},
    {"scheduled_second": 8, "extra_cap": 20},
    {"scheduled_second": 18, "extra_cap": 20},
    {"scheduled_second": 38, "extra_cap": 20},
    {"scheduled_second": 60, "extra_cap": 20},
    {"scheduled_second": 95, "extra_cap": 20},
]
# A: exit1->return2  (fully before start cue 4)
# B: exit2->return4  (return == start 4 -> remeasure; exit before start -> mark)
# C: exit3->return5  (remeasure; exit before start -> mark)
# D: exit4->return6  (remeasure; exit == start -> no mark)
CHANGES = [
    {"actor": "甲", "exit_cue": 1, "return_cue": 2, "duration_seconds": 6},
    {"actor": "乙", "exit_cue": 2, "return_cue": 4, "duration_seconds": 24},
    {"actor": "丙", "exit_cue": 3, "return_cue": 5, "duration_seconds": 20},
    {"actor": "丁", "exit_cue": 4, "return_cue": 6, "duration_seconds": 30},
]


@pytest.fixture(scope="module")
def client_factory(tmp_path_factory):
    tmpdir = tmp_path_factory.mktemp("rounds-db")
    os.environ["REHEARSAL_DB"] = str(tmpdir / "rounds.db")
    os.environ["REHEARSAL_JOB_DELAY"] = "0"
    os.environ["REHEARSAL_POLL_INTERVAL"] = "0.02"

    from fastapi.testclient import TestClient

    from app import database as db
    from app.main import app

    db.init_db()
    with TestClient(app) as c:
        yield c, db


@pytest.fixture()
def client(client_factory):
    c, db = client_factory
    with db.write_lock(), db.connect() as conn:
        conn.execute("DELETE FROM measure_items")
        conn.execute("DELETE FROM measure_rounds")
        conn.execute("DELETE FROM schedule_jobs")
        conn.execute("DELETE FROM changes")
        conn.execute("DELETE FROM cues")
        conn.execute("UPDATE meta SET value='0' WHERE key='data_version'")
        conn.commit()
    yield c


def seed_scenario(client, cues=None, changes=None):
    r = client.put("/api/cues", json={"cues": cues or CUES})
    assert r.status_code == 200, r.text
    ids = []
    for ch in changes if changes is not None else CHANGES:
        r = client.post("/api/changes", json=ch)
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    return ids


def wait_job(client, job_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/api/schedules/{job_id}").json()
        if body["status"] in ("feasible", "infeasible", "failed"):
            return body
        time.sleep(0.03)
    raise AssertionError("schedule job did not finish")


def feasible_schedule(client, **kwargs):
    ids = seed_scenario(client, **kwargs)
    r = client.post("/api/schedules")
    assert r.status_code == 202, r.text
    job = wait_job(client, r.json()["id"])
    assert job["status"] == "feasible", job
    return job, ids


def create_round(client, schedule_id, **body):
    r = client.post(f"/api/schedules/{schedule_id}/rounds", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def get_round(client, schedule_id, round_no):
    r = client.get(f"/api/schedules/{schedule_id}/rounds/{round_no}")
    assert r.status_code == 200, r.text
    return r.json()


def report(client, schedule_id, round_no, change_no, seconds):
    return client.put(
        f"/api/schedules/{schedule_id}/rounds/{round_no}/measurements/{change_no}",
        json={"seconds": seconds},
    )


def by_change(round_view):
    return {item["change_no"]: item for item in round_view["items"]}


# --------------------------------------------------------------------------- #
# gating / validation
# --------------------------------------------------------------------------- #
def test_openapi_exposes_rounds_paths(client):
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    assert "/api/schedules/{schedule_id}/rounds" in paths
    assert "/api/schedules/{schedule_id}/rounds/{round_no}" in paths
    assert (
        "/api/schedules/{schedule_id}/rounds/{round_no}/measurements/{change_no}"
        in paths
    )
    assert "/api/rounds" in paths
    assert client.get("/docs").status_code == 200


def test_rounds_only_for_feasible_schedule_and_404(client):
    r = client.post("/api/schedules/9999/rounds", json={})
    assert r.status_code == 404

    # infeasible schedule cannot host rounds
    client.put(
        "/api/cues",
        json={"cues": [
            {"scheduled_second": 0, "extra_cap": 5},
            {"scheduled_second": 30, "extra_cap": 5},
            {"scheduled_second": 60, "extra_cap": 5},
        ]},
    )
    client.post(
        "/api/changes",
        json={"actor": "A", "exit_cue": 2, "return_cue": 3, "duration_seconds": 40},
    )
    jid = client.post("/api/schedules").json()["id"]
    job = wait_job(client, jid)
    assert job["status"] == "infeasible"
    r = client.post(f"/api/schedules/{jid}/rounds", json={})
    assert r.status_code == 409
    assert "feasible" in r.json()["detail"]


def test_round_creation_validation(client):
    job, ids = feasible_schedule(client)
    sid = job["id"]

    # first round must not name a source round
    r = client.post(f"/api/schedules/{sid}/rounds", json={"source_round_no": 1})
    assert r.status_code == 422

    r1 = create_round(client, sid)
    assert r1["round_no"] == 1
    assert r1["source_round_no"] is None
    assert r1["start_cue"] == 1

    # second round needs a source
    r = client.post(f"/api/schedules/{sid}/rounds", json={"start_cue": 4})
    assert r.status_code == 422
    # unknown source round
    r = client.post(
        f"/api/schedules/{sid}/rounds",
        json={"source_round_no": 99, "start_cue": 4},
    )
    assert r.status_code == 404
    # start cue out of range
    r = client.post(
        f"/api/schedules/{sid}/rounds",
        json={"source_round_no": 1, "start_cue": 99},
    )
    assert r.status_code == 422

    # unknown round number / change number on query/report
    assert client.get(f"/api/schedules/{sid}/rounds/9").status_code == 404
    r = report(client, sid, 1, ids[0] + 999, 10)
    assert r.status_code == 404


# --------------------------------------------------------------------------- #
# first round: every change measured; idempotency / rejection
# --------------------------------------------------------------------------- #
def test_first_round_covers_all_changes_and_report_rules(client):
    job, ids = feasible_schedule(client)
    sid = job["id"]

    r1 = create_round(client, sid)
    assert r1["total_changes"] == 4
    assert r1["responsible_count"] == 4
    assert r1["reported_count"] == 0
    assert r1["pending_count"] == 4
    items = by_change(r1)
    assert set(items) == set(ids)
    for cid in ids:
        it = items[cid]
        assert it["responsible"] is True
        assert it["reused"] is False
        assert it["measurement_round_no"] == 1
        assert it["seconds"] is None
        assert it["status"] == "pending"
        assert it["status_text"] == "待测"

    actuals = {ids[0]: 7, ids[1]: 25, ids[2]: 21, ids[3]: 31}
    for cid, secs in actuals.items():
        r = report(client, sid, 1, cid, secs)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["seconds"] == secs
        assert body["round_no"] == 1
        assert body["replayed"] is False
        assert body["reported_at"]

    view = get_round(client, sid, 1)
    assert view["reported_count"] == 4
    assert view["pending_count"] == 0
    for cid, secs in actuals.items():
        it = by_change(view)[cid]
        assert it["seconds"] == secs
        assert it["status"] == "measured"
        assert it["status_text"] == "已实测"
        assert it["planned_seconds"] == CHANGES[ids.index(cid)]["duration_seconds"]

    # same seconds re-report -> original record, marked replayed
    r = report(client, sid, 1, ids[0], 7)
    assert r.status_code == 200
    assert r.json()["replayed"] is True
    assert r.json()["seconds"] == 7

    # different seconds -> rejected (409), original value untouched
    r = report(client, sid, 1, ids[0], 9)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "已实测为 7 秒" in detail
    assert "退回" in detail
    assert by_change(get_round(client, sid, 1))[ids[0]]["seconds"] == 7

    # fractional / negative whole seconds rejected
    assert report(client, sid, 1, ids[1], 25.5).status_code == 422
    assert report(client, sid, 1, ids[1], -3).status_code == 422


# --------------------------------------------------------------------------- #
# mid-segment re-run classification, exit marker, responsibility guard
# --------------------------------------------------------------------------- #
def test_mid_rerun_classification_markers_and_guards(client):
    job, ids = feasible_schedule(client)
    sid = job["id"]
    a, b, c, d = ids  # A(1->2), B(2->4), C(3->5), D(4->6)

    create_round(client, sid)
    # Round 1 reports B/C/D but deliberately leaves A unreported（未报齐）
    assert report(client, sid, 1, b, 25).status_code == 200
    assert report(client, sid, 1, c, 21).status_code == 200
    assert report(client, sid, 1, d, 31).status_code == 200

    # opening round 2 from round 1 at cue 4 is allowed despite A pending
    r2 = create_round(client, sid, source_round_no=1, start_cue=4)
    assert r2["round_no"] == 2
    assert r2["source_round_no"] == 1
    assert r2["start_cue"] == 4
    assert r2["start_cue_scheduled_second"] == CUES[3]["scheduled_second"]

    items = by_change(r2)

    # A: return cue 2 < start 4 -> inherited from round 1, still pending
    it_a = items[a]
    assert it_a["responsible"] is False
    assert it_a["reused"] is True
    assert it_a["measurement_round_no"] == 1
    assert it_a["seconds"] is None
    assert it_a["status"] == "pending"
    assert it_a["status_text"] == "待测"
    # A's exit cue 1 is also before start 4 -> the exit cue must be marked
    assert it_a["exit_before_start"] is True
    assert "离台提示 #1" in it_a["exit_marker"]

    # B: return == start -> remeasure in round 2; exit 2 < 4 -> marked
    it_b = items[b]
    assert it_b["responsible"] is True
    assert it_b["reused"] is False
    assert it_b["measurement_round_no"] == 2
    assert it_b["seconds"] is None
    assert it_b["exit_before_start"] is True
    assert it_b["exit_cue"] == 2
    assert "离台提示 #2" in it_b["exit_marker"]
    assert "起点提示 #4" in it_b["exit_marker"]

    # C: return 5 >= 4 -> remeasure; exit 3 < 4 -> marked
    it_c = items[c]
    assert it_c["responsible"] is True
    assert it_c["exit_before_start"] is True
    assert "离台提示 #3" in it_c["exit_marker"]

    # D: return 6 >= 4 -> remeasure; exit == start -> no marker
    it_d = items[d]
    assert it_d["responsible"] is True
    assert it_d["exit_before_start"] is False
    assert it_d["exit_marker"] is None

    assert r2["responsible_count"] == 3
    assert r2["pending_count"] == 3

    # report the three round-2 items
    for cid, secs in ((b, 26), (c, 22), (d, 32)):
        assert report(client, sid, 2, cid, secs).status_code == 200
    view2 = get_round(client, sid, 2)
    assert view2["reported_count"] == 3
    assert view2["pending_count"] == 0
    assert by_change(view2)[b]["seconds"] == 26

    # inherited item cannot be reported by the new round
    r = report(client, sid, 2, a, 7)
    assert r.status_code == 409
    assert "第 1 轮" in r.json()["detail"]

    # idempotency / conflict on round-2 own item
    assert report(client, sid, 2, b, 26).json()["replayed"] is True
    r = report(client, sid, 2, b, 27)
    assert r.status_code == 409
    assert by_change(get_round(client, sid, 2))[b]["seconds"] == 26

    # round list + global round list
    rounds = client.get(f"/api/schedules/{sid}/rounds").json()
    assert [r["round_no"] for r in rounds] == [1, 2]
    assert rounds[0]["reported_count"] == 3  # A still missing in round 1
    assert rounds[0]["pending_count"] == 1
    all_rounds = client.get("/api/rounds").json()
    assert any(r["schedule_id"] == sid and r["round_no"] == 2 for r in all_rounds)


# --------------------------------------------------------------------------- #
# old-round late report propagates to every round reusing it (transitive)
# --------------------------------------------------------------------------- #
def test_late_report_propagates_through_lineage(client):
    job, ids = feasible_schedule(client)
    sid = job["id"]
    a, b, c, d = ids

    create_round(client, sid)
    report(client, sid, 1, b, 25)
    report(client, sid, 1, c, 21)
    report(client, sid, 1, d, 31)
    # A (early change) never reported in round 1 yet

    # Round 2 from round 1 at cue 4: A inherits pending from round 1;
    # B/C/D are re-measured by round 2.
    create_round(client, sid, source_round_no=1, start_cue=4)
    report(client, sid, 2, b, 26)
    report(client, sid, 2, c, 22)
    report(client, sid, 2, d, 32)

    # Before the old round supplements A: round 2 shows A 待测 / round 1
    it_a_r2 = by_change(get_round(client, sid, 2))[a]
    assert it_a_r2["seconds"] is None
    assert it_a_r2["measurement_round_no"] == 1
    assert it_a_r2["status"] == "pending"

    # Round 3 opened FROM ROUND 2 at cue 5（从任一轮选提示开新轮）:
    # A (return2<5) -> root round 1; B (return4<5) -> round 2 owns it;
    # C (return5>=5) and D (return6>=5) -> round 3 re-measures.
    r3 = create_round(client, sid, source_round_no=2, start_cue=5)
    items3 = by_change(r3)
    assert items3[a]["responsible"] is False
    assert items3[a]["measurement_round_no"] == 1
    assert items3[a]["seconds"] is None
    assert items3[b]["responsible"] is False
    assert items3[b]["measurement_round_no"] == 2
    assert items3[b]["seconds"] == 26  # already reported in round 2
    assert items3[c]["responsible"] is True
    assert items3[c]["exit_before_start"] is True  # exit 3 < 5
    assert items3[d]["responsible"] is True
    assert items3[d]["exit_before_start"] is True  # exit 4 < 5

    # ---- old round 1 now supplements A's actual seconds（旧轮补报）----
    r = report(client, sid, 1, a, 7)
    assert r.status_code == 200
    assert r.json()["replayed"] is False

    # Round 2 (direct reuse of round 1) sees the late report immediately
    it_a_r2 = by_change(get_round(client, sid, 2))[a]
    assert it_a_r2["seconds"] == 7
    assert it_a_r2["measurement_round_no"] == 1
    assert it_a_r2["status"] == "measured"
    assert it_a_r2["status_text"] == "已实测"

    # Round 3 (transitive reuse via round 2's root link) sees it too
    it_a_r3 = by_change(get_round(client, sid, 3))[a]
    assert it_a_r3["seconds"] == 7
    assert it_a_r3["measurement_round_no"] == 1
    assert it_a_r3["status"] == "measured"

    # Round 3 reports its own two responsible items
    assert report(client, sid, 3, c, 23).status_code == 200
    assert report(client, sid, 3, d, 33).status_code == 200
    view3 = get_round(client, sid, 3)
    assert view3["reported_count"] == 2
    assert by_change(view3)[c]["seconds"] == 23
    assert by_change(view3)[d]["seconds"] == 33

    # Round 1's own view also has A now
    assert by_change(get_round(client, sid, 1))[a]["seconds"] == 7


# --------------------------------------------------------------------------- #
# persistence across connections (process restart is exercised via the demo)
# --------------------------------------------------------------------------- #
def test_measurements_persist_in_sqlite_file(client_factory, client):
    c, db = client_factory
    job, ids = feasible_schedule(c)
    sid = job["id"]
    c.post(f"/api/schedules/{sid}/rounds", json={})
    assert report(c, sid, 1, ids[0], 42).status_code == 200

    # Simulate a restart: fresh connection to the same file + idempotent schema
    db.init_db()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT mr.round_no, mi.change_no, mi.measured_seconds, mi.responsible "
            "FROM measure_items mi JOIN measure_rounds mr ON mr.id = mi.round_id "
            "WHERE mr.schedule_id = ? AND mi.change_no = ?",
            (sid, ids[0]),
        ).fetchone()
        assert row is not None
        assert dict(row)["measured_seconds"] == 42
        assert dict(row)["responsible"] == 1

    # API still serves and accepts reports after "restart"
    view = c.get(f"/api/schedules/{sid}/rounds/1").json()
    assert by_change(view)[ids[0]]["seconds"] == 42
    r = report(c, sid, 1, ids[0], 42)
    assert r.status_code == 200 and r.json()["replayed"] is True
    r = report(c, sid, 1, ids[1], 11)
    assert r.status_code == 200
