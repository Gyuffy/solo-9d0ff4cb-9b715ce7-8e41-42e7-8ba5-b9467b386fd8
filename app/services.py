"""业务服务层：清单录入、试算、实拆登记与返工分析。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from . import solver
from .schemas import ManifestCreate, CutCreate, PieceIn, SeamIn


class ApiError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 读取/组装
# ---------------------------------------------------------------------------

def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _get_manifest_row(db: sqlite3.Connection, manifest_id: int) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM manifests WHERE id = ?", (manifest_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, f"清单 {manifest_id} 不存在")
    return row


def _pieces(db: sqlite3.Connection, manifest_id: int) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT * FROM pieces WHERE manifest_id = ? ORDER BY sort_order, id",
        (manifest_id,),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def _classes(db: sqlite3.Connection, manifest_id: int) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT * FROM classes WHERE manifest_id = ? ORDER BY sort_order, id",
        (manifest_id,),
    ).fetchall()
    result = []
    for r in rows:
        cls = _row_to_dict(r)
        signed = db.execute(
            """
            SELECT p.* FROM class_signed_pieces csp
            JOIN pieces p ON p.id = csp.piece_id
            WHERE csp.class_id = ? ORDER BY p.sort_order, p.id
            """,
            (cls["id"],),
        ).fetchall()
        cls["signed_pieces"] = [_row_to_dict(p) for p in signed]
        result.append(cls)
    return result


def _seams(db: sqlite3.Connection, manifest_id: int) -> list[dict[str, Any]]:
    rows = db.execute(
        """
        SELECT s.*, pa.code AS a_code, pb.code AS b_code
        FROM seams s
        JOIN pieces pa ON pa.id = s.piece_a_id
        JOIN pieces pb ON pb.id = s.piece_b_id
        WHERE s.manifest_id = ?
        ORDER BY s.sort_order, s.id
        """,
        (manifest_id,),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def _cuts(db: sqlite3.Connection, manifest_id: int) -> list[dict[str, Any]]:
    rows = db.execute(
        """
        SELECT cr.*, s.code AS seam_code, s.length AS seam_length,
               pa.code AS a_code, pb.code AS b_code, s.piece_a_id, s.piece_b_id
        FROM cut_records cr
        JOIN seams s ON s.id = cr.seam_id
        JOIN pieces pa ON pa.id = s.piece_a_id
        JOIN pieces pb ON pb.id = s.piece_b_id
        WHERE cr.manifest_id = ?
        ORDER BY cr.cut_at, cr.id
        """,
        (manifest_id,),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def _cut_seam_ids(db: sqlite3.Connection, manifest_id: int) -> set[int]:
    rows = db.execute(
        "SELECT seam_id FROM cut_records WHERE manifest_id = ?", (manifest_id,)
    ).fetchall()
    return {r["seam_id"] for r in rows}


def _latest_plan_row(db: sqlite3.Connection, manifest_id: int) -> Optional[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM plans WHERE manifest_id = ? ORDER BY id DESC LIMIT 1",
        (manifest_id,),
    ).fetchone()


def _archive_cuts(db: sqlite3.Connection, mid: int, cuts: list[dict[str, Any]]) -> None:
    """把当前台账中的实拆登记原样写入不可变存档（已存档的跳过）。

    历史试算版本只引用存档 id：备注等长文本全库只存一份；
    之后撤销/更正登记只动当前台账 cut_records，不改存档，
    已保存的版本按版号仍能还原出同一时刻的实拆明细。
    """
    for c in cuts:
        db.execute(
            """
            INSERT OR IGNORE INTO cut_entries
                (manifest_id, cut_id, seam_id, operator, note, cut_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (mid, c["id"], c["seam_id"], c["operator"], c["note"], c["cut_at"]),
        )


