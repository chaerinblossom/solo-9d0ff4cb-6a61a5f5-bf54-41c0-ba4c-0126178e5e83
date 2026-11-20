"""检修放行业务层：连通性评估、申请提交与结单。

核心规则
--------
1. 收到申请后，把**本次拟停链路**与**所有未结单许可占用的链路**合并视为断开。
2. 在固定双向拓扑上从管理网入口 BFS，只有全部保通设备仍可达才发许可。
3. 并发申请在存储写锁内串行评估（见 :class:`PermitStore`），因此同时生效的
   两份许可之间也不会破坏保通要求。
4. 被拒申请不落库、不影响现有许可；响应中列出将失联的保通设备。
5. 同号原链路重试只回显当前状态；同号换链路一律 409 冲突；
   已结单申请永久保留，不会重新占用链路。
"""

from __future__ import annotations

import json

from .models import MaintenanceApplicationRequest
from .store import PermitStore, _NoOpenPermit, utc_now_iso
from .topology import Topology, canonical_link, reachable_from


class MaintenanceConflict(Exception):
    """同号换链路等业务冲突，路由层映射为 HTTP 409。"""


class MaintenanceNotFound(Exception):
    """申请号不存在，路由层映射为 HTTP 404。"""


class MaintenanceService:
    def __init__(self, topology: Topology, store: PermitStore) -> None:
        self.topo = topology
        self.store = store

    # ---------------------------------------------------------------- 工具
    def _normalize_request_links(self, req: MaintenanceApplicationRequest) -> list[tuple[str, str]]:
        normalized: list[tuple[str, str]] = []
        for lk in req.links:
            if lk.a not in self.topo.nodes or lk.b not in self.topo.nodes:
                raise MaintenanceConflict(f"链路 {lk.a} <-> {lk.b} 含固定拓扑之外的设备")
            key = canonical_link(lk.a, lk.b)
            if key not in self.topo.links:
                raise MaintenanceConflict(f"链路 {lk.a} <-> {lk.b} 不在固定拓扑中")
            # topo.links 中的元组本身已是规范化端点，直接收集即可，切勿再次排序
            normalized.append(key)
        return sorted(normalized)

    def _evaluate(self, down_links: set[tuple[str, str]]) -> list[str]:
        """返回在给定断链集合下，与入口失联的保通设备（已排序）。"""
        reachable = reachable_from(self.topo.entry, self.topo.adjacency, frozenset(down_links))
        return sorted(self.topo.protected_devices - reachable)

    @staticmethod
    def _row_links(row) -> list[list[str]]:
        return [list(pair) for pair in json.loads(row["links_json"])]

    # ---------------------------------------------------------------- 提交
    def submit(self, req: MaintenanceApplicationRequest) -> dict:
        links = self._normalize_request_links(req)

        # 整段“抢写锁 → 查重 → 读已批准链路 → 评估 → 落盘”处于同一个
        # BEGIN IMMEDIATE 事务：进程内由 RLock 排队，跨进程由 SQLite 写锁
        # 串行；后到者拿到锁后读到的一定是前一个提交后的快照，杜绝陈旧评估。
        with self.store.lock, self.store.transaction() as conn:
            existing = self.store.get(req.application_id, conn=conn)
            if existing is not None:
                stored_links = [tuple(pair) for pair in json.loads(existing["links_json"])]
                # 同号换链路一律冲突：无论许可仍在生效还是已经结单
                if stored_links != links:
                    raise MaintenanceConflict(
                        f"申请号 {req.application_id} 已存在且链路不同："
                        f"原链路 {[list(p) for p in stored_links]}，本次 {[list(p) for p in links]}"
                    )
                return self._existing_response(existing)

            occupied = self.store.approved_links(conn=conn)
            # links 与 occupied 均为规范化（端点按字典序）元组，直接并集即可
            down_links = occupied | set(links)
            unreachable = self._evaluate(down_links)
            considered = sorted(
                {row["application_id"] for row in self.store.list_all(status="approved", conn=conn)}
                | {req.application_id}
            )

            if unreachable:
                # 被拒不写入；事务仅提交一次只读快照，不改变任何状态
                return {
                    "application_id": req.application_id,
                    "status": "rejected",
                    "links": [list(pair) for pair in links],
                    "unreachable_devices": unreachable,
                    "considered_applications": considered,
                    "message": (
                        f"拒绝：结合全部未结单许可后，保通设备 {unreachable} 将与管理网入口 "
                        f"{self.topo.entry} 失联，本次申请未占用任何链路。"
                    ),
                    "created_at": None,
                    "closed_at": None,
                }

            created_at = utc_now_iso()
            # 落盘失败会抛 sqlite3.Error，事务回滚、响应不会发出，原状态保持不变
            self.store.insert_approved(req.application_id, links, created_at, conn=conn)
            return {
                "application_id": req.application_id,
                "status": "approved",
                "links": [list(pair) for pair in links],
                "unreachable_devices": [],
                "considered_applications": considered,
                "message": (
                    "已发许可：在本次申请与全部未结单许可的链路同时断开时，管理网入口 "
                    f"{self.topo.entry} 仍可到达全部保通设备 {sorted(self.topo.protected_devices)}。"
                ),
                "created_at": created_at,
                "closed_at": None,
            }

    def _existing_response(self, row) -> dict:
        """同号申请的幂等回显：原链路重试只返回当前状态，换链路由路由层判冲突。"""
        stored_links = [tuple(pair) for pair in json.loads(row["links_json"])]
        if row["status"] == "approved":
            message = "该申请号已有生效许可，原链路重试直接返回当前状态，不重复占用链路。"
        else:
            message = "该申请已结单，记录永久保留；结单后不会重新占用链路，同号换链路将报冲突。"
        return {
            "application_id": row["application_id"],
            "status": row["status"],
            "links": [list(pair) for pair in stored_links],
            "unreachable_devices": [],
            "considered_applications": [],
            "message": message,
            "created_at": row["created_at"],
            "closed_at": row["closed_at"],
        }

    # ---------------------------------------------------------------- 结单
    def close(self, application_id: str) -> dict:
        # 检查与更新放在同一个 BEGIN IMMEDIATE 事务内，跨进程并发结单也只有
        # 一方能命中 UPDATE；未命中时重读当前状态做幂等回显。
        with self.store.lock, self.store.transaction() as conn:
            existing = self.store.get(application_id, conn=conn)
            if existing is None:
                raise MaintenanceNotFound(f"申请号 {application_id} 不存在")
            if existing["status"] == "closed":
                # 幂等结单：已结单的再次结单直接回显，不改变任何占用
                return {
                    "application_id": application_id,
                    "status": "closed",
                    "links": self._row_links(existing),
                    "closed_at": existing["closed_at"],
                    "message": "该申请此前已结单，重复结单不改变任何链路占用。",
                }

            closed_at = utc_now_iso()
            try:
                self.store.mark_closed(application_id, closed_at, conn=conn)
            except _NoOpenPermit:
                # 理论上同事务内不会发生，保留为防御分支：重读后幂等回显
                refreshed = self.store.get(application_id, conn=conn)
                return {
                    "application_id": application_id,
                    "status": refreshed["status"],
                    "links": self._row_links(refreshed),
                    "closed_at": refreshed["closed_at"],
                    "message": "该申请已被并发请求结单，本次调用不改变任何链路占用。",
                }

            return {
                "application_id": application_id,
                "status": "closed",
                "links": self._row_links(existing),
                "closed_at": closed_at,
                "message": "已结单：仅解除本许可对链路的占用；其它许可占用的链路继续按断开计算。",
            }

    # ---------------------------------------------------------------- 查询
    def get(self, application_id: str) -> dict:
        row = self.store.get(application_id)
        if row is None:
            raise MaintenanceNotFound(f"申请号 {application_id} 不存在")
        return self._existing_response(row)

    def list_applications(self, status: str | None = None) -> list[dict]:
        # 被拒申请不落库，因此 rejected 不是合法的库内过滤值
        if status is not None and status not in ("approved", "closed"):
            raise MaintenanceConflict("status 过滤仅支持 approved / closed（被拒申请不落库，无法查询）")
        rows = self.store.list_all(status)
        return [
            {
                "application_id": row["application_id"],
                "status": row["status"],
                "links": self._row_links(row),
                "created_at": row["created_at"],
                "closed_at": row["closed_at"],
            }
            for row in rows
        ]

    def topology_view(self) -> dict:
        return {
            "entry": self.topo.entry,
            "protected_devices": sorted(self.topo.protected_devices),
            "nodes": sorted(self.topo.nodes),
            "links": [list(pair) for pair in sorted(self.topo.links)],
            "source_file": str(self.topo.source_file),
        }


# ---------------------------------------------------------------- 单例装配
_service: MaintenanceService | None = None


def get_maintenance_service() -> MaintenanceService:
    """惰性创建进程级单例；测试可通过 :func:`reset_maintenance_service` 替换。"""
    global _service
    if _service is None:
        from .store import PermitStore
        from .topology import load_topology

        _service = MaintenanceService(load_topology(), PermitStore())
    return _service


def reset_maintenance_service(service: MaintenanceService | None = None) -> MaintenanceService | None:
    """替换 / 清空进程级单例（主要给自测使用），返回旧实例以便恢复。"""
    global _service
    old = _service
    _service = service
    return old
