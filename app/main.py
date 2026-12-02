"""FastAPI application: rehearsal cue / costume-change scheduling API."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from . import database as db
from . import rounds as rounds_svc
from .models import (
    ChangeIn,
    ChangeOut,
    CueBulkIn,
    CueOut,
    DurationPatch,
    MAX_CHANGES,
    MeasurementOut,
    MeasurementIn,
    RoundOut,
    RoundCreateIn,
    RoundSummaryOut,
    ScheduleJobOut,
)
from .worker import start_worker


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    start_worker()
    yield


app = FastAPI(
    title="排练调度 API",
    description=(
        "舞台提示补时与单人服装助理换装调度。可在最多三个提示前加整秒补时"
        "（每处上限 0-20 秒），补时顺延该提示及后续提示；最多登记六次换装，"
        "返回总补时最少的安排与每次换装的起止秒；排程期间时长更新会被自动纳入，"
        "结果发出后数据再变则标记 stale 并提示重排。\n\n"
        "**实测轮次（中段重走）**：在有解排程下可加多个实测轮次，各轮共用该排程"
        "保存的提示与换装。首轮全部换装都要实测；舞监可从任一轮选起点提示开新轮"
        "（未报齐也能开）：返场在起点或之后的换装归新轮重测，离台在起点前会标出"
        "离台提示；其余换装沿用选中轮次的测量轮号，原轮补报后所有沿用轮次即时可查。"
        "实测按（轮号, 换装号）填报整秒，同秒重报返回原记录、异秒退回；数据持久化"
        "在 SQLite 卷中，重启后仍可填报与查询。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


@app.exception_handler(rounds_svc.RoundError)
async def _round_error_handler(request: Request, exc: rounds_svc.RoundError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _validate_cue_refs(conn, exit_cue: int, return_cue: int) -> None:
    n_cues = len(db.list_cues(conn))
    if n_cues == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="尚未设置舞台提示，请先调用 PUT /api/cues。",
        )
    for label, value in (("exit_cue", exit_cue), ("return_cue", return_cue)):
        if not 1 <= value <= n_cues:
            raise HTTPException(
                status_code=422,
                detail=f"{label}={value} 超出提示号范围 1..{n_cues}。",
            )
    if exit_cue >= return_cue:
        raise HTTPException(
            status_code=422,
            detail="return_cue 必须晚于 exit_cue（换装发生在两个不同提示之间）。",
        )


def _job_to_out(row: dict) -> ScheduleJobOut:
    current_version = db.get_version(db.connect())
    stale = current_version != row["input_version"]
    hint = None
    if row["status"] in ("pending", "running") and stale:
        hint = (
            f"排程期间数据已更新（版本 {row['input_version']} → "
            f"{current_version}），完成时将自动按最新时长计算。"
        )
    elif row["status"] in ("feasible", "infeasible") and stale:
        hint = (
            f"本结果基于版本 {row['input_version']} 的数据，当前版本为 "
            f"{current_version}，时长或提示已变化；请调用 POST /api/schedules 重新排程。"
        )
    return ScheduleJobOut(
        id=row["id"],
        status=row["status"],
        stale=stale,
        current_version=current_version,
        input_version=row["input_version"],
        total_extra=row["total_extra"],
        extras=json.loads(row["extras_json"]) if row["extras_json"] else [],
        timeline=json.loads(row["timeline_json"]) if row["timeline_json"] else [],
        assignments=(
            json.loads(row["assignments_json"]) if row["assignments_json"] else []
        ),
        permutation=(
            json.loads(row["permutation_json"]) if row["permutation_json"] else []
        ),
        reasons=json.loads(row["reasons_json"]) if row["reasons_json"] else [],
        error=row["error"],
        created_at=row["created_at"],
        finished_at=row["finished_at"],
        hint=hint,
    )


# --------------------------------------------------------------------------- #
# cues
# --------------------------------------------------------------------------- #
@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "rehearsal-scheduler",
        "docs": "/docs",
        "rules": {
            "max_extra_points": 3,
            "per_cue_cap_max": 20,
            "max_changes": MAX_CHANGES,
            "extra_unit": "whole seconds",
            "measurement_rounds": "feasible schedules only; round 1 measures every change; "
            "later rounds re-measure changes whose return_cue >= start_cue and inherit "
            "the rest from the selected round",
        },
    }


@app.get("/api/cues", response_model=list[CueOut], tags=["cues"])
def get_cues() -> list[dict]:
    with db.connect() as conn:
        return db.list_cues(conn)


@app.put("/api/cues", response_model=list[CueOut], tags=["cues"])
def put_cues(payload: CueBulkIn) -> list[dict]:
    """整套替换舞台提示（提示号按顺序为 1..n）。"""
    with db.write_lock(), db.connect() as conn:
        changes = db.list_changes(conn)
        n_new = len(payload.cues)
        for ch in changes:
            if not (1 <= ch["exit_cue"] <= n_new and 1 <= ch["return_cue"] <= n_new):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"换装 #{ch['id']} 引用的提示号超出新提示集范围 1..{n_new}，"
                        "请先调整或删除该换装记录。"
                    ),
                )
            if ch["exit_cue"] >= ch["return_cue"]:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"换装 #{ch['id']} 的 return_cue 必须晚于 exit_cue。",
                )
        rows = db.replace_cues(
            conn,
            [
                {
                    "scheduled_second": c.scheduled_second,
                    "extra_cap": c.extra_cap,
                }
                for c in payload.cues
            ],
        )
        conn.commit()
        return rows


# --------------------------------------------------------------------------- #
# changes
# --------------------------------------------------------------------------- #
@app.get("/api/changes", response_model=list[ChangeOut], tags=["changes"])
def get_changes() -> list[dict]:
    with db.connect() as conn:
        return db.list_changes(conn)


@app.post(
    "/api/changes",
    response_model=ChangeOut,
    status_code=status.HTTP_201_CREATED,
    tags=["changes"],
)
def post_change(payload: ChangeIn) -> dict:
    with db.write_lock(), db.connect() as conn:
        if db.count_changes(conn) >= MAX_CHANGES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"最多登记 {MAX_CHANGES} 次换装。",
            )
        _validate_cue_refs(conn, payload.exit_cue, payload.return_cue)
        row = db.insert_change(conn, payload.model_dump())
        conn.commit()
        return row


@app.patch("/api/changes/{change_id}", response_model=ChangeOut, tags=["changes"])
def patch_change(change_id: int, payload: DurationPatch) -> dict:
    """更新试穿时长（整秒）。排程期间照常允许，版本号随之递增。"""
    with db.write_lock(), db.connect() as conn:
        if db.get_change(conn, change_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"换装 #{change_id} 不存在。",
            )
        row = db.update_duration(conn, change_id, payload.duration_seconds)
        conn.commit()
        return row


@app.delete("/api/changes/{change_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["changes"])
def remove_change(change_id: int) -> None:
    with db.write_lock(), db.connect() as conn:
        if db.get_change(conn, change_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"换装 #{change_id} 不存在。",
            )
        db.delete_change(conn, change_id)
        conn.commit()


# --------------------------------------------------------------------------- #
# schedules (asynchronous jobs)
# --------------------------------------------------------------------------- #
@app.post(
    "/api/schedules",
    response_model=ScheduleJobOut,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["schedules"],
)
def create_schedule() -> dict:
    """提交一次排程请求；后台 worker 计算最小总补时安排。"""
    with db.write_lock(), db.connect() as conn:
        cues = db.list_cues(conn)
        if not cues:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="尚未设置舞台提示，请先调用 PUT /api/cues。",
            )
        changes = db.list_changes(conn)
        version = db.get_version(conn)
        snapshot = json.dumps(
            {"version": version, "cues": cues, "changes": changes},
            ensure_ascii=False,
        )
        job_id = db.create_job(conn, version, snapshot)
        conn.commit()
        row = db.get_job(conn, job_id)
    assert row is not None
    return _job_to_out(row)


@app.get("/api/schedules", tags=["schedules"])
def list_schedules() -> list[dict]:
    with db.connect() as conn:
        return db.list_jobs(conn)


@app.get("/api/schedules/{job_id}", response_model=ScheduleJobOut, tags=["schedules"])
def get_schedule(job_id: int) -> ScheduleJobOut:
    with db.connect() as conn:
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"排程任务 #{job_id} 不存在。",
            )
    return _job_to_out(row)


# --------------------------------------------------------------------------- #
# measurement rounds（实测轮次：中段重走沿用前段换装实测）
# --------------------------------------------------------------------------- #
@app.get("/api/rounds", response_model=list[RoundSummaryOut], tags=["rounds"])
def list_all_rounds() -> list[dict]:
    """列出所有排程下的实测轮次（含各轮负责/已报/待测计数）。"""
    with db.connect() as conn:
        return rounds_svc.list_all_round_summaries(conn)


@app.get(
    "/api/schedules/{schedule_id}/rounds",
    response_model=list[RoundSummaryOut],
    tags=["rounds"],
)
def list_rounds(schedule_id: int) -> list[dict]:
    """列出某份排程下的全部实测轮次（按轮号升序）。"""
    with db.connect() as conn:
        return rounds_svc.list_round_summaries(conn, schedule_id)


@app.post(
    "/api/schedules/{schedule_id}/rounds",
    response_model=RoundOut,
    status_code=status.HTTP_201_CREATED,
    tags=["rounds"],
    summary="给有解排程加一轮实测（首轮全测；其后按起点分类重测/沿用）",
)
def create_round(schedule_id: int, payload: RoundCreateIn) -> dict:
    """创建实测轮次。

    - 第 1 轮：请求体留空或只给 ``start_cue=1``；排程保存的每次换装都由首轮
      负责实测。
    - 第 2 轮起：传 ``source_round_no``（舞监选中的轮次）与 ``start_cue``
      （从该轮提示中选的中段起点提示号；省略时沿用选中轮的起点）。即使选中轮
      实测未报齐也允许创建。
    - 返场提示 ``return_cue >= start_cue`` 的换装归新轮重测；离台提示
      ``exit_cue < start_cue`` 时返回项里带 ``exit_marker`` 标出离台提示。
      其余换装沿用选中轮次的根测量轮号，原轮补报后本侧自动可见。
    """
    with db.write_lock(), db.connect() as conn:
        round_id = rounds_svc.create_round(
            conn,
            schedule_id,
            payload.start_cue,
            payload.source_round_no,
        )
        conn.commit()
        view = rounds_svc.build_round_view(conn, round_id)
    return view


@app.get(
    "/api/schedules/{schedule_id}/rounds/{round_no}",
    response_model=RoundOut,
    tags=["rounds"],
    summary="凭轮号查每次换装的测量轮次与秒数（未报标为待测）",
)
def get_round(schedule_id: int, round_no: int) -> dict:
    """返回一轮的完整测量视图。

    每个换装项给出 ``measurement_round_no``（实测所属轮号）、``seconds``
    （实测整秒；未报为 null）与 ``status``/``status_text``（pending/待测）。
    沿用项的秒数实时解析自根测量轮，原轮补报后立即反映。
    """
    with db.connect() as conn:
        return rounds_svc.get_round_by_no_view(conn, schedule_id, round_no)


@app.put(
    "/api/schedules/{schedule_id}/rounds/{round_no}/measurements/{change_no}",
    response_model=MeasurementOut,
    tags=["rounds"],
    summary="按轮号+换装号填报实测整秒（同秒重报返回原记录，异秒退回）",
)
def report_round_measurement(
    schedule_id: int,
    round_no: int,
    change_no: int,
    payload: MeasurementIn,
) -> MeasurementOut:
    """填报一次换装的实测整秒。

    只接受该轮负责测量的换装；对沿用项（非本轮负责）返回 409 并指明应去哪个
    轮补报。同一（轮, 换装）首次填报后固化：相同秒数重报返回原记录
    （``replayed=true``），不同秒数返回 409 且原记录不变。
    """
    with db.write_lock(), db.connect() as conn:
        result = rounds_svc.report_measurement(
            conn,
            schedule_id,
            round_no,
            change_no,
            payload.seconds,
        )
        conn.commit()
        item = result["item"]
        owning_round = result["round"]
        return MeasurementOut(
            schedule_id=schedule_id,
            round_no=int(owning_round["round_no"]),
            change_no=int(item["change_no"]),
            actor=item["actor"],
            seconds=int(item["measured_seconds"]),
            reported_at=item["reported_at"],
            replayed=bool(result["replayed"]),
        )