def _cut_views_by_ids(
    db: sqlite3.Connection, mid: int, cut_ids: list[int]
) -> list[dict[str, Any]]:
    """按存档 id 序列还原某版试算时刻的实拆明细（字段与顺序同 _cuts）。"""
    if not cut_ids:
        return []
    marks = ",".join("?" for _ in cut_ids)
    rows = db.execute(
        f"""
        SELECT ce.cut_id AS id, ce.manifest_id AS manifest_id, ce.seam_id AS seam_id,
               ce.operator AS operator, ce.note AS note, ce.cut_at AS cut_at,
               s.code AS seam_code, s.length AS seam_length,
               pa.code AS a_code, pb.code AS b_code, s.piece_a_id, s.piece_b_id
        FROM cut_entries ce
        JOIN seams s ON s.id = ce.seam_id
        JOIN pieces pa ON pa.id = s.piece_a_id
        JOIN pieces pb ON pb.id = s.piece_b_id
        WHERE ce.manifest_id = ? AND ce.cut_id IN ({marks})
        """,
        (mid, *cut_ids),
    ).fetchall()
    by_id = {r["id"]: _row_to_dict(r) for r in rows}
    return [by_id[cid] for cid in cut_ids if cid in by_id]


def _extra_view_from_cut(v: dict[str, Any]) -> dict[str, Any]:
    """由实拆明细行还原「清单外多拆」条目（字段与顺序同 _rework_payload 中的构造）。"""
    return {
        "seam_id": v["seam_id"],
        "code": v["seam_code"],
        "a_code": v["a_code"],
        "b_code": v["b_code"],
        "length": v["seam_length"],
        "operator": v["operator"],
        "cut_at": v["cut_at"],
        "note": v["note"],
    }


