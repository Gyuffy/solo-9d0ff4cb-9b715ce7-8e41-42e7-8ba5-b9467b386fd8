"""拆缝清单的核心求解器（纯标准库，便于独立自测）。

问题模型
--------
- 最多 16 块等大布片，编号 0..n-1。
- 两个班（class 0 / class 1），每块布片必须且只能分给一个班。
- 每班有：
  - 署名片（必须分给该班的布片）=> 强制归属；
  - 最少片数 min_counts；
  - 分到的布片必须靠「尚未拆掉的缝线」连成一整片，即该班布片在
    剩余缝线图上的诱导子图连通。
- 目标：待拆缝（跨班缝线）总长最短；同长时取拆缝道数最少，再按
  枚举掩码顺序保证结果确定。

n <= 16，直接枚举 2^n 种二分法即可（65536 种），用位掩码做连通性
判断，速度足够。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class SeamEdge:
    """一条（剩余）缝线。a/b 为布片下标，length 为长度（同单位）。"""

    seam_id: int
    a: int
    b: int
    length: float


@dataclass
class SolveOutcome:
    feasible: bool
    assignment: Optional[list[int]] = None  # 每个布片 -> 班级下标 0/1
    total_length: float = 0.0
    crossing: list[int] = field(default_factory=list)  # 命中 edges 的下标
    crossing_count: int = 0
    masks_evaluated: int = 0
    best_mask: Optional[int] = None
    reason: str = ""


def _flood_component(seed: int, adj: list[int], allowed: int) -> int:
    """返回从 seed 出发、只经过 allowed 位集合内顶点的连通块位掩码。"""
    seen = 1 << seed
    frontier = seen
    while frontier:
        bit = frontier & -frontier
        frontier ^= bit
        v = bit.bit_length() - 1
        nxt = adj[v] & allowed & ~seen
        seen |= nxt
        frontier |= nxt
    return seen


def _side_connected(side_mask: int, adj: list[int]) -> bool:
    """side_mask 中的顶点在剩余缝线图上是否连通（单点视为连通）。"""
    if side_mask == 0:
        return False
    seed_bit = side_mask & -side_mask
    comp = _flood_component(seed_bit.bit_length() - 1, adj, side_mask)
    return comp == side_mask


def build_adjacency(n: int, edges: list[SeamEdge]) -> list[int]:
    adj = [0] * n
    for e in edges:
        adj[e.a] |= 1 << e.b
        adj[e.b] |= 1 << e.a
    return adj


def solve_partition(
    n: int,
    edges: list[SeamEdge],
    forced: dict[int, int],
    min_counts: tuple[int, int],
) -> SolveOutcome:
    """枚举所有二分，返回最优分法。

    掩码约定：mask 的第 i 位为 1 表示布片 i 分给二班（class 1），
    为 0 表示分给一班（class 0）。
    """
    if n <= 0:
        return SolveOutcome(False, reason="没有布片")
    if n > 16:
        return SolveOutcome(False, reason="布片超过 16 块，超出枚举上限")

    m0, m1 = min_counts
    if not isinstance(m0, int) or not isinstance(m1, int):
        return SolveOutcome(False, reason="最少片数必须是整数")
    if m0 < 1 or m1 < 1:
        return SolveOutcome(False, reason="每个班的最少片数至少为 1")
    if m0 + m1 > n:
        return SolveOutcome(
            False, reason=f"两班最少片数之和 {m0 + m1} 超过布片总数 {n}"
        )
    for idx, cls in forced.items():
        if not (0 <= idx < n) or cls not in (0, 1):
            return SolveOutcome(False, reason="署名片归属数据非法")

    adj = build_adjacency(n, edges)
    all_mask = (1 << n) - 1
    best_key: Optional[tuple[float, int, int]] = None
    best_mask: Optional[int] = None
    best_crossing: list[int] = []
    best_cost = 0.0
    evaluated = 0

    for mask in range(1 << n):
        evaluated += 1
        count1 = mask.bit_count()
        count0 = n - count1
        if count0 < m0 or count1 < m1:
            continue

        ok = True
        for idx, cls in forced.items():
            in_class1 = ((mask >> idx) & 1) == 1
            if (cls == 1) != in_class1:
                ok = False
                break
        if not ok:
            continue

        side0 = all_mask ^ mask
        side1 = mask
        if not _side_connected(side0, adj) or not _side_connected(side1, adj):
            continue

        cost = 0.0
        crossing: list[int] = []
        for ei, e in enumerate(edges):
            a_in_1 = (mask >> e.a) & 1
            b_in_1 = (mask >> e.b) & 1
            if a_in_1 != b_in_1:
                cost += e.length
                crossing.append(ei)

        # 同长时拆缝道数更少优先；再以掩码更小（确定性）兜底。
        key = (cost, len(crossing), mask)
        if best_key is None or key < best_key:
            best_key = key
            best_mask = mask
            best_crossing = crossing
            best_cost = cost

    if best_mask is None:
        return SolveOutcome(
            False, masks_evaluated=evaluated,
            reason="在当前剩余缝线下，不存在满足署名片、最少片数且两班各自连片的分法",
        )

    assignment = [0 if ((best_mask >> i) & 1) == 0 else 1 for i in range(n)]
    return SolveOutcome(
        feasible=True,
        assignment=assignment,
        total_length=best_cost,
        crossing=best_crossing,
        crossing_count=len(best_crossing),
        masks_evaluated=evaluated,
        best_mask=best_mask,
    )


def connected_components(n: int, edges: list[SeamEdge]) -> list[int]:
    """返回剩余缝线图的所有连通块位掩码。"""
    adj = build_adjacency(n, edges)
    seen_all = 0
    comps: list[int] = []
    for v in range(n):
        if (seen_all >> v) & 1:
            continue
        comp = _flood_component(v, adj, (1 << n) - 1)
        comps.append(comp)
        seen_all |= comp
    return comps


@dataclass
class RestoreSuggestion:
    """返工提示：恢复若干已拆缝后可重新分法。"""

    seam_ids: list[int]
    restore_count: int
    restore_length: float
    partition_mask: int
    post_plan: Optional[SolveOutcome] = None


def minimal_restore_search(
    n: int,
    remaining: list[SeamEdge],
    cut: list[SeamEdge],
    forced: dict[int, int],
    min_counts: tuple[int, int],
) -> Optional[RestoreSuggestion]:
    """找「最少恢复道数、同道数最短恢复总长」的返工方案。

    思路：枚举所有满足硬约束（署名片/最少片数）的二分。对每个班，
    在「剩余缝线」诱导子图上求连通块；已拆缝若两端同在本班，就是
    连接这些连通块的候选边。把每个班的连通块当节点、候选已拆缝当
    带权边做 Kruskal 最小生成树，即得到该分法下恢复哪几道缝能让
    全班连片。两个班所需恢复缝取并集，再在所有分法中按
    (恢复道数, 恢复总长, 缝 id 序列) 取最优。
    """
    m0, m1 = min_counts
    if m0 + m1 > n:
        return None
    adj_r = build_adjacency(n, remaining)
    all_mask = (1 << n) - 1

    best: Optional[RestoreSuggestion] = None
    best_key: Optional[tuple[int, float, tuple[int, ...]]] = None

    for mask in range(1 << n):
        count1 = mask.bit_count()
        if n - count1 < m0 or count1 < m1:
            continue
        if any(((mask >> i) & 1) != cls for i, cls in forced.items()):
            continue

        picked: list[SeamEdge] = []
        total_len = 0.0
        feasible_fix = True

        for side in (all_mask ^ mask, mask):
            comps: list[int] = []
            unseen = side
            while unseen:
                seed_bit = unseen & -unseen
                seed = seed_bit.bit_length() - 1
                comp = _flood_component(seed, adj_r, side)
                comps.append(comp)
                unseen ^= comp

            if len(comps) == 1:
                continue

            comp_of = {}
            for ci, comp in enumerate(comps):
                bits = comp
                while bits:
                    b = bits & -bits
                    comp_of[b.bit_length() - 1] = ci
                    bits ^= b

            # 候选：两端都在本班、且当前分属不同剩余连通块的已拆缝
            candidates: list[tuple[float, int, SeamEdge, int, int]] = []
            for e in cut:
                if not (((side >> e.a) & 1) and ((side >> e.b) & 1)):
                    continue
                ca, cb = comp_of[e.a], comp_of[e.b]
                if ca == cb:
                    continue
                candidates.append((e.length, e.seam_id, e, ca, cb))
            candidates.sort(key=lambda t: (t[0], t[1]))

            parent = list(range(len(comps)))

            def find(x: int) -> int:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            used = 0
            for length, _sid, e, ca, cb in candidates:
                ra, rb = find(ca), find(cb)
                if ra == rb:
                    continue
                parent[ra] = rb
                picked.append(e)
                total_len += length
                used += 1
                if used == len(comps) - 1:
                    break
            if used != len(comps) - 1:
                feasible_fix = False
                break

        if not feasible_fix or not picked:
            # picked 为空说明当前剩余图本身就可行（不应在 infeasible 时发生）
            if not picked:
                continue

        ids = sorted(e.seam_id for e in picked)
        key = (len(picked), total_len, tuple(ids))
        if best_key is None or key < best_key:
            best_key = key
            restore_edges = [e for e in picked]
            restored_edges = list(remaining) + restore_edges
            post = solve_partition(n, restored_edges, forced, min_counts)
            best = RestoreSuggestion(
                seam_ids=ids,
                restore_count=len(picked),
                restore_length=total_len,
                partition_mask=mask,
                post_plan=post if post.feasible else None,
            )

    return best


def single_seam_restore_candidates(
    n: int,
    remaining: list[SeamEdge],
    cut: list[SeamEdge],
    forced: dict[int, int],
    min_counts: tuple[int, int],
    limit: int = 20,
) -> list[dict]:
    """列出「只恢复这一道已拆缝」就能重新分法的缝（按恢复后待拆总长排序）。"""
    out: list[dict] = []
    for e in cut:
        outcome = solve_partition(
            n, list(remaining) + [e], forced, min_counts
        )
        if outcome.feasible:
            out.append(
                {
                    "seam_id": e.seam_id,
                    "restore_length": e.length,
                    "post_total_length": outcome.total_length,
                    "post_crossing_count": outcome.crossing_count,
                    "assignment": outcome.assignment,
                    "crossing_indices": outcome.crossing,
                }
            )
    out.sort(key=lambda d: (d["post_total_length"], d["restore_length"], d["seam_id"]))
    return out[:limit]
