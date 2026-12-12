#!/usr/bin/env python3
"""拼布拆缝清单 —— 关键功能端到端自测（仅用标准库发 HTTP）。

两种用法：
  1) 对已启动的服务自测（Docker Compose 起来后）：
       python scripts/selfcheck.py --base-url http://127.0.0.1:8000
     容器内：
       docker compose exec quilt-api python scripts/selfcheck.py
  2) 不依赖外部服务，脚本在进程内临时启动 uvicorn 并使用临时 SQLite：
       python scripts/selfcheck.py --serve

退出码 0 表示全部关键检查通过。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CHAIN = {
    "name": "自测·四片链拼布",
    "note": "selfcheck 自动创建",
    "pieces": [
        {"code": "P1", "label": "一班署名"},
        {"code": "P2", "label": ""},
        {"code": "P3", "label": ""},
        {"code": "P4", "label": "二班署名"},
    ],
    "classes": [
        {"name": "一班", "min_pieces": 1, "signed_codes": ["P1"]},
        {"name": "二班", "min_pieces": 1, "signed_codes": ["P4"]},
    ],
    "seams": [
        {"code": "S1", "a": "P1", "b": "P2", "length": 2},
        {"code": "S2", "a": "P2", "b": "P3", "length": 10},
        {"code": "S3", "a": "P3", "b": "P4", "length": 2},
    ],
}


class Checker:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []

    def call(self, method: str, path: str, body=None, expect: int = 200):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            status = e.code
        try:
            parsed = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            parsed = raw
        if status != expect:
            raise AssertionError(f"{method} {path} 期望 {expect}，实际 {status}：{raw[:300]}")
        return status, parsed

    def check(self, name: str, condition: bool, detail: str = ""):
        if condition:
            self.passed += 1
            print(f"  ✅ {name}")
        else:
            self.failed += 1
            self.failures.append(f"{name} {detail}")
            print(f"  ❌ {name} {detail}")

    def wait_health(self, tries: int = 60):
        for _ in range(tries):
            try:
                _, body = self.call("GET", "/api/health")
                if body.get("status") == "ok":
                    return True
            except Exception:
                time.sleep(0.5)
        return False


def run_scenario(c: Checker) -> None:
    print("\n[1] 健康检查与 /docs")
    assert c.wait_health(), "服务健康检查未通过"
    _, health = c.call("GET", "/api/health")
    c.check("health 返回 ok 且数据库可用", health.get("status") == "ok" and health.get("database") is True,
            str(health))
    with urllib.request.urlopen(c.base + "/docs", timeout=10) as r:
        docs_html = r.read().decode("utf-8", errors="replace")
    c.check("/docs Swagger 页面可访问", "swagger" in docs_html.lower() or "FastAPI" in docs_html)

    print("\n[2] 录入四片链清单（3 道缝）")
    _, m = c.call("POST", "/api/manifests", CHAIN, expect=201)
    mid = m["id"]
    c.check("清单 id 已分配", isinstance(mid, int))
    c.check("布片数=4、缝数=3", m["totals"]["piece_count"] == 4 and m["totals"]["seam_count"] == 3,
            str(m["totals"]))

    print("\n[3] 首次试算：最短待拆总长=2，拆 S3（同长确定性 tie-break）")
    _, plan = c.call("POST", f"/api/manifests/{mid}/plans")
    c.check("首版可行", plan.get("feasible") is True, json.dumps(plan, ensure_ascii=False)[:400])
    c.check("待拆总长 2.0", plan.get("total_cut_length") == 2.0, str(plan.get("total_cut_length")))
    c.check("待拆缝恰为 S3(P3-P4)", [s["code"] for s in plan.get("cut_seams", [])] == ["S3"],
            str([s["code"] for s in plan.get("cut_seams", [])]))
    assign = {a["piece_code"]: a["class_name"] for a in plan["assignment"]}
    c.check("归属：P1/P2/P3→一班，P4→二班",
            assign == {"P1": "一班", "P2": "一班", "P3": "一班", "P4": "二班"}, str(assign))
    c.check("两班署名均满足", all(cl["signed_ok"] for cl in plan["classes"]))
    c.check("枚举了 2^4=16 种分法", plan.get("masks_evaluated") == 16)

    print("\n[4] 登记实拆：清单内 S3 + 清单外 S2（重复登记幂等）")
    _, cut1 = c.call("POST", f"/api/manifests/{mid}/cuts",
                      {"seam_code": "S3", "operator": "王老师"})
    c.check("S3 首次登记 duplicate=False", cut1.get("duplicate") is False)
    _, cut1b = c.call("POST", f"/api/manifests/{mid}/cuts", {"seam_code": "S3"})
    c.check("S3 重复登记返回 duplicate=True 且不新增", cut1b.get("duplicate") is True)
    _, cut2 = c.call("POST", f"/api/manifests/{mid}/cuts",
                     {"seam_code": "S2", "operator": "王老师", "note": "清单外补拆"})
    c.check("清单外 S2 也可登记", cut2.get("duplicate") is False and cut2["cut"]["seam_code"] == "S2")
    _, detail = c.call("GET", f"/api/manifests/{mid}")
    c.check("实拆记录 2 条、已拆总长 12",
            detail["totals"]["cut_count"] == 2 and detail["totals"]["cut_length"] == 12.0,
            str(detail["totals"]))

    print("\n[5] 按剩下的缝重排：已分不出两片 → 实拆记录 + 返工提示")
    _, plan2 = c.call("POST", f"/api/manifests/{mid}/plans")
    c.check("第二版判定 infeasible", plan2.get("feasible") is False, plan2.get("reason", ""))
    rw = plan2.get("rework", {})
    c.check("返工响应含 2 条实拆记录", rw.get("cut_total_count") == 2 and len(rw.get("cut_records", [])) == 2)
    extra = {x["code"] for x in rw.get("extra_than_last_plan", [])}
    c.check("识别出清单外多拆的 S2", extra == {"S2"}, str(extra))
    mr = rw.get("minimal_restore") or {}
    c.check("最小返工：恢复 S3 一道即可",
            [s["code"] for s in mr.get("restore_seams", [])] == ["S3"] and mr.get("restore_count") == 1,
            json.dumps(mr, ensure_ascii=False)[:300])
    post = mr.get("post_restore_plan")
    c.check("恢复 S3 后新清单待拆总长为 0（S2 已是分界）",
            post is not None and post.get("total_cut_length") == 0.0, str(post))
    c.check("给出中文返工提示", any("恢复" in h for h in rw.get("rework_hints", [])))

    print("\n[6] 更正登记（撤销 S3）后重排 → 可行且无需再拆")
    s3_id = next(s["id"] for s in detail["seams"] if s["code"] == "S3")
    _, dele = c.call("DELETE", f"/api/manifests/{mid}/cuts/{s3_id}")
    c.check("撤销 S3 登记删除 1 条", dele.get("deleted") == 1, str(dele))
    _, plan3 = c.call("POST", f"/api/manifests/{mid}/plans")
    c.check("撤销后重新可行", plan3.get("feasible") is True, plan3.get("reason", ""))
    c.check("剩余缝下待拆缝为空、总长 0",
            plan3.get("cut_seam_count") == 0 and plan3.get("total_cut_length") == 0.0,
            json.dumps(plan3.get("cut_seams"), ensure_ascii=False))

    print("\n[7] 校验与 404")
    bad = dict(CHAIN)
    bad["pieces"] = [{"code": f"P{i}"} for i in range(17)]
    c.call("POST", "/api/manifests", bad, expect=422)
    c.check("17 块布片被 422 拒绝", True)
    c.call("GET", "/api/manifests/99999", expect=404)
    c.check("不存在清单返回 404", True)
    c.call("POST", f"/api/manifests/{mid}/cuts", {"seam_code": "NOPE"}, expect=404)
    c.check("登记不属于清单的缝返回 404", True)

    print("\n[8] 内置演示清单一键试算")
    _, demo = c.call("POST", "/api/demo/manifest", expect=201)
    dp = demo["plan"]
    c.check("演示清单首版可行", dp.get("feasible") is True)
    codes = sorted(a["piece_code"] for a in dp["assignment"])
    c.check("演示 8 片全部分配", codes == [f"P{i}" for i in range(1, 9)], str(codes))
    amap = {a["piece_code"]: a["class_name"] for a in dp["assignment"]}
    c.check("演示清单每条待拆缝都跨班",
            all(amap[s["a_code"]] != amap[s["b_code"]] for s in dp["cut_seams"]))
    c.check("演示两班片数与署名约束满足",
            all(cl["piece_count"] >= cl["min_pieces"] and cl["signed_ok"] for cl in dp["classes"]))

    print("\n[9] 清单列表与版本历史")
    _, listing = c.call("GET", "/api/manifests")
    c.check("清单列表非空", len(listing.get("items", [])) >= 2)
    _, hist = c.call("GET", f"/api/manifests/{mid}/plans")
    c.check("该清单留有 3 个试算版本", len(hist.get("items", [])) == 3, str(len(hist.get("items", []))))


def start_inprocess_server(port: int) -> str:
    db_dir = tempfile.mkdtemp(prefix="quilt-selfcheck-")
    os.environ["QUILT_DB_PATH"] = os.path.join(db_dir, "selfcheck.db")
    import uvicorn  # noqa: WPS433
    from app.main import app  # noqa: WPS433

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    return f"http://127.0.0.1:{port}"


def main() -> int:
    parser = argparse.ArgumentParser(description="拼布拆缝清单关键功能自测")
    parser.add_argument("--base-url", default=os.environ.get("QUILT_SELFCHECK_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--serve", action="store_true", help="进程内临时启动服务再自测")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    if args.serve:
        base = start_inprocess_server(args.port)
        print(f"已在进程内启动临时服务：{base}")
    else:
        base = args.base_url

    c = Checker(base)
    try:
        run_scenario(c)
    except Exception as exc:  # noqa: BLE001
        c.failed += 1
        c.failures.append(f"场景执行中断：{type(exc).__name__}: {exc}")
        print(f"\n💥 场景执行中断：{type(exc).__name__}: {exc}")

    print("\n" + "=" * 64)
    print(f"自测结果：通过 {c.passed} 项，失败 {c.failed} 项")
    if c.failures:
        print("失败明细：")
        for f in c.failures:
            print("  - " + f)
        return 1
    print("🎉 全部关键功能检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
