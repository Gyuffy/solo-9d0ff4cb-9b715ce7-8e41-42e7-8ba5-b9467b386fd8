#!/usr/bin/env python3
"""返工清单历史版本磁盘占用实测（仅用标准库发 HTTP）。

场景：四块布 A、B、C、D 排一行，A、D 分属两班署名片，每班至少一片；
BC、CD 已登记拆除；逐道补记 AB 间的 64 道缝（每道备注为独立生成的
300 位随机字母数字串），每记一道试算一次。补记前后均在正常停服时计量，
全部持久文件合计增长不得超过 384 KiB；随后验证撤销+换人登记+重启后
按版号查询仍读到该版试算响应的全部字段。

用法：
    python scripts/storage_check.py            # 进程内临时服务 + 临时库，自测
    python scripts/storage_check.py --keep-dir # 保留数据目录便于排查

退出码 0 表示全部检查通过。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import string
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BUDGET = 384 * 1024
CUT_COUNT = 64
OPERATOR_FIRST = "王老师"
OPERATOR_SECOND = "李老师"


def dir_total(path: str) -> int:
    return sum(
        os.path.getsize(os.path.join(path, f))
        for f in os.listdir(path)
        if os.path.isfile(os.path.join(path, f))
    )


def call(base: str, method: str, path: str, body=None, expect: int = 200):
    url = base + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw, status = resp.read().decode("utf-8"), resp.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode("utf-8", errors="replace"), e.code
    if status != expect:
        raise AssertionError(f"{method} {path} 期望 {expect}，实际 {status}：{raw[:300]}")
    return json.loads(raw) if raw else None


def wait_health(base: str, tries: int = 60) -> None:
    for _ in range(tries):
        try:
            if call(base, "GET", "/api/health").get("status") == "ok":
                return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("服务健康检查未通过")


def start_server(port: int, db_path: str):
    os.environ["QUILT_DB_PATH"] = db_path
    import uvicorn  # noqa: WPS433

    from app.main import app  # noqa: WPS433

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return server, thread


def stop_server(server, thread) -> None:
    """正常停服：优雅退出，让 SQLite 归并 WAL 后再计量。"""
    server.should_exit = True
    thread.join(timeout=15)


def scenario_payload() -> dict:
    seams = [
        {"code": "BC", "a": "B", "b": "C", "length": 5},
        {"code": "CD", "a": "C", "b": "D", "length": 5},
    ] + [
        {"code": f"AB{i}", "a": "A", "b": "B", "length": 1}
        for i in range(1, CUT_COUNT + 1)
    ]
    return {
        "name": "四布片返工清单（磁盘实测）",
        "pieces": [{"code": c} for c in "ABCD"],
        "classes": [
            {"name": "一班", "min_pieces": 1, "signed_codes": ["A"]},
            {"name": "二班", "min_pieces": 1, "signed_codes": ["D"]},
        ],
        "seams": seams,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="返工清单历史版本磁盘占用实测")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--keep-dir", action="store_true", help="保留临时数据目录")
    args = parser.parse_args()

    data_dir = tempfile.mkdtemp(prefix="quilt-storage-")
    db_path = os.path.join(data_dir, "quilt.db")
    base = f"http://127.0.0.1:{args.port}"
    rng = random.Random(20261212)
    rand_note = lambda: "".join(  # noqa: E731
        rng.choices(string.ascii_letters + string.digits, k=300)
    )

    print(f"数据目录：{data_dir}")
    server, thread = start_server(args.port, db_path)
    try:
        wait_health(base)
        mid = call(base, "POST", "/api/manifests", scenario_payload(), expect=201)["id"]
        # BC、CD 各一道缝，已登记拆除
        call(base, "POST", f"/api/manifests/{mid}/cuts", {"seam_code": "BC", "operator": OPERATOR_FIRST})
        call(base, "POST", f"/api/manifests/{mid}/cuts", {"seam_code": "CD", "operator": OPERATOR_FIRST})
    except Exception:
        stop_server(server, thread)
        raise

    # 正常停服，计量补记前的持久文件合计
    stop_server(server, thread)
    baseline = dir_total(data_dir)
    print(f"[1] 补记前（正常停服）持久文件合计：{baseline} B")

    # 逐道补记 64 道缝，每道备注 300 位随机串，每记一道试算一次
    server, thread = start_server(args.port, db_path)
    try:
        wait_health(base)
        plan_ids = []
        for i in range(1, CUT_COUNT + 1):
            call(base, "POST", f"/api/manifests/{mid}/cuts",
                 {"seam_code": f"AB{i}", "operator": OPERATOR_FIRST, "note": rand_note()})
            plan_ids.append(call(base, "POST", f"/api/manifests/{mid}/plans")["id"])
        assert len(set(plan_ids)) == CUT_COUNT, "每次试算都要给独立版号"
        version = plan_ids[CUT_COUNT // 2 - 1]
        original = call(base, "GET", f"/api/manifests/{mid}/plans/{version}")
    except Exception:
        stop_server(server, thread)
        raise

    # 正常停服，计量补记后的持久文件合计
    stop_server(server, thread)
    final = dir_total(data_dir)
    growth = final - baseline
    print(f"[2] 补记后（正常停服）持久文件合计：{final} B")
    print(f"    合计增长：{growth} B = {growth / 1024:.1f} KiB（预算 384 KiB）")
    ok_growth = growth <= BUDGET
    print(f"    [{'OK' if ok_growth else 'FAIL'}] 磁盘占用预算")

    # 撤销一道缝的实拆记录，换人重新登记；重启后按版号查询
    server, thread = start_server(args.port, db_path)
    try:
        wait_health(base)
        seams = call(base, "GET", f"/api/manifests/{mid}")["seams"]
        ab1 = next(s for s in seams if s["code"] == "AB1")
        call(base, "DELETE", f"/api/manifests/{mid}/cuts/{ab1['id']}")
        call(base, "POST", f"/api/manifests/{mid}/cuts",
             {"seam_code": "AB1", "operator": OPERATOR_SECOND, "note": rand_note()})
    except Exception:
        stop_server(server, thread)
        raise
    stop_server(server, thread)

    server, thread = start_server(args.port, db_path)
    try:
        wait_health(base)
        reread = call(base, "GET", f"/api/manifests/{mid}/plans/{version}")
        ok_immutable = reread == original
        print(f"[3] 撤销+换人登记+重启后按版号查询："
              f"{'逐字段一致' if ok_immutable else '不一致！'} "
              f"[{'OK' if ok_immutable else 'FAIL'}]")
        rec = next(x for x in reread["rework"]["cut_records"] if x["seam_code"] == "AB1")
        ok_operator = rec["operator"] == OPERATOR_FIRST
        print(f"[4] 历史版实拆明细仍登记 {OPERATOR_FIRST}："
              f"[{'OK' if ok_operator else 'FAIL'}]")
        new_plan = call(base, "POST", f"/api/manifests/{mid}/plans")
        rec_new = next(
            x for x in new_plan["rework"]["cut_records"] if x["seam_code"] == "AB1"
        )
        ok_live = rec_new["operator"] == OPERATOR_SECOND
        print(f"[5] 新试算版本反映更正后的台账（{OPERATOR_SECOND}）："
              f"[{'OK' if ok_live else 'FAIL'}]")
    finally:
        stop_server(server, thread)

    if not args.keep_dir:
        import shutil

        shutil.rmtree(data_dir, ignore_errors=True)
        print("临时数据目录已清理")
    else:
        print(f"数据目录保留于：{data_dir}")

    ok = ok_growth and ok_immutable and ok_operator and ok_live
    print("=" * 64)
    print("磁盘实测结果：" + ("全部通过 🎉" if ok else "存在失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
