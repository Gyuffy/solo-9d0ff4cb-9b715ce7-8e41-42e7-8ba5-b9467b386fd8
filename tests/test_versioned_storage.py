"""历史版本磁盘占用与版本不可变性测试。

场景（对应任务书）：四块布 A、B、C、D 排成一行，A、D 分属两班的署名片，
每班至少领一片；BC、CD 各一道缝已登记拆除；逐道补记 AB 间的 64 道缝，
每道备注为独立生成的 300 位随机字母数字串，每记一道试算一次。
"""

import json
import os
import random
import sqlite3
import string

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

GROWTH_BUDGET = 384 * 1024  # 全部持久文件合计增长不超过 384 KiB


def _scenario_payload():
    seams = [
        {"code": "BC", "a": "B", "b": "C", "length": 5},
        {"code": "CD", "a": "C", "b": "D", "length": 5},
    ] + [
        {"code": f"AB{i}", "a": "A", "b": "B", "length": 1} for i in range(1, 65)
    ]
    return {
        "name": "四布片返工清单",
        "pieces": [{"code": c} for c in "ABCD"],
        "classes": [
            {"name": "一班", "min_pieces": 1, "signed_codes": ["A"]},
            {"name": "二班", "min_pieces": 1, "signed_codes": ["D"]},
        ],
        "seams": seams,
    }


def _random_note(rng):
    return "".join(rng.choices(string.ascii_letters + string.digits, k=300))


def _dir_total(path):
    return sum(
        f.stat().st_size for f in path.iterdir() if f.is_file()
    )


def _register_64_cuts(client, mid, rng, operator="王老师"):
    """逐道补记 64 道缝并每道试算一次，返回 64 个版号。"""
    plan_ids = []
    for i in range(1, 65):
        r = client.post(
            f"/api/manifests/{mid}/cuts",
            json={"seam_code": f"AB{i}", "operator": operator, "note": _random_note(rng)},
        )
        assert r.status_code == 200, r.text
        plan = client.post(f"/api/manifests/{mid}/plans")
        assert plan.status_code == 200, plan.text
        plan_ids.append(plan.json()["id"])
    return plan_ids


@pytest.fixture()
def workshop(tmp_path, monkeypatch):
    db_file = tmp_path / "quilt.db"
    monkeypatch.setenv("QUILT_DB_PATH", str(db_file))
    with TestClient(app) as client:
        yield client, tmp_path


def test_version_storage_growth_within_budget(workshop):
    """64 道补记 + 每道一次试算：持久文件合计增长 ≤ 384 KiB，版号各自独立。"""
    client, data_dir = workshop
    rng = random.Random(20261212)

    mid = client.post("/api/manifests", json=_scenario_payload()).json()["id"]
    # BC、CD 已登记拆除（补记前的台账状态）
    client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "BC", "operator": "王老师"})
    client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "CD", "operator": "王老师"})

    baseline = _dir_total(data_dir)  # 正常停服时计量（连接已随请求关闭、WAL 已归并）
    plan_ids = _register_64_cuts(client, mid, rng)
    growth = _dir_total(data_dir) - baseline

    assert len(set(plan_ids)) == 64, "每次试算都要给独立版号"
    assert growth <= GROWTH_BUDGET, (
        f"持久文件合计增长 {growth} B（{growth / 1024:.1f} KiB）超过 384 KiB 预算"
    )


def test_version_immutable_after_undo_reregister_and_restart(workshop):
    """撤销一道缝的实拆记录再换人登记，重启后按版号查询仍读到该版原响应。"""
    client, _ = workshop
    rng = random.Random(20261212)
    mid = client.post("/api/manifests", json=_scenario_payload()).json()["id"]
    client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "BC"})
    client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "CD"})
    plan_ids = _register_64_cuts(client, mid, rng)

    version = plan_ids[31]  # 取中间一版
    original = client.get(f"/api/manifests/{mid}/plans/{version}").json()
    assert original["rework"]["cut_total_count"] == 2 + 32

    # 撤销 AB1 的实拆登记，换人（李老师）重新登记同一道缝
    seams = client.get(f"/api/manifests/{mid}").json()["seams"]
    ab1 = next(s for s in seams if s["code"] == "AB1")
    r = client.delete(f"/api/manifests/{mid}/cuts/{ab1['id']}")
    assert r.status_code == 200 and r.json()["deleted"] == 1
    r = client.post(
        f"/api/manifests/{mid}/cuts",
        json={"seam_code": "AB1", "operator": "李老师", "note": _random_note(rng)},
    )
    assert r.status_code == 200 and r.json()["duplicate"] is False

    # 模拟重启：全新客户端、同一 SQLite 库文件
    with TestClient(app) as client2:
        reread = client2.get(f"/api/manifests/{mid}/plans/{version}").json()
        assert reread == original, "重启后按版号查询必须读到与该版试算响应相同的全部字段"
        rec = next(x for x in reread["rework"]["cut_records"] if x["seam_code"] == "AB1")
        assert rec["operator"] == "王老师", "历史版保持登记当时的台账"

        # 当前台账已更正：新试算版本反映李老师，历史版不受影响
        new_plan = client2.post(f"/api/manifests/{mid}/plans").json()
        rec_new = next(
            x for x in new_plan["rework"]["cut_records"] if x["seam_code"] == "AB1"
        )
        assert rec_new["operator"] == "李老师"
        assert client2.get(f"/api/manifests/{mid}/plans/{version}").json() == original


