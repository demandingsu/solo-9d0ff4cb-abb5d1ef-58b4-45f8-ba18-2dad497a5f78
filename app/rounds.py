"""Measurement rounds for a feasible schedule（实测轮次业务层）。

场景
----
联排从中段某个起点提示 ``start_cue`` 重走时，舞监在一份**有解排程**保存的
提示与换装集合上建立实测轮次。各轮都使用该排程快照里保存的同一套提示和换装，
轮号在同一排程内从 1 递增。

规则（与需求逐条对应）
----------------------
1. 第 1 轮是全段首测：排程保存的每一次换装都由第 1 轮负责实测。
2. 舞监可从任意一轮选定一个起点提示开新轮；即使选中轮（或任何轮）的实测
   尚未报齐，也允许开新轮（不做完整性门槛）。
3. 开第 k 轮（k >= 2）时按换装的返场提示分类：
   - ``return_cue >= start_cue``（返场在起点或之后）：归新轮负责重测，
     测量记录落在新轮自己的测量项上；若同时 ``exit_cue < start_cue``
     （离台在起点前），视图中用 ``exit_marker`` 明确标出离台提示号。
   - 其余换装（``return_cue < start_cue``，整段都在起点之前）：新轮不重测，
     沿用选中轮次中该换装的**根测量轮号**。沿用项只保存指向根测量项的
     引用；原轮（根轮）补报后，所有沿用它的轮次在查询时立即能读到秒数。
4. 填报按（轮号, 换装号）+ 整秒进行，只接受该轮负责测的项目。首次填报后
   记录不可改：相同秒数重报返回原记录（``replayed=True``），秒数不同则
   抛 :class:`RoundError`（HTTP 409）退回，原值保留。
5. 凭轮号查询时，每次换装都返回其测量轮次号与秒数；未报的 ``seconds=None``
   且 ``status="pending"`` / ``status_text="待测"``。

所有数据落在 SQLite（compose 命名卷），进程重启后照常填报与查询。
"""
from __future__ import annotations

import json
from typing import Any

from . import database as db


class RoundError(Exception):
    """业务校验错误；由 main 层映射为对应 HTTP 状态码。"""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


PENDING = "pending"
MEASURED = "measured"


# --------------------------------------------------------------------------- #
# snapshot helpers
# --------------------------------------------------------------------------- #
def _snapshot_dict(job: dict[str, Any]) -> dict[str, Any]:
    raw = job.get("snapshot_json")
    if not raw:
        raise RoundError(
            409,
            f"排程 #{job['id']} 未保存提示与换装快照，无法添加实测轮次。",
        )
    try:
        snap = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise RoundError(409, f"排程 #{job['id']} 的快照已损坏，无法添加实测轮次。") from None
    if not isinstance(snap, dict):
        raise RoundError(409, f"排程 #{job['id']} 的快照格式不正确，无法添加实测轮次。")
    return snap


def get_feasible_job(conn: Any, schedule_id: int) -> dict[str, Any]:
    job = db.get_job(conn, schedule_id)
    if job is None:
        raise RoundError(404, f"排程 #{schedule_id} 不存在。")
    if job["status"] != "feasible":
        raise RoundError(
            409,
            f"排程 #{schedule_id} 当前状态为 {job['status']}；"
            "只有有解（feasible）排程才能添加实测轮次。",
        )
    return job


def _cue_count(snap: dict[str, Any]) -> int:
    return len(snap.get("cues") or [])


def _planned_map(snap: dict[str, Any]) -> dict[int, int | None]:
    out: dict[int, int | None] = {}
    for ch in snap.get("changes") or []:
        out[int(ch["id"])] = ch.get("duration_seconds")
    return out