def _plan_public(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    data = json.loads(row["result_json"] or "{}")
    refs_raw = row["cut_entry_ids"] if "cut_entry_ids" in row.keys() else None
    if refs_raw:
        # 新格式：实拆明细/清单外明细存的是存档 id，读取时还原同一时刻的台账
        refs = json.loads(refs_raw)
        rework = data.get("rework")
        if isinstance(rework, dict):
            views = _cut_views_by_ids(db, row["manifest_id"], refs.get("records", []))
            rework["cut_records"] = views
            by_id = {v["id"]: v for v in views}
            rework["extra_than_last_plan"] = [
                _extra_view_from_cut(by_id[cid])
                for cid in refs.get("extra", [])
                if cid in by_id
            ]
    # 旧格式（cut_entry_ids 为 NULL）：result_json 内嵌完整明细，原样返回
    data["id"] = row["id"]
    data["manifest_id"] = row["manifest_id"]
    data["created_at"] = row["created_at"]
    data["feasible"] = bool(row["feasible"])
    return data


def build_manifest_detail(db: sqlite3.Connection, manifest_id: int) -> dict[str, Any]:
    m = _get_manifest_row(db, manifest_id)
    pieces = _pieces(db, manifest_id)
    classes = _classes(db, manifest_id)
    seams = _seams(db, manifest_id)
    cuts = _cuts(db, manifest_id)
    cut_ids = {c["seam_id"] for c in cuts}

    for s in seams:
        s["is_cut"] = s["id"] in cut_ids
        rec = next((c for c in cuts if c["seam_id"] == s["id"]), None)
        s["cut_record"] = rec

    cut_length = sum(c["seam_length"] for c in cuts)
    remaining_length = sum(s["length"] for s in seams if not s["is_cut"])

    latest = _latest_plan_row(db, manifest_id)
    return {
        "id": m["id"],
        "name": m["name"],
        "note": m["note"],
        "created_at": m["created_at"],
        "pieces": pieces,
        "classes": classes,
        "seams": seams,
        "cuts": cuts,
        "totals": {
            "piece_count": len(pieces),
            "class_count": len(classes),
            "seam_count": len(seams),
            "cut_count": len(cuts),
            "cut_length": round(cut_length, 6),
            "remaining_seam_count": len(seams) - len(cuts),
            "remaining_length": round(remaining_length, 6),
        },
        "latest_plan": _plan_public(db, latest) if latest else None,
    }


def list_manifests(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute(
        """
        SELECT m.*,
               (SELECT COUNT(*) FROM pieces p WHERE p.manifest_id = m.id) AS piece_count,
               (SELECT COUNT(*) FROM seams s WHERE s.manifest_id = m.id) AS seam_count,
               (SELECT COUNT(*) FROM cut_records c WHERE c.manifest_id = m.id) AS cut_count,
               (SELECT MAX(pl.id) FROM plans pl WHERE pl.manifest_id = m.id) AS latest_plan_id
        FROM manifests m ORDER BY m.id DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        d = _row_to_dict(r)
        latest_feasible = None
        if r["latest_plan_id"]:
            pr = db.execute(
                "SELECT feasible FROM plans WHERE id = ?", (r["latest_plan_id"],)
            ).fetchone()
            latest_feasible = bool(pr["feasible"]) if pr else None
        d["latest_plan_feasible"] = latest_feasible
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# 录入
# ---------------------------------------------------------------------------

def create_manifest(db: sqlite3.Connection, payload: ManifestCreate) -> dict[str, Any]:
    # 跨字段校验
    codes = [p.code for p in payload.pieces]
    if len(set(codes)) != len(codes):
        raise ApiError(400, "布片编号重复：" + ", ".join(sorted({c for c in codes if codes.count(c) > 1})))
    code_to_pid: dict[str, int] = {}

    class_names = [c.name for c in payload.classes]
    if len(set(class_names)) != len(class_names):
        raise ApiError(400, "两个班的名称不能相同")

    signed_owner: dict[str, str] = {}
    for cls in payload.classes:
        for code in cls.signed_codes:
            if code not in code_to_pid and code not in codes:
                raise ApiError(400, f"署名片编号 {code} 不在布片清单中")
            if code in signed_owner and signed_owner[code] != cls.name:
                raise ApiError(400, f"署名片 {code} 被两个班同时要求带回，归属冲突")
            signed_owner[code] = cls.name
        if len(set(cls.signed_codes)) != len(cls.signed_codes):
            raise ApiError(400, f"班级「{cls.name}」的署名片列表有重复")

    if sum(c.min_pieces for c in payload.classes) > len(payload.pieces):
        raise ApiError(
            400,
            f"两班最少片数之和 {sum(c.min_pieces for c in payload.classes)} "
            f"超过布片总数 {len(payload.pieces)}",
        )

    seam_codes: list[str] = []
    for s in payload.seams:
        code = s.code or f"S{len(seam_codes) + 1}"
        if code in seam_codes:
            raise ApiError(400, f"缝编号 {code} 重复")
        seam_codes.append(code)
        if s.a == s.b:
            raise ApiError(400, f"缝 {code} 的两端是同一块布片 {s.a}")
        if s.a not in codes or s.b not in codes:
            raise ApiError(400, f"缝 {code} 引用了不存在的布片：{s.a} / {s.b}")

    cur = db.execute(
        "INSERT INTO manifests (name, note, created_at) VALUES (?, ?, ?)",
        (payload.name.strip(), payload.note.strip(), now_iso()),
    )
    mid = cur.lastrowid

    for order, p in enumerate(payload.pieces):
        cur = db.execute(
            "INSERT INTO pieces (manifest_id, code, label, sort_order) VALUES (?, ?, ?, ?)",
            (mid, p.code, p.label, order),
        )
        code_to_pid[p.code] = cur.lastrowid

    for order, cls in enumerate(payload.classes):
        cur = db.execute(
            "INSERT INTO classes (manifest_id, sort_order, name, min_pieces) VALUES (?, ?, ?, ?)",
            (mid, order, cls.name.strip(), cls.min_pieces),
        )
        cid = cur.lastrowid
        for code in cls.signed_codes:
            db.execute(
                "INSERT INTO class_signed_pieces (class_id, piece_id) VALUES (?, ?)",
                (cid, code_to_pid[code]),
            )

    for order, s in enumerate(payload.seams):
        code = s.code or f"S{order + 1}"
        db.execute(
            """
            INSERT INTO seams (manifest_id, code, piece_a_id, piece_b_id, length, sort_order)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (mid, code, code_to_pid[s.a], code_to_pid[s.b], float(s.length), order),
        )

    db.commit()
    return build_manifest_detail(db, mid)


# ---------------------------------------------------------------------------
# 增量录入（先建清单，再逐块/逐道补录）
# ---------------------------------------------------------------------------

def add_piece(db: sqlite3.Connection, mid: int, piece: PieceIn) -> dict[str, Any]:
    _get_manifest_row(db, mid)
    existing = db.execute(
        "SELECT id FROM pieces WHERE manifest_id = ? AND code = ?", (mid, piece.code)
    ).fetchone()
    if existing is not None:
        raise ApiError(400, f"布片编号 {piece.code} 已存在")
    count = db.execute(
        "SELECT COUNT(*) AS c FROM pieces WHERE manifest_id = ?", (mid,)
    ).fetchone()["c"]
    if count >= 16:
        raise ApiError(400, "每 份清单最多 16 块布片")
    cur = db.execute(
        "INSERT INTO pieces (manifest_id, code, label, sort_order) VALUES (?, ?, ?, ?)",
        (mid, piece.code, piece.label, count),
    )
    db.commit()
    row = db.execute("SELECT * FROM pieces WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_dict(row)


def add_seam(db: sqlite3.Connection, mid: int, seam: SeamIn) -> dict[str, Any]:
    _get_manifest_row(db, mid)
    pieces = _pieces(db, mid)
    code_to_pid = {p["code"]: p["id"] for p in pieces}
    if seam.a not in code_to_pid or seam.b not in code_to_pid:
        raise ApiError(400, f"缝引用了不存在的布片：{seam.a} / {seam.b}")
    if seam.a == seam.b:
        raise ApiError(400, f"缝的两端是同一块布片 {seam.a}")
    existing_codes = [s["code"] for s in _seams(db, mid)]
    code = seam.code or f"S{len(existing_codes) + 1}"
    if code in existing_codes:
        raise ApiError(400, f"缝编号 {code} 重复")
    count = len(existing_codes)
    if count >= 256:
        raise ApiError(400, "每份清单最多 256 道缝")
    cur = db.execute(
        """
        INSERT INTO seams (manifest_id, code, piece_a_id, piece_b_id, length, sort_order)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (mid, code, code_to_pid[seam.a], code_to_pid[seam.b], float(seam.length), count),
    )
    db.commit()
    row = db.execute(
        """
        SELECT s.*, pa.code AS a_code, pb.code AS b_code
        FROM seams s JOIN pieces pa ON pa.id = s.piece_a_id
        JOIN pieces pb ON pb.id = s.piece_b_id WHERE s.id = ?
        """,
        (cur.lastrowid,),
    ).fetchone()
    out = _row_to_dict(row)
    out["is_cut"] = False
    return out


# ---------------------------------------------------------------------------
# 试算 / 清单重排
# ---------------------------------------------------------------------------

def _load_graph(db: sqlite3.Connection, mid: int):
    """返回求解所需的 n、剩余缝 edges、已拆缝 cut_edges、强制归属、最少片数、索引映射。"""
    pieces = _pieces(db, mid)
    n = len(pieces)
    pid_to_idx = {p["id"]: i for i, p in enumerate(pieces)}

    classes = _classes(db, mid)
    if len(classes) != 2:
        raise ApiError(400, "清单必须恰好包含两个班")
    # sort_order 0 -> 一班下标 0；1 -> 二班下标 1
    forced: dict[int, int] = {}
    min_counts = [0, 0]
    for cls in classes:
        ci = cls["sort_order"]
        if ci not in (0, 1):
            raise ApiError(500, f"班级排序异常：{cls['name']}")
        min_counts[ci] = cls["min_pieces"]
        for p in cls["signed_pieces"]:
            idx = pid_to_idx[p["id"]]
            if idx in forced and forced[idx] != ci:
                raise ApiError(400, f"署名片 {p['code']} 归属冲突")
            forced[idx] = ci

    cut_ids = _cut_seam_ids(db, mid)
    remaining: list[solver.SeamEdge] = []
    cut_edges: list[solver.SeamEdge] = []
    for s in _seams(db, mid):
        edge = solver.SeamEdge(
            seam_id=s["id"],
            a=pid_to_idx[s["piece_a_id"]],
            b=pid_to_idx[s["piece_b_id"]],
            length=float(s["length"]),
        )
        (cut_edges if s["id"] in cut_ids else remaining).append(edge)

    return pieces, classes, n, remaining, cut_edges, forced, tuple(min_counts)


def _assignment_view(pieces: list[dict], classes: list[dict], assignment: list[int]) -> list[dict]:
    class_by_order = {c["sort_order"]: c for c in classes}
    view = []
    for i, p in enumerate(pieces):
        ci = assignment[i]
        c = class_by_order[ci]
        view.append(
            {
                "piece_id": p["id"],
                "piece_code": p["code"],
                "piece_label": p["label"],
                "class_id": c["id"],
                "class_name": c["name"],
                "class_order": ci,
            }
        )
    return view


def _class_views(
    pieces: list[dict],
    classes: list[dict],
    assignment: list[int],
    seams: list[dict],
    cut_ids: set[int],
) -> list[dict]:
    class_by_order = {c["sort_order"]: c for c in classes}
    out = []
    for ci in (0, 1):
        c = class_by_order[ci]
        member_idx = [i for i, a in enumerate(assignment) if a == ci]
        member_ids = {pieces[i]["id"] for i in member_idx}
        signed_codes = [p["code"] for p in c["signed_pieces"]]
        pid_to_idx = {p["id"]: i for i, p in enumerate(pieces)}
        signed_ok = all(assignment[pid_to_idx[sp["id"]]] == ci for sp in c["signed_pieces"])
        internal_seams = [
            s for s in seams
            if s["piece_a_id"] in member_ids and s["piece_b_id"] in member_ids
            and s["id"] not in cut_ids
        ]
        out.append(
            {
                "class_id": c["id"],
                "class_name": c["name"],
                "min_pieces": c["min_pieces"],
                "piece_count": len(member_idx),
                "piece_ids": [pieces[i]["id"] for i in member_idx],
                "piece_codes": [pieces[i]["code"] for i in member_idx],
                "signed_codes_required": signed_codes,
                "signed_ok": signed_ok,
                "internal_remaining_seam_count": len(internal_seams),
                "internal_remaining_length": round(sum(s["length"] for s in internal_seams), 6),
            }
        )
    return out


def _cut_seam_views(seams: list[dict], outcome: solver.SolveOutcome, edges: list[solver.SeamEdge]) -> list[dict]:
    by_index = {ei: e for ei, e in enumerate(edges)}
    views = []
    for ei in outcome.crossing:
        e = by_index[ei]
        s = next(x for x in seams if x["id"] == e.seam_id)
        views.append(
            {
                "seam_id": s["id"],
                "code": s["code"],
                "a_code": s["a_code"],
                "b_code": s["b_code"],
                "length": s["length"],
            }
        )
    return views


def _rework_payload(
    db: sqlite3.Connection,
    mid: int,
    pieces: list[dict],
    seams: list[dict],
    cuts: list[dict],
    n: int,
    remaining: list[solver.SeamEdge],
    cut_edges: list[solver.SeamEdge],
    forced: dict[int, int],
    min_counts: tuple[int, int],
) -> tuple[dict[str, Any], list[int]]:
    """组装不可行时的实拆记录 + 返工提示；同时返回「清单外多拆」条目的实拆 id 序列。"""
    pid_to_idx = {p["id"]: i for i, p in enumerate(pieces)}
    seam_by_id = {s["id"]: s for s in seams}

    components = solver.connected_components(n, remaining)
    comp_views = []
    for comp in components:
        idxs = [i for i in range(n) if (comp >> i) & 1]
        comp_views.append(
            {
                "piece_codes": [pieces[i]["code"] for i in idxs],
                "piece_ids": [pieces[i]["id"] for i in idxs],
            }
        )

    hints: list[str] = []
    if len(components) > 2:
        hints.append(
            f"剩余缝线已把 {n} 块布片切成 {len(components)} 个互不相连的组"
            f"（超过两个班所需的 2 片），说明现场拆缝过多或拆断了关键连接。"
        )
    elif len(components) == 2:
        hints.append("剩余缝线恰好形成 2 个连通组，但署名片/最少片数约束可能无法同时满足。")
    else:
        hints.append("剩余缝线仍是一整片连通布，但没有一种二分能同时满足两班的署名归属与最少片数。")

    # 对照上一版清单：哪些实拆缝不在上一版待拆清单里（清单外拆缝）
    latest = _latest_plan_row(db, mid)
    extra_cut_views: list[dict] = []
    extra_cut_ids: list[int] = []
    planned_cut_ids: set[int] = set()
    if latest is not None:
        planned_cut_ids = set(json.loads(latest["cut_seam_ids"] or "[]"))
        for c in cuts:
            if c["seam_id"] not in planned_cut_ids:
                s = seam_by_id[c["seam_id"]]
                extra_cut_ids.append(c["id"])
                extra_cut_views.append(
                    {
                        "seam_id": c["seam_id"],
                        "code": s["code"],
                        "a_code": s["a_code"],
                        "b_code": s["b_code"],
                        "length": s["length"],
                        "operator": c["operator"],
                        "cut_at": c["cut_at"],
                        "note": c["note"],
                    }
                )
        if extra_cut_views:
            hints.append(
                "以下 " + str(len(extra_cut_views)) + " 道是上一份清单之外、现场额外拆掉的缝："
                + "、".join(f"{x['code']}({x['a_code']}-{x['b_code']},{x['length']})" for x in extra_cut_views)
                + "；它们可能是当前无法重新分两片的直接原因，建议优先核对是否误拆。"
            )
        matched = [c for c in cuts if c["seam_id"] in planned_cut_ids]
        if matched:
            hints.append(
                "上一份清单内已按记录拆了 " + str(len(matched)) + " 道："
                + "、".join(seam_by_id[c["seam_id"]]["code"] for c in matched) + "。"
            )

    # 最小恢复方案
    minimal = solver.minimal_restore_search(n, remaining, cut_edges, forced, min_counts)
    minimal_view = None
    if minimal is not None:
        restore_items = []
        for sid in minimal.seam_ids:
            s = seam_by_id[sid]
            rec = next((c for c in cuts if c["seam_id"] == sid), None)
            restore_items.append(
                {
                    "seam_id": sid,
                    "code": s["code"],
                    "a_code": s["a_code"],
                    "b_code": s["b_code"],
                    "length": s["length"],
                    "cut_at": rec["cut_at"] if rec else None,
                    "operator": rec["operator"] if rec else "",
                }
            )
        post = minimal.post_plan
        minimal_view = {
            "restore_count": minimal.restore_count,
            "restore_length": round(minimal.restore_length, 6),
            "restore_seams": restore_items,
            "suggestion": (
                f"返工建议：先恢复（重新缝好/停止拆除）上述 {minimal.restore_count} 道已拆缝"
                f"（合计长 {round(minimal.restore_length, 6)}），再重新试算。"
            ),
            "post_restore_plan": (
                {
                    "total_cut_length": round(post.total_length, 6),
                    "cut_seam_count": post.crossing_count,
                    "cut_seams": _cut_seam_views(seams, post, list(remaining) + [
                        next(e for e in cut_edges if e.seam_id == sid) for sid in minimal.seam_ids
                    ]),
                    "assignment": _assignment_view(
                        pieces, _classes(db, mid), post.assignment
                    ),
                }
                if post is not None
                else None
            ),
        }
        hints.append(minimal_view["suggestion"])
    else:
        hints.append("在现有已拆缝中找不到可恢复出合法两片的组合，请核对录入的缝连接关系或考虑整体返工。")

    # 单道恢复候选（少量时给出）
    single = solver.single_seam_restore_candidates(
        n, remaining, cut_edges, forced, min_counts
    )
    single_view = []
    for cand in single:
        s = seam_by_id[cand["seam_id"]]
        single_view.append(
            {
                "seam_id": cand["seam_id"],
                "code": s["code"],
                "a_code": s["a_code"],
                "b_code": s["b_code"],
                "restore_length": cand["restore_length"],
                "post_total_length": round(cand["post_total_length"], 6),
            }
        )
        if len(single_view) <= 3:
            hints.append(
                f"只恢复缝 {s['code']}（{s['a_code']}-{s['b_code']}，长 {s['length']}）即可重新分出两片。"
            )

    return {
        "reason": "当前剩余缝线下分不出符合要求的两片",
        "remaining_components": comp_views,
        "cut_records": cuts,
        "cut_total_count": len(cuts),
        "cut_total_length": round(sum(c["seam_length"] for c in cuts), 6),
        "extra_than_last_plan": extra_cut_views,
        "rework_hints": hints,
        "minimal_restore": minimal_view,
        "single_restore_options": single_view,
    }, extra_cut_ids


def solve_and_save(db: sqlite3.Connection, mid: int) -> dict[str, Any]:
    # 整个试算在一个写事务内完成：本版的实拆明细与返工建议对应同一时刻的台账，
    # 试算期间的并发更正（撤销/重登记）要么整体在版内、要么整体在版外。
    db.execute("BEGIN IMMEDIATE")
    _get_manifest_row(db, mid)  # 404 if missing
    pieces, classes, n, remaining, cut_edges, forced, min_counts = _load_graph(db, mid)
    seams = _seams(db, mid)
    cuts = _cuts(db, mid)
    _archive_cuts(db, mid, cuts)

    outcome = solver.solve_partition(n, remaining, forced, min_counts)

    if outcome.feasible:
        edges_all = list(remaining)
        cut_views = _cut_seam_views(seams, outcome, edges_all)
        assignment_view = _assignment_view(pieces, classes, outcome.assignment)
        cut_ids = {c["seam_id"] for c in cuts}
        class_views = _class_views(pieces, classes, outcome.assignment, seams, cut_ids)

        result = {
            "status": "feasible",
            "objective": "在满足署名归属与最少片数、两班各自靠剩余缝线连片的前提下，"
                         "待拆缝（跨班缝线）总长最短；同长时拆缝道数最少。",
            "masks_evaluated": outcome.masks_evaluated,
            "total_cut_length": round(outcome.total_length, 6),
            "cut_seam_count": outcome.crossing_count,
            "cut_seams": cut_views,
            "assignment": assignment_view,
            "classes": class_views,
            "remaining_seam_count": len(remaining),
            "already_cut_count": len(cuts),
            "next_steps": "老师按现场实际拆除登记 POST /api/manifests/{id}/cuts；"
                          "登记后再次调用本接口即按剩下的缝重排下一份清单。",
        }
        stored_result = result
        refs_json = None
        feasible_int = 1
        total_len = outcome.total_length
        cut_ids_json = json.dumps([v["seam_id"] for v in cut_views])
        assignment_json = json.dumps(
            {str(v["piece_id"]): v["class_order"] for v in assignment_view}
        )
    else:
        rework, extra_cut_ids = _rework_payload(
            db, mid, pieces, seams, cuts, n, remaining, cut_edges, forced, min_counts
        )
        result = {
            "status": "infeasible",
            "reason": outcome.reason,
            "masks_evaluated": outcome.masks_evaluated,
            "rework": rework,
        }
        # 磁盘优化：实拆明细与清单外明细不随每版重复落库，只存不可变存档的
        # id 序列（plans.cut_entry_ids）；读取时按 id 还原，响应字段逐字不变。
        stored_result = {
            **result,
            "rework": {
                **rework,
                "cut_records": None,
                "extra_than_last_plan": None,
            },
        }
        refs_json = json.dumps(
            {"records": [c["id"] for c in cuts], "extra": extra_cut_ids}
        )
        feasible_int = 0
        total_len = None
        cut_ids_json = "[]"
        assignment_json = "{}"

    cur = db.execute(
        """
        INSERT INTO plans (manifest_id, created_at, feasible, total_cut_length,
                           cut_seam_ids, assignment, result_json, cut_entry_ids)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (mid, now_iso(), feasible_int, total_len, cut_ids_json, assignment_json,
         json.dumps(stored_result, ensure_ascii=False), refs_json),
    )
    db.commit()
    row = db.execute("SELECT * FROM plans WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _plan_public(db, row)


def list_plans(db: sqlite3.Connection, mid: int) -> list[dict[str, Any]]:
    _get_manifest_row(db, mid)
    rows = db.execute(
        "SELECT id, manifest_id, created_at, feasible, total_cut_length, cut_seam_ids "
        "FROM plans WHERE manifest_id = ? ORDER BY id DESC",
        (mid,),
    ).fetchall()
    out = []
    for r in rows:
        d = _row_to_dict(r)
        d["cut_seam_ids"] = json.loads(r["cut_seam_ids"] or "[]")
        out.append(d)
    return out


def get_plan(db: sqlite3.Connection, mid: int, plan_id: int) -> dict[str, Any]:
    _get_manifest_row(db, mid)
    row = db.execute(
        "SELECT * FROM plans WHERE id = ? AND manifest_id = ?", (plan_id, mid)
    ).fetchone()
    if row is None:
        raise ApiError(404, f"清单 {mid} 的试算版本 {plan_id} 不存在")
    return _plan_public(db, row)


def latest_plan(db: sqlite3.Connection, mid: int) -> dict[str, Any]:
    _get_manifest_row(db, mid)
    row = _latest_plan_row(db, mid)
    if row is None:
        raise ApiError(404, "尚未试算，请先 POST /api/manifests/{id}/plans")
    return _plan_public(db, row)


# ---------------------------------------------------------------------------
# 实拆登记
# ---------------------------------------------------------------------------

def register_cut(db: sqlite3.Connection, mid: int, req: CutCreate) -> dict[str, Any]:
    _get_manifest_row(db, mid)
    if req.seam_id is None and not req.seam_code:
        raise ApiError(422, "必须提供 seam_id 或 seam_code 之一")

    if req.seam_id is not None:
        seam = db.execute(
            "SELECT * FROM seams WHERE id = ? AND manifest_id = ?", (req.seam_id, mid)
        ).fetchone()
    else:
        seam = db.execute(
            "SELECT * FROM seams WHERE code = ? AND manifest_id = ?", (req.seam_code, mid)
        ).fetchone()
    if seam is None:
        raise ApiError(404, "要登记的缝不属于该清单或不存在")

    existing = db.execute(
        "SELECT * FROM cut_records WHERE manifest_id = ? AND seam_id = ?",
        (mid, seam["id"]),
    ).fetchone()
    if existing is not None:
        # 幂等：重复登记不产生第二条，返回原记录并标记
        rec = _cuts(db, mid)
        record = next(c for c in rec if c["seam_id"] == seam["id"])
        record["already_recorded"] = True
        return {"cut": record, "duplicate": True}

    cur = db.execute(
        """
        INSERT INTO cut_records (manifest_id, seam_id, operator, note, cut_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (mid, seam["id"], req.operator.strip(), req.note.strip(), now_iso()),
    )
    db.commit()
    rec = _cuts(db, mid)
    record = next(c for c in rec if c["id"] == cur.lastrowid)
    record["already_recorded"] = False
    return {
        "cut": record,
        "duplicate": False,
        "next_action": "POST /api/manifests/{id}/plans 按剩下的缝重排下一份清单",
    }


def delete_cut(db: sqlite3.Connection, mid: int, seam_id: int) -> dict[str, Any]:
    _get_manifest_row(db, mid)
    seam = db.execute(
        "SELECT id FROM seams WHERE id = ? AND manifest_id = ?", (seam_id, mid)
    ).fetchone()
    if seam is None:
        raise ApiError(404, "缝不存在或不属于该清单")
    cur = db.execute(
        "DELETE FROM cut_records WHERE manifest_id = ? AND seam_id = ?", (mid, seam_id)
    )
    db.commit()
    return {"deleted": cur.rowcount, "seam_id": seam_id}


# ---------------------------------------------------------------------------
# 演示数据
# ---------------------------------------------------------------------------

def create_demo_manifest(db: sqlite3.Connection) -> dict[str, Any]:
    payload = ManifestCreate(
        name="阳光幼儿园·两班合做拼布（演示）",
        note="8 块布片、10 道缝；一班署名片 P1/P2，二班署名片 P7/P8，每班至少 3 片。",
        pieces=[
            {"code": "P1", "label": "一班署名·红花"},
            {"code": "P2", "label": "一班署名·黄花"},
            {"code": "P3", "label": "蓝格"},
            {"code": "P4", "label": "绿条"},
            {"code": "P5", "label": "绿条"},
            {"code": "P6", "label": "蓝格"},
            {"code": "P7", "label": "二班署名·紫花"},
            {"code": "P8", "label": "二班署名·橙花"},
        ],
        classes=[
            {"name": "大一班", "min_pieces": 3, "signed_codes": ["P1", "P2"]},
            {"name": "大二班", "min_pieces": 3, "signed_codes": ["P7", "P8"]},
        ],
        seams=[
            {"code": "S1", "a": "P1", "b": "P2", "length": 6},
            {"code": "S2", "a": "P2", "b": "P3", "length": 8},
            {"code": "S3", "a": "P3", "b": "P4", "length": 5},
            {"code": "S4", "a": "P4", "b": "P5", "length": 5},
            {"code": "S5", "a": "P5", "b": "P6", "length": 8},
            {"code": "S6", "a": "P6", "b": "P7", "length": 6},
            {"code": "S7", "a": "P7", "b": "P8", "length": 6},
            {"code": "S8", "a": "P2", "b": "P5", "length": 4},
            {"code": "S9", "a": "P4", "b": "P7", "length": 4},
            {"code": "S10", "a": "P3", "b": "P6", "length": 3},
        ],
    )
    detail = create_manifest(db, payload)
    plan = solve_and_save(db, detail["id"])
    return {"manifest": detail, "plan": plan}