def test_version_snapshot_internally_consistent(workshop):
    """同一版的实拆明细与返工建议对应同一时刻的台账。"""
    client, _ = workshop
    rng = random.Random(99)
    mid = client.post("/api/manifests", json=_scenario_payload()).json()["id"]
    client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "BC"})
    client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "CD"})
    plan_ids = _register_64_cuts(client, mid, rng)

    for step, plan_id in ((10, plan_ids[9]), (32, plan_ids[31]), (64, plan_ids[63])):
        plan = client.get(f"/api/manifests/{mid}/plans/{plan_id}").json()
        rework = plan["rework"]
        records = rework["cut_records"]
        # 明细条数与汇总一致，且正好是第 step 道补记后的台账（BC、CD + step 道 AB）
        assert len(records) == rework["cut_total_count"] == 2 + step
        assert {r["seam_code"] for r in records} == {"BC", "CD"} | {
            f"AB{i}" for i in range(1, step + 1)
        }
        # 返工建议里点名的清单外实拆缝与明细一一对应（同一时刻的台账）
        extra_codes = {x["code"] for x in rework["extra_than_last_plan"]}
        assert extra_codes == {r["seam_code"] for r in records}
        hint_text = "\n".join(rework["rework_hints"])
        for code in extra_codes:
            assert code in hint_text


# ---------------------------------------------------------------------------
# 旧库兼容：原接口可查历史版
# ---------------------------------------------------------------------------

OLD_SCHEMA = """
CREATE TABLE manifests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    feasible INTEGER NOT NULL,
    total_cut_length REAL,
    cut_seam_ids TEXT NOT NULL DEFAULT '[]',
    assignment TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}'
);
"""

OLD_RESULT = {
    "status": "infeasible",
    "reason": "旧库历史版",
    "masks_evaluated": 16,
    "rework": {
        "reason": "当前剩余缝线下分不出符合要求的两片",
        "remaining_components": [],
        "cut_records": [
            {
                "id": 1, "manifest_id": 1, "seam_id": 9, "operator": "老王",
                "note": "旧格式备注", "cut_at": "2026-01-01T00:00:00Z",
                "seam_code": "BC", "seam_length": 5.0,
                "a_code": "B", "b_code": "C", "piece_a_id": 2, "piece_b_id": 3,
            }
        ],
        "cut_total_count": 1,
        "cut_total_length": 5.0,
        "extra_than_last_plan": [],
        "rework_hints": ["旧库提示"],
        "minimal_restore": None,
        "single_restore_options": [],
    },
}


def test_old_database_versions_remain_queryable(tmp_path, monkeypatch):
    """旧库（无 cut_entries、plans 无 cut_entry_ids）升级后历史版原样可查。"""
    db_file = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(OLD_SCHEMA)
    conn.execute(
        "INSERT INTO manifests (id, name, note, created_at) VALUES (1, '旧清单', '', '2026-01-01T00:00:00Z')"
    )
    conn.execute(
        """
        INSERT INTO plans (id, manifest_id, created_at, feasible, total_cut_length,
                           cut_seam_ids, assignment, result_json)
        VALUES (7, 1, '2026-01-01T00:00:01Z', 0, NULL, '[]', '{}', ?)
        """,
        (json.dumps(OLD_RESULT, ensure_ascii=False),),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("QUILT_DB_PATH", str(db_file))
    with TestClient(app) as client:
        # 迁移后 plans 表多了 cut_entry_ids 列，历史行保持 NULL
        conn = sqlite3.connect(str(db_file))
        cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)")}
        assert "cut_entry_ids" in cols
        assert conn.execute("SELECT cut_entry_ids FROM plans WHERE id = 7").fetchone()[0] is None
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='cut_entries'"
        ).fetchone() is not None
        conn.close()

        # 原接口按版号查询：全部字段与旧格式落库时一致
        r = client.get("/api/manifests/1/plans/7")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["id"] == 7 and body["feasible"] is False
        assert body["rework"]["cut_records"][0]["note"] == "旧格式备注"
        assert body["rework"]["cut_records"][0]["operator"] == "老王"
        assert body["rework"]["rework_hints"] == ["旧库提示"]
        # 列表与最新版接口同样可用
        assert client.get("/api/manifests/1/plans/latest").json()["id"] == 7
        items = client.get("/api/manifests/1/plans").json()["items"]
        assert [it["id"] for it in items] == [7]