# --------------------------------------------------------------------------- #
# create rounds
# --------------------------------------------------------------------------- #
def create_round(
    conn: Any,
    schedule_id: int,
    start_cue: int | None,
    source_round_no: int | None,
) -> int:
    """Create the next round under ``schedule_id`` and its per-change items.

    Returns the new round's internal id. The caller owns the transaction
    commit.
    """
    job = get_feasible_job(conn, schedule_id)
    snap = _snapshot_dict(job)
    cues = snap.get("cues") or []
    changes = snap.get("changes") or []
    n_cues = len(cues)
    if n_cues == 0:
        raise RoundError(409, f"排程 #{schedule_id} 保存的提示为空，无法添加实测轮次。")

    existing = db.list_rounds(conn, schedule_id)
    round_no = len(existing) + 1

    if round_no == 1:
        # 首轮：全段首测，所有换装都由本轮负责。
        if source_round_no is not None:
            raise RoundError(
                422,
                "第 1 轮是首轮全段实测，没有可选中的轮次；创建首轮时请省略 source_round_no。",
            )
        start = 1 if start_cue is None else start_cue
        source_round_id: int | None = None
    else:
        if source_round_no is None:
            raise RoundError(
                422,
                "从中段重走开新轮必须指定 source_round_no（舞监从哪一轮选择的起点提示）。",
            )
        source = db.get_round_by_no(conn, schedule_id, source_round_no)
        if source is None:
            raise RoundError(
                404,
                f"排程 #{schedule_id} 下不存在第 {source_round_no} 轮，无法从该轮开新轮。",
            )
        # 未显式给起点时沿用选中轮的起点，方便“同起点再走一轮”。
        start = source["start_cue"] if start_cue is None else start_cue
        source_round_id = source["id"]

    if not isinstance(start, int) or start < 1 or start > n_cues:
        raise RoundError(
            422,
            f"起点提示号 start_cue={start} 超出该排程保存的提示号范围 1..{n_cues}。",
        )

    round_id = db.insert_round(
        conn,
        schedule_id=schedule_id,
        round_no=round_no,
        source_round_id=source_round_id,
        start_cue=start,
    )

    for ch in changes:
        change_no = int(ch["id"])
        exit_cue = int(ch["exit_cue"])
        return_cue = int(ch["return_cue"])
        actor = str(ch.get("actor") or "")

        if round_no == 1:
            # 规则 1：首轮的换装都要实测。
            db.insert_item(
                conn,
                round_id=round_id,
                schedule_id=schedule_id,
                change_no=change_no,
                actor=actor,
                exit_cue=exit_cue,
                return_cue=return_cue,
                responsible=True,
                owner_item_id=None,
            )
            continue

        assert source_round_id is not None
        if return_cue >= start:
            # 规则 3a：返场在起点或之后 → 归新轮重测（本轮持有自己的测量记录）。
            db.insert_item(
                conn,
                round_id=round_id,
                schedule_id=schedule_id,
                change_no=change_no,
                actor=actor,
                exit_cue=exit_cue,
                return_cue=return_cue,
                responsible=True,
                owner_item_id=None,
            )
        else:
            # 规则 3b/4：其余换装沿用选中轮次里的测量轮号；解析到根测量项，
            # 使“原轮补报”能沿引用链直接传播到所有沿用轮次。
            source_item = db.get_item(conn, source_round_id, change_no)
            if source_item is None:
                raise RoundError(
                    500,
                    f"选中轮次第 {source_round_no} 轮缺少换装 #{change_no} 的测量项。",
                )
            if source_item["responsible"] == 1:
                owner_item_id = source_item["id"]
            else:
                owner_item_id = source_item["owner_item_id"]
            if not owner_item_id:
                raise RoundError(
                    500,
                    f"换装 #{change_no} 在选中轮次（第 {source_round_no} 轮）中"
                    "没有可沿用的根测量记录。",
                )
            db.insert_item(
                conn,
                round_id=round_id,
                schedule_id=schedule_id,
                change_no=change_no,
                actor=actor,
                exit_cue=exit_cue,
                return_cue=return_cue,
                responsible=False,
                owner_item_id=int(owner_item_id),
            )

    return round_id


