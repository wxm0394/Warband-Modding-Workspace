from core.map_geometry.shoreline import relax_shoreline, ShorelineParams, _signed_area, _Topology, SEA_CODES

STEP = 2.0


def make_grid(n, water_cell):
    """n×n 方格，每格切两个三角形；water_cell(i, j) -> 地形码"""
    V = [(i * STEP, j * STEP, 1.0) for j in range(n + 1) for i in range(n + 1)]
    idx = lambda i, j: j * (n + 1) + i
    F = []
    for j in range(n):
        for i in range(n):
            code = water_cell(i, j)
            a, b, c, d = idx(i, j), idx(i + 1, j), idx(i + 1, j + 1), idx(i, j + 1)
            F.append((code, a, b, c))
            F.append((code, a, c, d))
    return V, F


def apply(V, r):
    V2 = list(V)
    for v, (_, new) in r.vertex_moves.items():
        V2[v] = new
    return V2


def test_staircase_coast_is_smoothed_without_flips_or_shrink():
    # 斜向阶梯海岸：i > j 的格子是海
    V, F = make_grid(12, lambda i, j: 0 if i > j + 1 else 3)
    r = relax_shoreline(V, F, ShorelineParams(fix_bowties=False))
    V2 = apply(V, r)
    assert r.stats['moved'] > 0
    for _, a, b, c in F:
        a0 = _signed_area(V[a], V[b], V[c])
        a1 = _signed_area(V2[a], V2[b], V2[c])
        assert (a0 > 0) == (a1 > 0) and abs(a1) > 0.2 * abs(a0)
    assert abs(r.stats['water_area_delta_pct']) < 2.0
    # 网格外边界顶点绝不移动
    border = _Topology(len(V), F).border_verts
    assert not (border & set(r.vertex_moves))


def test_bowtie_is_resolved():
    # 中心顶点四周：左下/右上是海，右下/左上是陆 → 典型蝴蝶结
    def cell(i, j):
        if (i, j) in ((1, 1), (2, 2)):
            return 0
        return 3
    V, F = make_grid(4, cell)
    r = relax_shoreline(V, F, ShorelineParams(iterations=0))
    assert r.terrain_changes, "应至少翻转一个面片"
    terrain = [f[0] for f in F]
    for fi, _, new in r.terrain_changes:
        terrain[fi] = new
    F2 = [(terrain[k],) + F[k][1:] for k in range(len(F))]
    topo = _Topology(len(V), F2)
    is_w = lambda fi: terrain[fi] in SEA_CODES
    center = 2 * 5 + 2
    assert len(topo.boundary_edges_at(center, is_w)) < 4


def test_bridge_fans_are_untouched():
    V, F = make_grid(4, lambda i, j: 0 if (i, j) in ((1, 1), (2, 2)) else (7 if (i, j) == (2, 1) else 3))
    r = relax_shoreline(V, F, ShorelineParams(iterations=0))
    assert all(F[fi][0] != 7 for fi, _, _ in r.terrain_changes)


def test_river_banks_never_change_z_and_sea_slope_only_lowers():
    V, F = make_grid(10, lambda i, j: 8 if i == 5 else 3)
    V = [(x, y, 6.0) for x, y, _ in V]
    r = relax_shoreline(V, F, ShorelineParams(coast_slope=0.1))
    assert all(old[2] == new[2] for old, new in r.vertex_moves.values())

    V, F = make_grid(10, lambda i, j: 0 if i < 3 else 3)
    V = [(x, y, 1.0 if x < 3 * STEP else 5.0) for x, y, _ in V]
    r = relax_shoreline(V, F, ShorelineParams(coast_slope=0.1, coast_rings=2))
    lowered = [(old, new) for old, new in r.vertex_moves.values() if old[2] != new[2]]
    assert lowered
    assert all(new[2] < old[2] for old, new in lowered)
