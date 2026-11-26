"""请求/响应使用的 Pydantic 模型（同时生成 Swagger 文档）。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from .norm import normalize_esi, normalize_mac, normalize_vni

# Type-1 级别别名 -> 规范名
_LEVEL_ALIASES = {
    "segment": "segment",
    "per-es": "segment",
    "per_es": "segment",
    "es": "segment",
    "ethernet-segment": "segment",
    "vni": "vni",
    "per-evi": "vni",
    "per_evi": "vni",
    "evi": "vni",
    "vni-level": "vni",
}


class VtepIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    address: str = Field(description="VTEP 的 IP 地址")
    id: Optional[str] = Field(default=None, description="易读逻辑名，例如 leaf1")
    name: Optional[str] = None


class Type1In(BaseModel):
    """Type-1 以太网 A-D 通告。

    level=segment 表示段级（per-ES，Ethernet Tag 通常为 0xFFFFFFFF）；
    level=vni     表示对应 VNI/EVI 的 per-EVI A-D，必须给 vni。
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    esi: str
    vtep: str = Field(description="通告该路由的 VTEP：可填已登记的 id 或 IP")
    level: Optional[str] = Field(
        default=None, description="segment / vni；缺省时按是否提供 vni 推断"
    )
    vni: Optional[int] = None
    ethernet_tag: Optional[int] = Field(
        default=None, description="可选，真实报文里的 Ethernet Tag"
    )

    @field_validator("esi")
    @classmethod
    def _esi(cls, v: str) -> str:
        return normalize_esi(v)

    @field_validator("vni")
    @classmethod
    def _vni(cls, v: Optional[int]) -> Optional[int]:
        return None if v is None else normalize_vni(v)

    @model_validator(mode="after")
    def _normalize_level(self) -> "Type1In":
        raw = (self.level or "").strip().lower()
        if not raw:
            self.level = "vni" if self.vni is not None else "segment"
            return self
        if raw not in _LEVEL_ALIASES:
            raise ValueError(
                f"未知 Type-1 level={self.level!r}，应为 segment 或 vni"
            )
        self.level = _LEVEL_ALIASES[raw]
        if self.level == "vni" and self.vni is None:
            raise ValueError("VNI 级 Type-1 通告必须提供 vni")
        return self


class Type2In(BaseModel):
    """Type-2 MAC/IP 通告：给出 (VNI, MAC) 唯一归属的 ESI。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    vni: int
    mac: str
    esi: str
    vtep: str = Field(
        description="发布该 Type-2 的 VTEP（originator）",
        validation_alias=AliasChoices(
            "vtep", "origin_vtep", "advertising_vtep", "next_hop"
        ),
    )

    @field_validator("mac")
    @classmethod
    def _mac(cls, v: str) -> str:
        return normalize_mac(v)

    @field_validator("esi")
    @classmethod
    def _esi(cls, v: str) -> str:
        return normalize_esi(v)

    @field_validator("vni")
    @classmethod
    def _vni(cls, v: int) -> int:
        return normalize_vni(v)


class ImportBatchIn(BaseModel):
    """从一台远端交换机看到的 EVPN 通告快照/增量。"""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    source: Optional[str] = Field(default=None, description="观测点，例如远端交换机名")
    mode: Literal["merge", "replace"] = Field(
        default="merge", description="merge=合并进当前表；replace=整表替换"
    )
    vteps: list[VtepIn] = Field(default_factory=list)
    type1: list[Type1In] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "type1_ethernet_ad", "type1", "type1_routes", "ethernet_ad_routes"
        ),
    )
    type2: list[Type2In] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "type2_mac", "type2", "type2_routes", "mac_routes"
        ),
    )


class WithdrawSegmentIn(BaseModel):
    esi: str
    vtep: str = Field(description="要撤回段级通告的 VTEP（id 或 IP）")
    dry_run: bool = Field(
        default=False, description="只演算影响，不真正撤回、不推进版本号"
    )

    @field_validator("esi")
    @classmethod
    def _esi(cls, v: str) -> str:
        return normalize_esi(v)


class RestoreSegmentIn(BaseModel):
    esi: str
    vtep: str

    @field_validator("esi")
    @classmethod
    def _esi(cls, v: str) -> str:
        return normalize_esi(v)


class MacQueryIn(BaseModel):
    vni: int
    mac: str

    @field_validator("mac")
    @classmethod
    def _mac(cls, v: str) -> str:
        return normalize_mac(v)

    @field_validator("vni")
    @classmethod
    def _vni(cls, v: int) -> int:
        return normalize_vni(v)


class BatchNextHopsIn(BaseModel):
    """整批查询。

    可以用 ``queries`` 给任意 (vni, mac) 对；也可以用
    ``vni`` + ``macs`` 一次查同一 VNI 下多个 MAC。两种形式可合并。
    整批在同一个锁内读取同一份生效状态与版本号。
    """

    model_config = ConfigDict(extra="ignore")

    queries: Optional[list[MacQueryIn]] = None
    vni: Optional[int] = None
    macs: Optional[list[str]] = None

    @field_validator("vni")
    @classmethod
    def _vni(cls, v: Optional[int]) -> Optional[int]:
        return None if v is None else normalize_vni(v)

    @model_validator(mode="after")
    def _merge_forms(self) -> "BatchNextHopsIn":
        merged: list[MacQueryIn] = list(self.queries or [])
        if self.vni is not None and self.macs:
            merged.extend(MacQueryIn(vni=self.vni, mac=m) for m in self.macs)
        if not merged:
            raise ValueError("查询不能为空：提供 queries，或提供 vni + macs")
        self.queries = merged
        return self