# --------------------------------------------------------------------------- #
# query views
# --------------------------------------------------------------------------- #
def _source_round_no(conn: Any, rnd: dict[str, Any]) -> int | None:
    if rnd["source_round_id"] is None:
        return None
    src = db.get_round(conn, rnd["source_round_id"])
    return int(src["round_no"]) if src else None


def _summary_dict(conn: Any, rnd: dict[str, Any]) -> dict[str, Any]:
    stats = db.round_item_stats(conn, rnd["id"])
    return {
        "schedule_id": rnd["schedule_id"],
        "round_id": rnd["id"],
        "round_no": rnd["round_no"],
        "source_round_no": _source_round_no(conn, rnd),
        "start_cue": rnd["start_cue"],
        "created_at": rnd["created_at"],
        "total_changes": stats["total"],
        "responsible_count": stats["responsible_count"],
        "reported_count": stats["reported_count"],
        "pending_count": stats["pending_count"],
    }


def list_round_summaries(conn: Any, schedule_id: int) -> list[dict[str, Any]]:
    job = db.get_job(conn, schedule_id)
    if job is None:
        raise RoundError(404, f"排程 #{schedule_id} 不存在。")
    return [_summary_dict(conn, r) for r in db.list_rounds(conn, schedule_id)]


def list_all_round_summaries(conn: Any) -> list[dict[str, Any]]:
    return [_summary_dict(conn, r) for r in db.list_all_rounds(conn)]


def build_round_view(conn: Any, round_id: int) -> dict[str, Any]:
    rnd = db.get_round(conn, round_id)
    if rnd is None:
        raise RoundError(404, f"实测轮次 #{round_id} 不存在。")

    job = db.get_job(conn, rnd["schedule_id"])
    snap = _snapshot_dict(job) if job is not None else {}
    cues = snap.get("cues") or []
    planned = _planned_map(snap)
    start_scheduled: int | None = None
    if 1 <= int(rnd["start_cue"]) <= len(cues):
        start_scheduled = cues[int(rnd["start_cue"]) - 1].get("scheduled_second")

    items = db.list_items_for_round(conn, round_id)

    # 批量取根测量项及其所属轮次，解析沿用项的“测量轮次 + 秒数”。
    owner_ids = {
        int(it["owner_item_id"])
        for it in items
        if it["responsible"] == 0 and it["owner_item_id"] is not None
    }
    owners: dict[int, dict[str, Any]] = {}
    owner_round_ids: set[int] = set()
    for oid in owner_ids:
        owner = db.get_item_by_id(conn, oid)
        if owner is not None:
            owners[oid] = owner
            owner_round_ids.add(int(owner["round_id"]))
    owner_rounds: dict[int, dict[str, Any]] = {}
    for rid in owner_round_ids:
        r = db.get_round(conn, rid)
        if r is not None:
            owner_rounds[rid] = r

    out_items: list[dict[str, Any]] = []
    for it in items:
        change_no = int(it["change_no"])
        start_cue = int(rnd["start_cue"])
        exit_cue = int(it["exit_cue"])
        exit_before = exit_cue < start_cue

        if it["responsible"] == 1:
            # 本轮负责的测量项：记录就在本行。
            measurement_round_no = int(rnd["round_no"])
            seconds = it["measured_seconds"]
            reused = False
        else:
            owner = owners.get(int(it["owner_item_id"])) if it["owner_item_id"] else None
            if owner is None:
                raise RoundError(
                    500,
                    f"第 {rnd['round_no']} 轮换装 #{change_no} 沿用的根测量记录缺失。",
                )
            owner_round = owner_rounds.get(int(owner["round_id"]))
            measurement_round_no = int(owner_round["round_no"]) if owner_round else int(
                owner["round_id"]
            )
            seconds = owner["measured_seconds"]
            reused = True

        marker: str | None = None
        if exit_before:
            marker = (
                f"标出离台提示：换装 #{change_no}（{it['actor']}）的离台提示为 "
                f"#{exit_cue}，早于本轮起点提示 #{start_cue}；联排从提示 "
                f"#{start_cue} 中段重走，该换装已在前段离台，请以离台提示 "
                f"#{exit_cue} 为起算标记核对实测时刻。"
            )

        out_items.append(
            {
                "change_no": change_no,
                "actor": it["actor"],
                "exit_cue": exit_cue,
                "return_cue": int(it["return_cue"]),
                "planned_seconds": planned.get(change_no),
                "responsible": it["responsible"] == 1,
                "reused": reused,
                "measurement_round_no": measurement_round_no,
                "seconds": int(seconds) if seconds is not None else None,
                "status": MEASURED if seconds is not None else PENDING,
                "status_text": "已实测" if seconds is not None else "待测",
                "exit_before_start": exit_before,
                "exit_marker": marker,
            }
        )

    view = _summary_dict(conn, rnd)
    view["start_cue_scheduled_second"] = start_scheduled
    view["items"] = out_items
    return view


