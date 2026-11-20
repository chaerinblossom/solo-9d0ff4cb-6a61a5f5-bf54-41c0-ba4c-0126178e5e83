"""检修放行子系统的请求 / 响应模型与输入校验。"""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class MaintenanceLink(BaseModel):
    """拟停用的双向链路（端点必须存在于固定拓扑，成员关系在服务层二次校验）。"""

    a: str = Field(..., description="链路端点 A（固定拓扑中的设备标识）")
    b: str = Field(..., description="链路端点 B（固定拓扑中的设备标识）")


class MaintenanceApplicationRequest(BaseModel):
    """值班员提交的检修申请：申请号 + 拟停用链路。"""

    application_id: str = Field(..., min_length=1, description="检修申请号，全局唯一，结单后不可复用")
    links: list[MaintenanceLink] = Field(
        default_factory=list, description="本次拟停用的双向链路列表，允许为空（纯查询式申请）"
    )

    @model_validator(mode="after")
    def _validate(self) -> "MaintenanceApplicationRequest":
        if not self.application_id or not self.application_id.strip():
            raise ValueError("application_id 不能为空")
        self.application_id = self.application_id.strip()
        seen: set[frozenset[str]] = set()
        for lk in self.links:
            if not lk.a or not lk.a.strip() or not lk.b or not lk.b.strip():
                raise ValueError("链路端点标识不能为空")
            lk.a, lk.b = lk.a.strip(), lk.b.strip()
            if lk.a == lk.b:
                raise ValueError(f"不允许自环链路：{lk.a}")
            key = frozenset((lk.a, lk.b))
            if key in seen:
                raise ValueError(f"链路 {lk.a} <-> {lk.b} 在本次申请中重复")
            seen.add(key)
        return self

    # 示例 JSON 可携带 _expected_status 等说明字段，接口忽略而非报 422
    model_config = {"extra": "ignore"}


class ApplicationResponse(BaseModel):
    """申请的当前状态与本次判定依据。"""

    application_id: str = Field(..., description="检修申请号")
    status: str = Field(..., description="approved（已发许可）/ rejected（会断网，拒绝）/ closed（已结单）")
    links: list[list[str]] = Field(..., description="规范化后的双向链路 [['A','B'], ...]")
    unreachable_devices: list[str] = Field(
        default_factory=list, description="被拒时将与管理网入口失联的保通设备（已排序）"
    )
    considered_applications: list[str] = Field(
        default_factory=list,
        description="本次判定中一并视为断开的全部未结单申请号（含本次新申请）",
    )
    message: str = Field(..., description="面向值班员的中文结论说明")
    created_at: str | None = Field(None, description="获批时间（UTC ISO-8601），未落库的被拒申请为 null")
    closed_at: str | None = Field(None, description="结单时间（UTC ISO-8601），未结单为 null")


class CloseResponse(BaseModel):
    """结单结果。"""

    application_id: str
    status: str = Field(..., description="固定为 closed")
    links: list[list[str]] = Field(..., description="本许可原占用的链路（结单后仅解除本许可的占用）")
    closed_at: str = Field(..., description="结单时间（UTC ISO-8601）")
    message: str


class TopologyResponse(BaseModel):
    """固定配置回显，供 /docs 演示与核对。"""

    entry: str
    protected_devices: list[str]
    nodes: list[str]
    links: list[list[str]]
    source_file: str


class ApplicationSummary(BaseModel):
    application_id: str
    status: str
    links: list[list[str]]
    created_at: str | None
    closed_at: str | None
