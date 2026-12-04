"""API 请求/响应数据模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class BatchCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=32, examples=["B11"])
    seq: int = Field(..., ge=1, examples=[11])
    label: str = ""


class CabinetCreate(BaseModel):
    cabinet_no: str = Field(..., min_length=1, max_length=32, examples=["CAB-301"])
    batch_code: str = Field(..., min_length=1, examples=["B05"])
    name: str = ""
    location: str = ""


class DraftCreate(BaseModel):
    """创建一份普通步骤稿（通用稿范围留空；批次稿给首尾批次）。"""

    draft_no: str = Field(..., min_length=1, max_length=64, examples=["D-POWER-B04"])
    step_code: str = Field(..., examples=["POWER"])
    title: str = Field(..., min_length=1, max_length=200)
    content: str = ""
    range_start_batch: str | None = Field(None, examples=["B04"])
    range_end_batch: str | None = Field(None, examples=["B06"])
    kind: Literal["generic", "scoped"] = "scoped"
    created_by: str = ""


class CorrectionCreate(BaseModel):
    """发布更正稿。

    - range_start_batch / range_end_batch：更正生效的批次闭区间（含首尾）；
    - replace_draft_nos：点名替代的一份或多份【同一步】旧稿稿号；
    - 更正范围必须完整落在每一份被替代旧稿的适用范围之内。
    """

    draft_no: str = Field(..., min_length=1, max_length=64, examples=["CORR-POWER-01"])
    step_code: str = Field(..., examples=["POWER"])
    title: str = Field(..., min_length=1, max_length=200)
    content: str = ""
    range_start_batch: str = Field(..., examples=["B02"])
    range_end_batch: str = Field(..., examples=["B08"])
    replace_draft_nos: list[str] = Field(..., min_length=1)
    created_by: str = ""


class OrderCreate(BaseModel):
    """按柜号领步骤单。"""

    cabinet_no: str = Field(..., min_length=1, examples=["CAB-201"])
    note: str | None = None


class ReportCreate(BaseModel):
    """报验：只接受该柜该步当下唯一可用的稿号。"""

    draft_no: str = Field(..., min_length=1, examples=["D-POWER-G01"])
    result: Literal["pass", "fail"] = "pass"
    note: str = ""
    inspector: str = ""


class AdminReset(BaseModel):
    confirm: bool = True