def get_round_by_no_view(conn: Any, schedule_id: int, round_no: int) -> dict[str, Any]:
    rnd = db.get_round_by_no(conn, schedule_id, round_no)
    if rnd is None:
        raise RoundError(
            404, f"排程 #{schedule_id} 下不存在第 {round_no} 轮实测轮次。"
        )
    return build_round_view(conn, int(rnd["id"]))


# --------------------------------------------------------------------------- #
# reporting measurements
# --------------------------------------------------------------------------- #
def report_measurement(
    conn: Any,
    schedule_id: int,
    round_no: int,
    change_no: int,
    seconds: int,
) -> dict[str, Any]:
    """Record a whole-second actual for one (round, change).

    Returns ``{"item": <canonical item row>, "round": <owning round row>,
    "replayed": bool}``. Same seconds re-report returns the original record;
    different seconds raises :class:`RoundError` 409.
    """
    rnd = db.get_round_by_no(conn, schedule_id, round_no)
    if rnd is None:
        raise RoundError(
            404, f"排程 #{schedule_id} 下不存在第 {round_no} 轮实测轮次。"
        )
    item = db.get_item(conn, int(rnd["id"]), change_no)
    if item is None:
        raise RoundError(
            404,
            f"第 {round_no} 轮使用的排程快照中没有换装号 #{change_no}。",
        )

    if item["responsible"] != 1:
        # 只收该轮负责测的项目。
        owner = db.get_item_by_id(conn, int(item["owner_item_id"])) if item["owner_item_id"] else None
        owner_round_no = round_no
        if owner is not None:
            owner_round = db.get_round(conn, int(owner["round_id"]))
            if owner_round is not None:
                owner_round_no = int(owner_round["round_no"])
        raise RoundError(
            409,
            f"换装 #{change_no} 的返场提示早于本轮（第 {round_no} 轮）起点，"
            f"按规则沿用第 {owner_round_no} 轮的实测，本轮不负责填报；"
            f"请到第 {owner_round_no} 轮对该换装补报。",
        )

    if item["measured_seconds"] is not None:
        if int(item["measured_seconds"]) == seconds:
            # 相同秒数重报：返回原记录，不产生新写入。
            return {"item": item, "round": rnd, "replayed": True}
        raise RoundError(
            409,
            f"换装 #{change_no} 在第 {round_no} 轮已实测为 "
            f"{item['measured_seconds']} 秒；实测记录只填报一次、不可更改，"
            f"本次 {seconds} 秒的重报被退回，原记录保留。",
        )

    reported_at = db.now_iso()
    db.set_item_measurement(conn, int(item["id"]), seconds, reported_at)
    saved = db.get_item_by_id(conn, int(item["id"]))
    assert saved is not None
    return {"item": saved, "round": rnd, "replayed": False}
