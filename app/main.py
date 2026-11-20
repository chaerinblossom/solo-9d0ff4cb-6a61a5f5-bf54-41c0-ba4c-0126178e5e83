"""FastAPI 入口：链路代价分批调整离线预检 + 检修放行。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from .core import collect_nodes, is_connected, run_precheck
from .maintenance.router import router as maintenance_router
from .maintenance.service import get_maintenance_service
from .models import PrecheckRequest, PrecheckResponse


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动即加载并校验固定拓扑、初始化持久化存储；配置非法则启动失败
    get_maintenance_service()
    yield


app = FastAPI(
    title="链路代价分批调整离线预检 / 检修放行",
    version="2.0.0",
    description=(
        "一、提交连通路由拓扑、每条双向链路的新旧正整数代价、目标路由器与覆盖所有"
        "路由器的分批计划，逐批判断错峰切换过程中是否可能出现转发环路。"
        "等价最短路径的所有下一跳均视为可能被选中。\n\n"
        "二、检修放行：固定双向拓扑、管理网入口与保通设备预先配置（见 "
        "GET /maintenance/topology）。值班员提交申请号与拟停用链路，服务把本次申请"
        "与全部未结单许可的链路合并视为断开，入口仍能到达全部保通设备才发许可；"
        "许可持久化到 SQLite，重启后可查回。"
    ),
    lifespan=lifespan,
)

app.include_router(maintenance_router)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/precheck", response_model=PrecheckResponse, summary="提交分批计划并执行环路预检")
def precheck(req: PrecheckRequest) -> PrecheckResponse:
    nodes = collect_nodes(req.links)
    if not is_connected(nodes, req.links, req.target):
        # 连通性在模型层之后二次确认（模型已保证端点一致，这里防御孤立分量）
        raise HTTPException(status_code=422, detail="拓扑必须连通，且目标路由器可达所有设备")

    result = run_precheck(nodes, req.links, req.target, req.batches)
    danger = result["dangerous"]
    return PrecheckResponse(
        status="danger" if danger else "pass",
        target=req.target,
        batches_total=len(req.batches),
        batches_checked=result["batches_checked"],
        old_next_hops=result["old_nh"],
        new_next_hops=result["new_nh"],
        danger=danger,
    )
