"""求解器单元测试：用独立写法的暴力枚举作为对照，并做随机图性质检验。"""

import random

from app.solver import (
    SeamEdge,
    solve_partition,
    connected_components,
    minimal_restore_search,
    single_seam_restore_candidates,
)


def independent_optimum(n, edges, forced, mins):
    """与 app.solver 不同实现的参考暴力：直接构造邻接集合 + BFS。"""
    adj = {i: set() for i in range(n)}
    for e in edges:
        adj[e.a].add(e.b)
        adj[e.b].add(e.a)

    def connected(vertices):
        vertices = set(vertices)
        if not vertices:
            return False
        start = next(iter(vertices))
        seen = {start}
        stack = [start]
        while stack:
            v = stack.pop()
            for w in adj[v]:
                if w in vertices and w not in seen:
                    seen.add(w)
                    stack.append(w)
        return seen == vertices

    best = None
    for mask in range(1 << n):
        cls1 = [i for i in range(n) if (mask >> i) & 1]
        cls0 = [i for i in range(n) if not ((mask >> i) & 1)]
        if len(cls0) < mins[0] or len(cls1) < mins[1]:
            continue
        if any(((mask >> i) & 1) != c for i, c in forced.items()):
            continue
        if not connected(cls0) or not connected(cls1):
            continue
        cost = sum(
            e.length for e in edges
            if ((mask >> e.a) & 1) != ((mask >> e.b) & 1)
        )
        cross_count = sum(
            1 for e in edges if ((mask >> e.a) & 1) != ((mask >> e.b) & 1)
        )
        key = (cost, cross_count, mask)
        if best is None or key < best[0]:
            best = (key, mask)
    return None if best is None else best[1], best[0][0]


def test_chain_four_tie_break_deterministic():
    edges = [
        SeamEdge(1, 0, 1, 2.0),
        SeamEdge(2, 1, 2, 10.0),
        SeamEdge(3, 2, 3, 2.0),
    ]
    forced = {0: 0, 3: 1}
    r = solve_partition(4, edges, forced, (1, 1))
    assert r.feasible
    # 两个 cost=2 的分法，掩码较小者（切 S3）胜出
    assert r.assignment == [0, 0, 0, 1]
    assert r.total_length == 2.0
    assert r.crossing == [2]
    # 与独立参考实现一致
    mask, cost = independent_optimum(4, edges, forced, (1, 1))
    assert r.best_mask == mask
    assert r.total_length == cost


def test_star_with_signed_center_constraint():
    # 中心 P0 被一班署名；叶子 P3 被二班署名。
    # 星形图的叶子之间不相连：二班若要 2 片，只能拿到 {P3, 其他叶子} 而不连通，
    # 所以二班最少片数取 1（单独带走 P3），一班至少 2 片（中心 + 一个叶子）。
    edges = [SeamEdge(i + 1, 0, i + 1, w) for i, w in enumerate([3.0, 4.0, 5.0])]
    forced = {0: 0, 3: 1}
    r = solve_partition(4, edges, forced, (2, 1))
    assert r.feasible
    assert r.assignment[0] == 0 and r.assignment[3] == 1
    assert r.assignment.count(0) >= 2 and r.assignment.count(1) >= 1
    mask, cost = independent_optimum(4, edges, forced, (2, 1))
    assert r.best_mask == mask
    assert abs(r.total_length - cost) < 1e-9


def test_min_counts_sum_exceeds_n_infeasible():
    r = solve_partition(3, [], {}, (2, 2))
    assert not r.feasible
    assert "最少片数" in r.reason


def test_disconnected_graph_no_valid_split():
    # 两条独立边，没有任何跨边；要求每班至少 1 且无署名 -> 可沿组件分
    edges = [SeamEdge(1, 0, 1, 1.0), SeamEdge(2, 2, 3, 1.0)]
    r = solve_partition(4, edges, {}, (1, 1))
    assert r.feasible
    assert r.total_length == 0.0
    assert r.crossing == []


def test_fragmented_after_cuts_is_infeasible_and_restore_hint():
    remaining = [SeamEdge(1, 0, 1, 2.0)]  # 只剩 P1-P2
    cut = [
        SeamEdge(3, 2, 3, 2.0),   # S3 P3-P4
        SeamEdge(2, 1, 2, 10.0),  # S2 P2-P3
    ]
    forced = {0: 0, 3: 1}
    r = solve_partition(4, remaining, forced, (1, 1))
    assert not r.feasible
    comps = connected_components(4, remaining)
    assert len(comps) == 3
    mr = minimal_restore_search(4, remaining, cut, forced, (1, 1))
    assert mr is not None
    assert mr.seam_ids == [3]  # 恢复 S3 即可
    assert mr.restore_count == 1
    assert mr.post_plan is not None and mr.post_plan.feasible
    singles = single_seam_restore_candidates(4, remaining, cut, forced, (1, 1))
    # 单独恢复 S3（得到 {P1,P2}|{P3,P4}）或 S2（得到 {P1,P2,P3}|{P4}）都可行；
    # 都使恢复后待拆总长为 0，按恢复长度排序 S3(2) 在前。
    assert [c["seam_id"] for c in singles] == [3, 2]


def test_all_seams_cut_needs_two_restores():
    cut = [
        SeamEdge(1, 0, 1, 2.0),
        SeamEdge(2, 1, 2, 10.0),
        SeamEdge(3, 2, 3, 2.0),
    ]
    forced = {0: 0, 3: 1}
    mr = minimal_restore_search(4, [], cut, forced, (1, 1))
    assert mr is not None
    assert mr.restore_count == 2
    assert set(mr.seam_ids) == {1, 3}


def test_random_graphs_match_oracle_and_invariants():
    rng = random.Random(20261208)
    for trial in range(60):
        n = rng.randint(1, 9)
        edges = []
        sid = 0
        for a in range(n):
            for b in range(a + 1, n):
                if rng.random() < 0.45:
                    sid += 1
                    edges.append(SeamEdge(sid, a, b, round(rng.uniform(0.5, 20), 3)))
        forced = {}
        for i in rng.sample(range(n), rng.randint(0, min(3, n))):
            forced[i] = rng.randint(0, 1)
        m0 = rng.randint(1, n)
        m1 = rng.randint(1, n)
        if m0 + m1 > n:
            m0, m1 = 1, 1
        r = solve_partition(n, edges, forced, (m0, m1))
        try:
            mask, cost = independent_optimum(n, edges, forced, (m0, m1))
        except Exception:
            mask, cost = None, None
        if mask is None:
            assert not r.feasible, f"trial {trial}: oracle says infeasible but solver feasible"
        else:
            assert r.feasible, f"trial {trial}: solver missed optimum"
            assert r.best_mask == mask
            assert abs(r.total_length - cost) < 1e-6
            # 不变量：跨边集合与 assignment 一致
            for ei, e in enumerate(edges):
                cross = r.assignment[e.a] != r.assignment[e.b]
                assert (ei in r.crossing) == cross
            assert r.assignment.count(0) >= m0 and r.assignment.count(1) >= m1
            for i, c in forced.items():
                assert r.assignment[i] == c


def test_max_16_enumeration_runs():
    # 16 块完全图、120 道缝，确认枚举规模与耗时可接受
    edges = [
        SeamEdge(i * 16 + j, i, j, 1.0)
        for i in range(16) for j in range(i + 1, 16)
    ]
    r = solve_partition(16, edges, {}, (1, 1))
    assert r.feasible
    assert r.masks_evaluated == 1 << 16
    # 等长单位边时最优是 1 vs 15 的割：15 条跨边
    assert r.crossing_count == 15
