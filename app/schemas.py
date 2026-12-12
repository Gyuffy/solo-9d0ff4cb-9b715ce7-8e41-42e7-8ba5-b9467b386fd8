"""请求体 Pydantic 模型（/docs 会据此生成试算表单）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class PieceIn(BaseModel):
    code: str = Field(min_length=1, max_length=32, description="布片编号，清单内唯一，如 P1")
    label: str = Field(default="", max_length=120, description="可选：布片描述/署名位置说明")


class ClassIn(BaseModel):
    name: str = Field(min_length=1, max_length=60, description="班级名称，如 一班")
    min_pieces: int = Field(ge=1, le=16, description="该班至少要带回的布片数")
    signed_codes: list[str] = Field(
        default_factory=list,
        description="该班要带回的署名片编号（必须归属本班）",
    )


class SeamIn(BaseModel):
    code: Optional[str] = Field(
        default=None, max_length=32, description="缝编号，留空则自动生成 S1、S2…"
    )
    a: str = Field(min_length=1, max_length=32, description="缝连接的第一块布片编号")
    b: str = Field(min_length=1, max_length=32, description="缝连接的第二块布片编号")
    length: float = Field(gt=0, le=100000, description="缝长（厘米等同一单位），必须为正数")


class ManifestCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120, description="拼布拆缝清单名称")
    note: str = Field(default="", max_length=500)
    pieces: list[PieceIn] = Field(min_length=1, max_length=16, description="最多 16 块等大布片")
    classes: list[ClassIn] = Field(min_length=2, max_length=2, description="恰好两个班")
    seams: list[SeamIn] = Field(
        default_factory=list, max_length=256, description="每道缝及其连接的两片与长度"
    )


class CutCreate(BaseModel):
    seam_id: Optional[int] = Field(default=None, description="缝的数据库 id（与 seam_code 二选一）")
    seam_code: Optional[str] = Field(default=None, max_length=32, description="缝编号（与 seam_id 二选一）")
    operator: str = Field(default="", max_length=60, description="现场登记人，如 王老师")
    note: str = Field(default="", max_length=300, description="备注，如 清单外补拆")


class CutDelete(BaseModel):
    note: str = Field(default="", max_length=300)
