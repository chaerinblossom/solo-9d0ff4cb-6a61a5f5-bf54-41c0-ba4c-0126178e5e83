"""检修放行 HTTP 路由：固定拓扑查询、申请提交、状态查询与结单。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from .models import (
    ApplicationResponse,
    ApplicationSummary,
    CloseResponse,
    MaintenanceApplicationRequest,
    TopologyResponse,
)
from .service import MaintenanceConflict, MaintenanceNotFound, get_maintenance_service

router = APIRouter(prefix="/maintenance", tags=["检修放行"])


@router.get("/topology", response_model=TopologyResponse, summary="查看预先配置的固定拓扑、入口与保通设备")
def get_topology() -> TopologyResponse:
    return TopologyResponse(**get_maintenance_service().topology_view())


@router.post(
    "/applications",
    response_model=ApplicationResponse,
    summary="提交检修申请（申请号 + 拟停用链路），获批 / 拒绝 / 幂等回显",
)
def submit_application(req: MaintenanceApplicationRequest) -> ApplicationResponse:
    svc = get_maintenance_service()
    try:
        result = svc.submit(req)
    except MaintenanceConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ApplicationResponse(**result)


@router.get(
    "/applications",
    response_model=list[ApplicationSummary],
    summary="列出全部已保存申请（可按 status=approved/closed 过滤）",
)
def list_applications(status: str | None = Query(None, description="approved / closed；被拒申请不落库，不支持 rejected 过滤")) -> list[ApplicationSummary]:
    svc = get_maintenance_service()
    try:
        rows = svc.list_applications(status)
    except MaintenanceConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return [ApplicationSummary(**row) for row in rows]


@router.get(
    "/applications/{application_id}",
    response_model=ApplicationResponse,
    summary="按申请号查询当前状态（重启后仍可查回）",
)
def get_application(application_id: str) -> ApplicationResponse:
    svc = get_maintenance_service()
    try:
        result = svc.get(application_id)
    except MaintenanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return ApplicationResponse(**result)


@router.post(
    "/applications/{application_id}/close",
    response_model=CloseResponse,
    summary="按申请号结单，只解除本许可对链路的占用",
)
def close_application(application_id: str) -> CloseResponse:
    svc = get_maintenance_service()
    try:
        result = svc.close(application_id)
    except MaintenanceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return CloseResponse(**result)
