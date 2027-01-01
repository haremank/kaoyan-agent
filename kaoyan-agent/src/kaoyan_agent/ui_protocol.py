# -*- coding: utf-8 -*-
"""KAOYAN-ARCH-OPT-20261228-01 (F-07 hardened): 极简类型化 SSE 事件信封（借鉴 AG-UI，不引 CopilotKit）。

安全红线：
1. 8 个白名单组件各自拥有独立 Pydantic `extra="forbid"` Props 模型（Discriminated Union 强校验）；
2. 强锁 `source == "deterministic_tool"`（绝不允许 LLM 自由拼造数值 props）；
3. 显式拒绝含保留危险键（`dangerouslySetInnerHTML`/`__proto__`/`constructor`/`prototype`/`ref`/`key`）的载荷。
"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

EventType = Literal[
    "lifecycle",
    "thinking",
    "tool_call",
    "text_delta",
    "ui_widget",
    "citations",
    "done",
    "error",
]

ALLOWED_WIDGETS: frozenset[str] = frozenset({
    "score_simulator",
    "compare_matrix",
    "boom_bust_radar",
    "subject_change_timeline",
    "adjust_radar",
    "exam_calendar",
    "school_brief_card",
    "forecast_band_badge",
})

_FORBIDDEN_PROP_KEYS = frozenset({
    "dangerouslySetInnerHTML",
    "__proto__",
    "constructor",
    "prototype",
    "ref",
    "key",
    "children",
})


class _StrictProps(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScoreSimulatorProps(_StrictProps):
    school: str = Field(min_length=1, max_length=64)
    major_code: str = Field(min_length=4, max_length=12)
    base_score: float = Field(ge=0, le=500)


class CompareMatrixProps(_StrictProps):
    rows: list[dict[str, Any]] = Field(max_length=50)
    columns: list[str] = Field(default_factory=list, max_length=20)


class BoomBustRadarProps(_StrictProps):
    items: list[dict[str, Any]] = Field(max_length=100)
    target_year: int = Field(default=2027, ge=2020, le=2035)


class SubjectChangeTimelineProps(_StrictProps):
    school: str = Field(min_length=1, max_length=64)
    major_code: str = Field(default="", max_length=12)
    events: list[dict[str, Any]] = Field(max_length=100)


class AdjustRadarProps(_StrictProps):
    items: list[dict[str, Any]] = Field(max_length=100)


class ExamCalendarProps(_StrictProps):
    events: list[dict[str, Any]] = Field(max_length=60)


class SchoolBriefCardProps(_StrictProps):
    school: str = Field(min_length=1, max_length=64)
    province: str = Field(default="", max_length=32)
    tags: list[str] = Field(default_factory=list, max_length=12)


class ForecastBandBadgeProps(_StrictProps):
    q10: float = Field(ge=0, le=500)
    q50: float = Field(ge=0, le=500)
    q90: float = Field(ge=0, le=500)
    signal: str = Field(default="normal", max_length=24)


class _WidgetBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["deterministic_tool"] = "deterministic_tool"
    title: str = Field(default="", max_length=80)


class ScoreSimulatorWidget(_WidgetBase):
    widget: Literal["score_simulator"] = "score_simulator"
    props: ScoreSimulatorProps


class CompareMatrixWidget(_WidgetBase):
    widget: Literal["compare_matrix"] = "compare_matrix"
    props: CompareMatrixProps


class BoomBustRadarWidget(_WidgetBase):
    widget: Literal["boom_bust_radar"] = "boom_bust_radar"
    props: BoomBustRadarProps


class SubjectChangeTimelineWidget(_WidgetBase):
    widget: Literal["subject_change_timeline"] = "subject_change_timeline"
    props: SubjectChangeTimelineProps


class AdjustRadarWidget(_WidgetBase):
    widget: Literal["adjust_radar"] = "adjust_radar"
    props: AdjustRadarProps


class ExamCalendarWidget(_WidgetBase):
    widget: Literal["exam_calendar"] = "exam_calendar"
    props: ExamCalendarProps


class SchoolBriefCardWidget(_WidgetBase):
    widget: Literal["school_brief_card"] = "school_brief_card"
    props: SchoolBriefCardProps


class ForecastBandBadgeWidget(_WidgetBase):
    widget: Literal["forecast_band_badge"] = "forecast_band_badge"
    props: ForecastBandBadgeProps


UiWidgetPayload = Annotated[
    Union[
        ScoreSimulatorWidget,
        CompareMatrixWidget,
        BoomBustRadarWidget,
        SubjectChangeTimelineWidget,
        AdjustRadarWidget,
        ExamCalendarWidget,
        SchoolBriefCardWidget,
        ForecastBandBadgeWidget,
    ],
    Field(discriminator="widget"),
]

_WIDGET_MODELS: dict[str, type[_WidgetBase]] = {
    "score_simulator": ScoreSimulatorWidget,
    "compare_matrix": CompareMatrixWidget,
    "boom_bust_radar": BoomBustRadarWidget,
    "subject_change_timeline": SubjectChangeTimelineWidget,
    "adjust_radar": AdjustRadarWidget,
    "exam_calendar": ExamCalendarWidget,
    "school_brief_card": SchoolBriefCardWidget,
    "forecast_band_badge": ForecastBandBadgeWidget,
}


class SseEventEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    type: EventType
    seq: int = Field(ge=0)
    trace_id: str = Field(default="", max_length=64)
    data: dict[str, Any] = Field(default_factory=dict)


def build_ui_widget_event(
    *,
    widget: str,
    props: dict[str, Any],
    seq: int = 0,
    trace_id: str = "",
    title: str = "",
    source: str = "deterministic_tool",
) -> dict[str, Any]:
    """构建经白名单、组件专属 Schema 与来源三重校验的 `ui_widget` 事件。"""
    if source != "deterministic_tool":
        raise ValueError(f"ui_widget source must be deterministic_tool, got {source!r}")
    model_cls = _WIDGET_MODELS.get(widget)
    if model_cls is None:
        raise ValueError(f"unsupported ui_widget type: {widget!r}")
    if not isinstance(props, dict):
        raise ValueError("ui_widget props must be a dict")
    bad_keys = _FORBIDDEN_PROP_KEYS & set(props.keys())
    if bad_keys:
        raise ValueError(f"forbidden ui_widget prop keys: {sorted(bad_keys)}")
    payload = model_cls(widget=widget, source="deterministic_tool", props=props, title=title)
    env = SseEventEnvelope(
        type="ui_widget",
        seq=int(seq),
        trace_id=str(trace_id or "")[:64],
        data=payload.model_dump(),
    )
    return env.model_dump()
