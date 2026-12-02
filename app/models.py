"""Pydantic request/response models."""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

MAX_CHANGES = 6
MAX_EXTRA_POINTS = 3
MAX_EXTRA_SECONDS = 20


class CueIn(BaseModel):
    scheduled_second: int = Field(ge=0, description="预定开时秒数（非负整数）")
    extra_cap: int = Field(
        ge=0,
        le=MAX_EXTRA_SECONDS,
        description="该提示前允许追加的整秒补时上限（0-20）",
    )


class CueBulkIn(BaseModel):
    cues: list[CueIn] = Field(min_length=1, max_length=100)


class CueOut(BaseModel):
    id: int
    scheduled_second: int
    extra_cap: int


class ChangeIn(BaseModel):
    actor: str = Field(min_length=1, max_length=80)
    exit_cue: int = Field(description="离台提示号（cue id）")
    return_cue: int = Field(description="返场提示号（cue id）")
    duration_seconds: int = Field(ge=1, description="试穿/换装时长，整秒")


class DurationPatch(BaseModel):
    duration_seconds: int = Field(ge=1)


class ChangeOut(BaseModel):
    id: int
    actor: str
    exit_cue: int
    return_cue: int
    duration_seconds: int
    created_seq: int


class ExtraEntry(BaseModel):
    cue_id: int
    extra_seconds: int


class TimelineEntry(BaseModel):
    cue_id: int
    scheduled_second: int
    extra_seconds: int
    adjusted_second: int


class Assignment(BaseModel):
    change_id: int
    actor: str
    exit_cue: int
    return_cue: int
    start_second: int
    end_second: int


class ScheduleJobOut(BaseModel):
    id: int
    status: str
    stale: bool
    current_version: int
    input_version: int
    total_extra: Optional[int] = None
    extras: list[ExtraEntry] = []
    timeline: list[TimelineEntry] = []
    assignments: list[Assignment] = []
    permutation: list[int] = []
    reasons: list[str] = []
    error: Optional[str] = None
    created_at: str
    finished_at: Optional[str] = None
    hint: Optional[str] = None


# --------------------------------------------------------------------------- #
# measurement rounds（实测轮次：中段重走沿用前段换装实测）
# --------------------------------------------------------------------------- #
class RoundCreateIn(BaseModel):
    start_cue: Optional[int] = Field(
        default=None,
        ge=1,
        description="重走起点提示号（必须是该排程保存的提示号 1..n）；创建首轮时省略，默认提示 1（全段首测）。",
    )
    source_round_no: Optional[int] = Field(
        default=None,
        ge=1,
        description="舞监选中的轮次号：从该轮的提示中选起点开新轮；创建第 1 轮时省略。",
    )


class MeasurementIn(BaseModel):
    seconds: int = Field(
        ge=0,
        description="实测整秒。只接受本轮负责测量的换装；首次填报后不可改：相同秒数重报返回原记录，秒数不同返回 409 退回。",
    )


class RoundItemOut(BaseModel):
    change_no: int = Field(description="换装号（该排程保存的换装 id）")
    actor: str
    exit_cue: int
    return_cue: int
    planned_seconds: Optional[int] = Field(
        default=None, description="排程快照中登记的试穿/计划时长（秒），仅供与实测对照"
    )
    responsible: bool = Field(description="本轮是否负责实测该换装（false 表示沿用选中轮次的测量）")
    reused: bool = Field(description="是否为沿用他轮测量的项")
    measurement_round_no: int = Field(
        description="该换装实测秒数所属的测量轮号（根测量轮；未报时即待补报的轮号）"
    )
    seconds: Optional[int] = Field(default=None, description="实测整秒；未报为 null（待测）")
    status: str = Field(description="measured=已实测；pending=待测")
    status_text: str = Field(description="中文状态：已实测 / 待测")
    exit_before_start: bool = Field(
        description="该换装离台提示是否早于本轮起点提示（为 true 时必须看 exit_marker 标出的离台提示）"
    )
    exit_marker: Optional[str] = Field(
        default=None, description="离台提示标注文案；离台在起点前时明确标出离台提示号"
    )


class RoundSummaryOut(BaseModel):
    schedule_id: int
    round_id: int
    round_no: int
    source_round_no: Optional[int] = None
    start_cue: int
    created_at: str
    total_changes: int
    responsible_count: int = Field(description="本轮负责实测的换装数")
    reported_count: int = Field(description="本轮负责项中已填报的数量")
    pending_count: int = Field(description="本轮负责项中仍待测的数量")


class RoundOut(RoundSummaryOut):
    start_cue_scheduled_second: Optional[int] = None
    items: list[RoundItemOut] = []


class MeasurementOut(BaseModel):
    schedule_id: int
    round_no: int = Field(description="实际持有该实测记录的轮号")
    change_no: int
    actor: str
    seconds: int
    reported_at: Optional[str] = None
    replayed: bool = Field(
        default=False,
        description="true 表示相同秒数重报，返回的是原记录（未产生新写入）",
    )
