"""跨进程并发自测的独立 worker 脚本（由 test_maintenance.py 以 subprocess 启动）。

用法：
    python _xp_submit.py <db_path> <topo_path> <go_file> <wo_id> <a> <b>

进程先等待 go_file 出现（实现两个进程同时起跑），再各自以独立 SQLite 连接
打开同一个数据库提交申请，结果以单行 JSON 打到 stdout。
"""

from __future__ import annotations

import json
import os
import sys
import time

# 子进程可能以 `python -I` 启动，site 目录不在 sys.path，由父进程通过环境变量传入
for p in reversed(os.environ.get("XP_EXTRA_PATHS", "").split(os.pathsep)):
    if p and p not in sys.path:
        sys.path.insert(0, p)


def main() -> int:
    db_path, topo_path, go_file, wo_id, a, b = sys.argv[1:7]

    # 等待开赛信号，最多等 20 秒，避免异常时永久挂起
    deadline = time.time() + 20
    while not os.path.exists(go_file):
        if time.time() > deadline:
            print(json.dumps({"fatal": "go_file timeout"}))
            return 2
        time.sleep(0.01)

    from app.maintenance.models import MaintenanceApplicationRequest, MaintenanceLink
    from app.maintenance.service import MaintenanceService
    from app.maintenance.store import PermitStore
    from app.maintenance.topology import load_topology

    svc = MaintenanceService(load_topology(topo_path), PermitStore(db_path))
    out = svc.submit(
        MaintenanceApplicationRequest(application_id=wo_id, links=[MaintenanceLink(a=a, b=b)])
    )
    print(json.dumps({
        "application_id": out["application_id"],
        "status": out["status"],
        "unreachable_devices": out.get("unreachable_devices", []),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
