"""API 端到端测试：FastAPI TestClient + 临时 SQLite。"""

import os
import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


CHAIN_PAYLOAD = {
    "name": "四片链测试清单",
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


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_quilt.db"
    monkeypatch.setenv("QUILT_DB_PATH", str(db_file))
    with TestClient(app) as c:
        yield c


def test_health_and_docs(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/api/manifests/{manifest_id}/plans" in spec["paths"]
    assert "/api/manifests/{manifest_id}/cuts" in spec["paths"]


def test_create_and_solve_chain(client):
    r = client.post("/api/manifests", json=CHAIN_PAYLOAD)
    assert r.status_code == 201, r.text
    m = r.json()
    mid = m["id"]
    assert m["totals"]["piece_count"] == 4
    assert m["totals"]["seam_count"] == 3

    r = client.post(f"/api/manifests/{mid}/plans")
    assert r.status_code == 200, r.text
    plan = r.json()
    assert plan["feasible"] is True
    assert plan["total_cut_length"] == 2.0
    assert [s["code"] for s in plan["cut_seams"]] == ["S3"]
    assign = {a["piece_code"]: a["class_name"] for a in plan["assignment"]}
    assert assign == {"P1": "一班", "P2": "一班", "P3": "一班", "P4": "二班"}
    class_names = {c["class_name"]: c for c in plan["classes"]}
    assert class_names["一班"]["piece_codes"] == ["P1", "P2", "P3"]
    assert class_names["二班"]["piece_codes"] == ["P4"]
    assert all(c["signed_ok"] for c in plan["classes"])

    # 历史版本可查
    hist = client.get(f"/api/manifests/{mid}/plans").json()["items"]
    assert len(hist) == 1
    latest = client.get(f"/api/manifests/{mid}/plans/latest").json()
    assert latest["id"] == plan["id"]


def test_cut_planned_and_extra_then_replan_infeasible_with_rework(client):
    mid = client.post("/api/manifests", json=CHAIN_PAYLOAD).json()["id"]
    plan1 = client.post(f"/api/manifests/{mid}/plans").json()
    assert [s["code"] for s in plan1["cut_seams"]] == ["S3"]

    # 登记清单内的 S3
    r = client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "S3", "operator": "王老师"})
    assert r.status_code == 200, r.text
    assert r.json()["duplicate"] is False
    # 重复登记幂等
    r2 = client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "S3"})
    assert r2.status_code == 200 and r2.json()["duplicate"] is True

    # 再登记清单外的 S2（老师现场多拆）
    r = client.post(f"/api/manifests/{mid}/cuts",
                    json={"seam_code": "S2", "operator": "王老师", "note": "现场顺手拆了"})
    assert r.status_code == 200

    detail = client.get(f"/api/manifests/{mid}").json()
    assert detail["totals"]["cut_count"] == 2
    assert detail["totals"]["cut_length"] == 12.0
    assert {c["seam_code"] for c in detail["cuts"]} == {"S2", "S3"}

    # 下一份清单按剩下的缝重排 -> 分不出两片
    plan2 = client.post(f"/api/manifests/{mid}/plans").json()
    assert plan2["feasible"] is False
    rework = plan2["rework"]
    assert rework["cut_total_count"] == 2
    assert len(rework["cut_records"]) == 2
    extra_codes = {x["code"] for x in rework["extra_than_last_plan"]}
    assert extra_codes == {"S2"}  # S2 不在第一版清单
    assert rework["minimal_restore"]["restore_seams"][0]["code"] == "S3"
    assert any(o["code"] == "S3" for o in rework["single_restore_options"])
    assert any("返工" in h or "恢复" in h for h in rework["rework_hints"])
    # 恢复 S3 后的预案：S2 保持已拆作为分界，待拆总长 0
    post = rework["minimal_restore"]["post_restore_plan"]
    assert post is not None
    assert post["total_cut_length"] == 0.0


def test_undo_cut_and_replan_becomes_feasible(client):
    mid = client.post("/api/manifests", json=CHAIN_PAYLOAD).json()["id"]
    client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "S3"})
    client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "S2"})
    plan_bad = client.post(f"/api/manifests/{mid}/plans").json()
    assert plan_bad["feasible"] is False

    # 更正：撤销 S3 登记
    seam_s3_id = client.get(f"/api/manifests/{mid}").json()
    s3 = next(s for s in seam_s3_id["seams"] if s["code"] == "S3")
    r = client.delete(f"/api/manifests/{mid}/cuts/{s3['id']}")
    assert r.status_code == 200 and r.json()["deleted"] == 1

    plan_ok = client.post(f"/api/manifests/{mid}/plans").json()
    assert plan_ok["feasible"] is True
    # 剩余 S1、S3；S2 已拆。最优分法沿 S2 分界，剩余缝中无跨班缝
    assert plan_ok["total_cut_length"] == 0.0
    assert plan_ok["cut_seams"] == []


def test_register_unknown_seam_404(client):
    mid = client.post("/api/manifests", json=CHAIN_PAYLOAD).json()["id"]
    r = client.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "NOPE"})
    assert r.status_code == 404
    r = client.post(f"/api/manifests/{mid}/cuts", json={})
    assert r.status_code == 422


def test_manifest_not_found(client):
    assert client.get("/api/manifests/999").status_code == 404
    assert client.post("/api/manifests/999/plans").status_code == 404


def _dup_code(p):
    p["pieces"][0]["code"] = "P2"  # 与 P2 重复


def _unknown_signed(p):
    p["classes"][0]["signed_codes"].append("PX")


def _double_signed(p):
    p["classes"][1]["signed_codes"].append("P1")  # P1 已属一班


