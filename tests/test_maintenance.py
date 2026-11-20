"""检修放行业务的端到端自测（基于固定拓扑 config/topology.json）。

固定拓扑（双向）：
    E  -- A1, E -- A2, A1 -- A2
    A1 -- C1, A2 -- C1, A2 -- C2
    A1 -- C3, A2 -- C3
    A1 -- D, A2 -- D
入口 E，保通设备 C1/C2/C3（C1/C3 双归属，C2 单归属），D 非保通。

运行（仓库根目录）：
    python -I -c "import sys; sys.path[:0]=['.','/tmp/pylibs']; import pytest; pytest.main(['-q','tests'])"
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.maintenance.service import MaintenanceService, reset_maintenance_service
from app.maintenance.store import PermitStore
from app.maintenance.topology import load_topology


@pytest.fixture()
def client(tmp_path):
    """每个用例一套全新的临时 SQLite，固定拓扑仍取仓库内配置。"""
    topo = load_topology()
    store = PermitStore(tmp_path / "maint.db")
    svc = MaintenanceService(topo, store)
    reset_maintenance_service(svc)
    # raise_server_exceptions=False：让存储异常按生产行为走成 HTTP 500，而不是在测试进程内重抛
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    reset_maintenance_service(None)
    store.close()


def _link(a: str, b: str) -> dict:
    return {"a": a, "b": b}


# ------------------------------------------------------------ 固定配置与基础端点
def test_topology_endpoint_exposes_fixed_config(client):
    r = client.get("/maintenance/topology")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["entry"] == "E"
    assert data["protected_devices"] == ["C1", "C2", "C3"]
    assert set(data["nodes"]) == {"E", "A1", "A2", "C1", "C2", "C3", "D"}
    # 无向链路被规范化为排序端点
    assert ["A1", "E"] in data["links"]
    assert client.get("/health").json() == {"status": "ok"}


# ------------------------------------------------------------ 场景一：单申请可批
def test_single_safe_application_approved(client):
    payload = {"application_id": "WO-1001", "links": [_link("A1", "C1")]}
    r = client.post("/maintenance/applications", json=payload)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "approved"
    assert data["unreachable_devices"] == []
    assert data["considered_applications"] == ["WO-1001"]
    assert data["links"] == [["A1", "C1"]]
    assert data["created_at"] is not None and data["closed_at"] is None

    # 已落库，可按号查回
    got = client.get("/maintenance/applications/WO-1001").json()
    assert got["status"] == "approved"
    assert got["links"] == [["A1", "C1"]]


def test_non_protected_device_loss_still_approved(client):
    """D 不是保通设备：唯一通道停掉只丢 D，许可照发。"""
    payload = {"application_id": "WO-1010", "links": [_link("A1", "D"), _link("A2", "D")]}
    r = client.post("/maintenance/applications", json=payload)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"


# ------------------------------------------------------------ 场景二：会断网被拒并列出失联设备
def test_application_disconnecting_protected_device_rejected(client):
    # C2 仅经 A2-C2 单归属接入，停掉即与入口失联；C2 是保通设备 => 拒绝
    payload = {"application_id": "WO-2001", "links": [_link("A2", "C2")]}
    r = client.post("/maintenance/applications", json=payload)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "rejected"
    assert data["unreachable_devices"] == ["C2"]
    assert data["considered_applications"] == ["WO-2001"]
    # 被拒申请不落库，查号 404，列表里也没有
    assert client.get("/maintenance/applications/WO-2001").status_code == 404
    assert client.get("/maintenance/applications").json() == []


# ------------------------------------------------------------ 场景三：许可叠加判定（核心规则）
def test_two_individually_safe_applications_conflict_together(client):
    """两份申请各自可批；同时生效后 C3 双路全断，第二份必须被拒并列出 C3。"""
    r1 = client.post(
        "/maintenance/applications",
        json={"application_id": "WO-3001", "links": [_link("A1", "C3")]},
    )
    assert r1.status_code == 200 and r1.json()["status"] == "approved"

    r2 = client.post(
        "/maintenance/applications",
        json={"application_id": "WO-3002", "links": [_link("A2", "C3")]},
    )
    assert r2.status_code == 200, r2.text
    data = r2.json()
    assert data["status"] == "rejected"
    assert data["unreachable_devices"] == ["C3"]
    # considered 中同时包含未结单的既有许可与本次申请
    assert data["considered_applications"] == ["WO-3001", "WO-3002"]
    # 被拒不影响既有许可
    assert client.get("/maintenance/applications/WO-3001").json()["status"] == "approved"

    # 第一份结单后，同链路的新申请即可获批（其它许可占用已解除）
    rc = client.post("/maintenance/applications/WO-3001/close")
    assert rc.status_code == 200 and rc.json()["status"] == "closed"
    r3 = client.post(
        "/maintenance/applications",
        json={"application_id": "WO-3003", "links": [_link("A2", "C3")]},
    )
    assert r3.status_code == 200 and r3.json()["status"] == "approved"


def test_close_releases_only_own_links(client):
    """两份许可共用部分断链视角时，结单只解除本许可占用。"""
    client.post(
        "/maintenance/applications",
        json={"application_id": "WO-4001", "links": [_link("A1", "D"), _link("A1", "C1")]},
    ).raise_for_status()
    client.post(
        "/maintenance/applications",
        json={"application_id": "WO-4002", "links": [_link("A2", "D")]},
    ).raise_for_status()

    # 结单 4002：A2-D 解除，但 4001 的 A1-D/A1-C1 仍按断开计算
    rc = client.post("/maintenance/applications/WO-4002/close")
    assert rc.status_code == 200
    assert rc.json()["links"] == [["A2", "D"]]

    # 此时再停 A2-C2：C2 的唯一上联被断 => 拒绝，且不影响既有许可
    r = client.post(
        "/maintenance/applications",
        json={"application_id": "WO-4003", "links": [_link("A2", "C2")]},
    )
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert r.json()["unreachable_devices"] == ["C2"]
    rows_now = {x["application_id"]: x["status"] for x in client.get("/maintenance/applications").json()}
    assert rows_now == {"WO-4001": "approved", "WO-4002": "closed"}

    # 结单 4001 后 A1-C1 占用解除；双归属的 C1 仍可达，单停 A1-C1 类申请可批
    client.post("/maintenance/applications/WO-4001/close").raise_for_status()
    r2 = client.post(
        "/maintenance/applications",
        json={"application_id": "WO-4004", "links": [_link("A1", "C1")]},
    )
    assert r2.status_code == 200 and r2.json()["status"] == "approved"

    rows = {x["application_id"]: x["status"] for x in client.get("/maintenance/applications").json()}
    assert rows == {"WO-4001": "closed", "WO-4002": "closed", "WO-4004": "approved"}


# ------------------------------------------------------------ 场景四：幂等、冲突与结单语义
def test_same_id_same_links_is_idempotent(client):
    payload = {"application_id": "WO-5001", "links": [_link("A1", "C1")]}
    first = client.post("/maintenance/applications", json=payload).json()
    second = client.post("/maintenance/applications", json=payload).json()
    assert first["status"] == second["status"] == "approved"
    assert first["created_at"] == second["created_at"]
    # 只落了一条记录
    assert len(client.get("/maintenance/applications").json()) == 1


def test_same_id_different_links_conflicts_even_after_close(client):
    payload = {"application_id": "WO-5002", "links": [_link("A1", "C1")]}
    assert client.post("/maintenance/applications", json=payload).json()["status"] == "approved"
    # 生效期间换链路 => 409
    r = client.post(
        "/maintenance/applications",
        json={"application_id": "WO-5002", "links": [_link("A2", "C2")]},
    )
    assert r.status_code == 409
    assert "WO-5002" in r.json()["detail"]

    # 结单后同号原链路重试：回显 closed，不重新占用
    client.post("/maintenance/applications/WO-5002/close").raise_for_status()
    again = client.post("/maintenance/applications", json=payload).json()
    assert again["status"] == "closed"
    assert again["closed_at"] is not None

    # 结单后同号换链路依旧冲突
    r2 = client.post(
        "/maintenance/applications",
        json={"application_id": "WO-5002", "links": [_link("A2", "C2")]},
    )
    assert r2.status_code == 409


def test_close_unknown_id_404_and_idempotent_close(client):
    assert client.post("/maintenance/applications/NOPE/close").status_code == 404

    client.post(
        "/maintenance/applications",
        json={"application_id": "WO-5003", "links": [_link("A1", "C1")]},
    ).raise_for_status()
    c1 = client.post("/maintenance/applications/WO-5003/close").json()
    c2 = client.post("/maintenance/applications/WO-5003/close").json()
    assert c1["status"] == c2["status"] == "closed"
    assert c1["closed_at"] == c2["closed_at"]


# ------------------------------------------------------------ 场景五：并发提交
# 说明：httpx 的 TestClient 不保证多线程共享一个 client 时的传输安全，因此并发
# 用例直接在多线程中驱动 MaintenanceService（业务锁的真实所在）；HTTP 编解码
# 由其余串行用例覆盖。
def test_concurrent_individually_safe_but_jointly_dangerous(client):
    """并发提交 WO-6001(停 A1-C3) 与 WO-6002(停 A2-C3)：各自可批、同时生效断网，只允许一个获批。"""
    from app.maintenance.models import MaintenanceApplicationRequest, MaintenanceLink
    from app.maintenance.service import get_maintenance_service

    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list = []

    def worker(wo_id: str, a: str, b: str):
        try:
            barrier.wait()
            svc = get_maintenance_service()
            out = svc.submit(MaintenanceApplicationRequest(
                application_id=wo_id, links=[MaintenanceLink(a=a, b=b)]
            ))
            results.append(out)
        except BaseException as exc:  # pragma: no cover - 并发失败时留证据
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("WO-6001", "A1", "C3"))
    t2 = threading.Thread(target=worker, args=("WO-6002", "A2", "C3"))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert not errors
    statuses = sorted((r["application_id"], r["status"]) for r in results)
    # 谁先抢到写锁不确定，但必然一个 approved、一个 rejected
    assert statuses in (
        [("WO-6001", "approved"), ("WO-6002", "rejected")],
        [("WO-6001", "rejected"), ("WO-6002", "approved")],
    )
    assert sorted(r["status"] for r in results) == ["approved", "rejected"]
    rejected = next(r for r in results if r["status"] == "rejected")
    assert rejected["unreachable_devices"] == ["C3"]
    assert sorted(rejected["considered_applications"]) == ["WO-6001", "WO-6002"]
    # 落库记录恰好一条 approved，被拒申请不落库
    rows = client.get("/maintenance/applications").json()
    assert len(rows) == 1 and rows[0]["status"] == "approved"


def test_concurrent_same_id_same_links_single_approved(client):
    """同号同链路并发重试：只产生一条 approved，两个线程都拿到 approved 回显。"""
    from app.maintenance.models import MaintenanceApplicationRequest, MaintenanceLink
    from app.maintenance.service import get_maintenance_service

    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list = []

    def worker():
        try:
            barrier.wait()
            svc = get_maintenance_service()
            out = svc.submit(MaintenanceApplicationRequest(
                application_id="WO-6003", links=[MaintenanceLink(a="A1", b="C1")]
            ))
            results.append(out)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(results) == 2
    assert all(r["status"] == "approved" for r in results)
    assert len({r["created_at"] for r in results}) == 1
    assert len(client.get("/maintenance/applications").json()) == 1


def test_concurrent_stress_mixed_applications_never_break_protection(client):
    """8 线程混合并发：任意时刻已批准链路的并集都不得使保通设备失联。"""
    from app.maintenance.models import MaintenanceApplicationRequest, MaintenanceLink
    from app.maintenance.service import get_maintenance_service
    from app.maintenance.topology import reachable_from

    svc = get_maintenance_service()
    topo = svc.topo
    candidates = [("A1", "C3"), ("A2", "C3"), ("A1", "C1"), ("A2", "C1"),
                  ("A1", "D"), ("A2", "D"), ("E", "A1"), ("A1", "A2")]
    start = threading.Barrier(len(candidates))
    errors: list = []

    def worker(idx: int):
        a, b = candidates[idx]
        try:
            start.wait()
            svc.submit(MaintenanceApplicationRequest(
                application_id=f"WO-STRESS-{idx}", links=[MaintenanceLink(a=a, b=b)]
            ))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(candidates))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors

    # 最终全部已批准许可叠加后，保通设备必须仍然全部可达（这是服务的不变量）
    occupied = svc.store.approved_links()
    reachable = reachable_from(topo.entry, topo.adjacency, frozenset(occupied))
    assert topo.protected_devices <= set(reachable)
    summary = svc.list_applications("approved")
    # E-A1 与 A1-A2 同时被占会使 C2 经 A2 仍可达但 A1 侧... 具体拒绝数不锁死，
    # 只断言至少存在被拒（竞争确实发生过）且不变量成立
    assert len(summary) < len(candidates)


def test_cross_process_concurrency_serialized_by_sqlite_write_lock(tmp_path):
    """两个独立 OS 进程同时提交各自安全、同时生效会断 C3 的申请：恰好一个获批。

    以 subprocess 启动两个各自持有独立 SQLite 连接的进程打同一个库文件，
    验证 BEGIN IMMEDIATE 的跨进程串行化（进程内 RLock 在这种场景下不参与）。
    """
    import os
    import subprocess
    import sys as _sys

    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    worker = root / "tests" / "_xp_submit.py"
    db_path = str(tmp_path / "cross.db")
    topo_path = str(root / "config" / "topology.json")
    go_file = tmp_path / "go"
    env = dict(os.environ)
    # 把子进程需要的代码目录 / 依赖目录显式传进去（子进程以 -I 运行）
    env["XP_EXTRA_PATHS"] = os.pathsep.join(
        p for p in [str(root), *[p for p in _sys.path if "pylibs" in p or "pytools" in p]] if p
    )

    common = [_sys.executable, "-I", str(worker), db_path, topo_path, str(go_file)]
    p1 = subprocess.Popen(common + ["WO-XP-1", "A1", "C3"], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen(common + ["WO-XP-2", "A2", "C3"], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    # 两个进程都已启动并在等待 go 信号后，统一放行，制造真并发
    import time
    time.sleep(1.0)
    go_file.write_text("go", encoding="utf-8")
    out1, err1 = p1.communicate(timeout=30)
    out2, err2 = p2.communicate(timeout=30)
    assert p1.returncode == 0 and p2.returncode == 0, (out1, err1, out2, err2)

    outcomes = sorted([json.loads(out1.strip().splitlines()[-1]),
                       json.loads(out2.strip().splitlines()[-1])],
                      key=lambda x: x["application_id"])
    assert sorted(o["status"] for o in outcomes) == ["approved", "rejected"]
    rejected = next(o for o in outcomes if o["status"] == "rejected")
    assert rejected["unreachable_devices"] == ["C3"]

    # 主进程另开连接核对磁盘上的最终事实：恰好一条 approved
    from app.maintenance.store import PermitStore
    checker = PermitStore(db_path)
    rows = checker.list_all()
    assert len(rows) == 1 and rows[0]["status"] == "approved"
    assert rows[0]["application_id"] in ("WO-XP-1", "WO-XP-2")
    checker.close()


# ------------------------------------------------------------ 场景六：输入校验
def test_validation_errors(client):
    bad_cases = [
        {"application_id": "  ", "links": []},  # 空申请号
        {"application_id": "WO-7001", "links": [_link("A1", "A1")]},  # 自环
        {"application_id": "WO-7002", "links": [_link("A1", "C1"), _link("C1", "A1")]},  # 重复链路
        {"application_id": "WO-7003", "links": [{"a": "E", "b": "GHOST"}]},  # 未知设备
        {"application_id": "WO-7004", "links": [{"a": "E", "b": "C1"}]},  # 拓扑中不存在的链路
    ]
    for payload in bad_cases:
        r = client.post("/maintenance/applications", json=payload)
        # 模型层问题为 422；拓扑成员问题由服务层判 409
        assert r.status_code in (409, 422), payload


def test_empty_links_application_approved(client):
    r = client.post("/maintenance/applications", json={"application_id": "WO-7010", "links": []})
    assert r.status_code == 200 and r.json()["status"] == "approved"


# ------------------------------------------------------------ 场景七：重启持久化与写入失败
def test_state_survives_store_restart(tmp_path, client):
    from app.maintenance.models import MaintenanceApplicationRequest, MaintenanceLink

    db = tmp_path / "persist.db"
    topo = load_topology()
    store = PermitStore(db)
    svc = MaintenanceService(topo, store)
    reset_maintenance_service(svc)

    req1 = MaintenanceApplicationRequest(
        application_id="WO-8001", links=[MaintenanceLink(a="A1", b="C1")]
    )
    assert svc.submit(req1)["status"] == "approved"
    store.close()

    # 模拟进程重启：新 store 指向同一个数据库文件
    store2 = PermitStore(db)
    svc2 = MaintenanceService(topo, store2)
    got = svc2.get("WO-8001")
    assert got["status"] == "approved"
    assert got["links"] == [["A1", "C1"]]

    # 未结单许可在重启后仍参与断链计算：叠加停 A1-A2 后 C1 仍经 E-A1 可达 => 可批
    req2 = MaintenanceApplicationRequest(
        application_id="WO-8002", links=[MaintenanceLink(a="A1", b="A2")]
    )
    assert svc2.submit(req2)["status"] == "approved"

    # 重启后结单旧许可，仅解除 WO-8001 的占用
    closed = svc2.close("WO-8001")
    assert closed["status"] == "closed"
    assert svc2.get("WO-8001")["status"] == "closed"
    assert svc2.get("WO-8002")["status"] == "approved"
    store2.close()


def test_persistence_failure_keeps_original_state(client, monkeypatch):
    """模拟落盘失败：不返回获批，且内存 / 磁盘中都没有该申请。"""
    from app.maintenance import service as service_mod

    def boom(*args, **kwargs):
        raise sqlite3_error()

    monkeypatch.setattr(service_mod.PermitStore, "insert_approved", boom)
    r = client.post(
        "/maintenance/applications",
        json={"application_id": "WO-9001", "links": [_link("A1", "C1")]},
    )
    assert r.status_code == 500
    assert client.get("/maintenance/applications/WO-9001").status_code == 404
    assert client.get("/maintenance/applications").json() == []


def sqlite3_error():
    import sqlite3

    return sqlite3.OperationalError("simulated disk I/O failure")


# ------------------------------------------------------------ 场景八：列表过滤与链路规范化
def test_list_filter_and_link_normalization(client):
    client.post(
        "/maintenance/applications",
        json={"application_id": "WO-9101", "links": [_link("C1", "A1")]},  # 反向书写
    ).raise_for_status()
    client.post(
        "/maintenance/applications",
        json={"application_id": "WO-9102", "links": [_link("A1", "C3")]},
    ).raise_for_status()
    client.post("/maintenance/applications/WO-9102/close").raise_for_status()

    approved = client.get("/maintenance/applications", params={"status": "approved"}).json()
    closed = client.get("/maintenance/applications", params={"status": "closed"}).json()
    assert [x["application_id"] for x in approved] == ["WO-9101"]
    assert [x["application_id"] for x in closed] == ["WO-9102"]
    # 反向书写的链路被规范化
    assert approved[0]["links"] == [["A1", "C1"]]

    bad = client.get("/maintenance/applications", params={"status": "rejected"})
    # rejected 不落库，该过滤值非法 => 409；同时确认列表里确实没有被拒记录
    assert bad.status_code == 409
    assert all(x["status"] in ("approved", "closed") for x in client.get("/maintenance/applications").json())


def test_json_file_example_payloads_match_topology(client):
    """examples 下的示例请求必须与固定拓扑一致，可直接在 /docs 演示。"""
    base = __import__("pathlib").Path(__file__).resolve().parents[1] / "examples" / "maintenance"
    for name in ("app_safe_a1c3.json", "app_safe_d.json", "app_rejected_c2.json",
                 "app_second_cut_rejected.json"):
        payload = json.loads((base / name).read_text(encoding="utf-8"))
        r = client.post("/maintenance/applications", json=payload)
        assert r.status_code == 200, (name, r.text)
        assert r.json()["status"] == payload["_expected_status"], name
