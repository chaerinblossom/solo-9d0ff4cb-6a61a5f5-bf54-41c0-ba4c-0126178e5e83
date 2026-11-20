"""固定检修拓扑的加载与校验。

拓扑、管理网入口与保通设备均为**预先配置的固定数据**，不由接口提交，
默认读取随镜像一起分发的 ``config/topology.json``，可用环境变量
``MAINT_TOPOLOGY_FILE`` 覆盖。服务启动时完成校验，配置非法则启动失败。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TOPOLOGY_FILE = Path(__file__).resolve().parents[2] / "config" / "topology.json"


@dataclass(frozen=True)
class Topology:
    """不可变的固定拓扑视图。

    links 以规范化的 ``(小端, 大端)`` 元组集合保存，便于成员判断与去重；
    adjacency 为无向邻接表。
    """

    entry: str
    protected_devices: frozenset[str]
    nodes: frozenset[str]
    links: frozenset[tuple[str, str]]
    adjacency: dict[str, frozenset[str]]
    source_file: Path

    def contains_link(self, a: str, b: str) -> bool:
        return canonical_link(a, b) in self.links


def canonical_link(a: str, b: str) -> tuple[str, str]:
    """无向链路规范化：按字典序排列端点，保证两种书写等价。"""
    return (a, b) if a <= b else (b, a)


def load_topology(path: str | os.PathLike[str] | None = None) -> Topology:
    """从 JSON 文件加载并完整校验固定拓扑。"""
    topo_path = Path(path) if path is not None else Path(os.environ.get("MAINT_TOPOLOGY_FILE", DEFAULT_TOPOLOGY_FILE))
    raw = json.loads(topo_path.read_text(encoding="utf-8"))

    entry = raw.get("entry")
    if not isinstance(entry, str) or not entry.strip():
        raise ValueError("管理网入口 entry 缺失或为空")

    protected = raw.get("protected_devices")
    if not isinstance(protected, list) or not protected:
        raise ValueError("protected_devices 必须是非空数组")
    if any(not isinstance(d, str) or not d.strip() for d in protected):
        raise ValueError("protected_devices 中存在空标识")
    protected_set = frozenset(protected)
    if len(protected_set) != len(protected):
        raise ValueError("protected_devices 存在重复设备")

    raw_links = raw.get("links")
    if not isinstance(raw_links, list) or not raw_links:
        raise ValueError("links 必须是非空数组")

    nodes: set[str] = {entry}
    links: set[tuple[str, str]] = set()
    adjacency: dict[str, set[str]] = {}
    for item in raw_links:
        if not isinstance(item, dict) or "a" not in item or "b" not in item:
            raise ValueError(f"链路定义非法：{item!r}")
        a, b = item["a"], item["b"]
        if not isinstance(a, str) or not isinstance(b, str) or not a.strip() or not b.strip():
            raise ValueError(f"链路端点标识不能为空：{item!r}")
        if a == b:
            raise ValueError(f"不允许自环链路：{a}")
        key = canonical_link(a, b)
        if key in links:
            raise ValueError(f"链路 {a} <-> {b} 重复定义")
        links.add(key)
        nodes.add(a)
        nodes.add(b)
        adjacency.setdefault(a, set()).add(b)
        adjacency.setdefault(b, set()).add(a)
    for n in nodes:
        adjacency.setdefault(n, set())

    unknown = protected_set - nodes
    if unknown:
        raise ValueError(f"保通设备不在拓扑中：{sorted(unknown)}")
    if entry not in adjacency and len(nodes) > 1:
        raise ValueError(f"管理网入口 {entry} 没有任何链路")

    # 无任何断链时，入口必须能到达全部设备（否则任何许可都不可能通过）
    reachable = reachable_from(entry, adjacency, frozenset())
    if reachable != nodes:
        missing = sorted(nodes - reachable)
        raise ValueError(f"完整拓扑下入口 {entry} 无法到达全部设备，缺少：{missing}")

    return Topology(
        entry=entry,
        protected_devices=protected_set,
        nodes=frozenset(nodes),
        links=frozenset(links),
        adjacency={n: frozenset(ns) for n, ns in adjacency.items()},
        source_file=topo_path,
    )


def reachable_from(
    source: str,
    adjacency: dict[str, frozenset[str]] | dict[str, set[str]],
    down_links: frozenset[tuple[str, str]],
) -> set[str]:
    """在给定无向邻接表上做 BFS，忽略 down_links 中的链路，返回可达节点集合。"""
    seen = {source}
    stack = [source]
    while stack:
        u = stack.pop()
        for v in adjacency.get(u, ()):
            if v in seen or canonical_link(u, v) in down_links:
                continue
            seen.add(v)
            stack.append(v)
    return seen