def _mins_exceed(p):
    p["classes"][0]["min_pieces"] = 3
    p["classes"][1]["min_pieces"] = 3  # 3+3 > 4


def _self_loop(p):
    p["seams"][0]["b"] = "P1"


def _unknown_endpoint(p):
    p["seams"][0]["a"] = "PX"


def _negative_length(p):
    p["seams"][0]["length"] = -1


@pytest.mark.parametrize("mutate,expected", [
    (_dup_code, 400),
    (_unknown_signed, 400),
    (_double_signed, 400),
    (_mins_exceed, 400),
    (_self_loop, 400),
    (_unknown_endpoint, 400),
    (_negative_length, 422),
])
def test_validation_errors(client, mutate, expected):
    payload = json.loads(json.dumps(CHAIN_PAYLOAD))
    mutate(payload)
    r = client.post("/api/manifests", json=payload)
    assert r.status_code == expected, (r.status_code, r.text)


def test_too_many_pieces_rejected(client):
    payload = {
        "name": "17片",
        "pieces": [{"code": f"P{i}"} for i in range(17)],
        "classes": [
            {"name": "一班", "min_pieces": 1, "signed_codes": []},
            {"name": "二班", "min_pieces": 1, "signed_codes": []},
        ],
        "seams": [],
    }
    r = client.post("/api/manifests", json=payload)
    assert r.status_code == 422


def test_demo_endpoint_returns_feasible_plan(client):
    r = client.post("/api/demo/manifest")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["plan"]["feasible"] is True
    plan = body["plan"]
    # 所有布片都恰好归属一个班
    codes = [a["piece_code"] for a in plan["assignment"]]
    assert sorted(codes) == [f"P{i}" for i in range(1, 9)]
    # 每条待拆缝确实跨班
    assign = {a["piece_code"]: a["class_name"] for a in plan["assignment"]}
    for s in plan["cut_seams"]:
        assert assign[s["a_code"]] != assign[s["b_code"]]
    # 每班片数满足下限且署名满足
    for c in plan["classes"]:
        assert c["piece_count"] >= c["min_pieces"]
        assert c["signed_ok"] is True


def test_incremental_piece_and_seam_entry(client):
    payload = {
        "name": "增量录入测试",
        "pieces": [{"code": "P1"}, {"code": "P2"}],
        "classes": [
            {"name": "一班", "min_pieces": 1, "signed_codes": ["P1"]},
            {"name": "二班", "min_pieces": 1, "signed_codes": ["P2"]},
        ],
        "seams": [],
    }
    mid = client.post("/api/manifests", json=payload).json()["id"]

    r = client.post(f"/api/manifests/{mid}/pieces", json={"code": "P3"})
    assert r.status_code == 201 and r.json()["code"] == "P3"
    r = client.post(f"/api/manifests/{mid}/pieces", json={"code": "P4"})
    assert r.status_code == 201
    # 重复布片编号
    assert client.post(f"/api/manifests/{mid}/pieces", json={"code": "P3"}).status_code == 400

    # 第一道缝不填编号 -> 自动 S1
    r = client.post(f"/api/manifests/{mid}/seams",
                    json={"a": "P1", "b": "P2", "length": 2})
    assert r.status_code == 201, r.text
    assert r.json()["code"] == "S1"
    assert client.post(f"/api/manifests/{mid}/seams",
                       json={"code": "S2", "a": "P2", "b": "P3", "length": 10}).status_code == 201
    assert client.post(f"/api/manifests/{mid}/seams",
                       json={"code": "S3", "a": "P3", "b": "P4", "length": 2}).status_code == 201
    # 重复缝编号 / 端点不存在 / 自环
    assert client.post(f"/api/manifests/{mid}/seams",
                       json={"code": "S2", "a": "P1", "b": "P3", "length": 1}).status_code == 400
    assert client.post(f"/api/manifests/{mid}/seams",
                       json={"a": "PX", "b": "P2", "length": 1}).status_code == 400
    assert client.post(f"/api/manifests/{mid}/seams",
                       json={"a": "P1", "b": "P1", "length": 1}).status_code == 400

    plan = client.post(f"/api/manifests/{mid}/plans").json()
    assert plan["feasible"] is True
    assert [s["code"] for s in plan["cut_seams"]] == ["S1"]
    assert plan["total_cut_length"] == 2.0
    assign = {a["piece_code"]: a["class_name"] for a in plan["assignment"]}
    assert assign == {"P1": "一班", "P2": "二班", "P3": "二班", "P4": "二班"}


def test_add_piece_beyond_max_16(client):
    payload = {
        "name": "16片上限",
        "pieces": [{"code": f"P{i}"} for i in range(16)],
        "classes": [
            {"name": "一班", "min_pieces": 1},
            {"name": "二班", "min_pieces": 1},
        ],
        "seams": [],
    }
    mid = client.post("/api/manifests", json=payload).json()["id"]
    r = client.post(f"/api/manifests/{mid}/pieces", json={"code": "P17"})
    assert r.status_code == 400


def test_persistence_across_connections(tmp_path, monkeypatch):
    db_file = tmp_path / "persist.db"
    monkeypatch.setenv("QUILT_DB_PATH", str(db_file))
    with TestClient(app) as c:
        r = c.post("/api/manifests", json=CHAIN_PAYLOAD)
        assert r.status_code == 201
        mid = r.json()["id"]
        c.post(f"/api/manifests/{mid}/cuts", json={"seam_code": "S1"})

    # 新客户端（模拟重启进程），同一 SQLite 文件数据仍在
    with TestClient(app) as c2:
        detail = c2.get(f"/api/manifests/{mid}").json()
        assert detail["name"] == "四片链测试清单"
        assert detail["totals"]["cut_count"] == 1
        assert detail["cuts"][0]["seam_code"] == "S1"
