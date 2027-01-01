"""
岸线几何后处理 (Shoreline Relaxer)

在 **不改变拓扑**（顶点数 / 面片数 / 索引不变）的前提下：
  1. 修复水陆蝴蝶结奇点（顶点扇区内出现 ≥2 段独立水域）
  2. 沿水陆边界链做 Taubin λ|μ 平滑，消除网格阶梯锯齿且不缩水
  3. （可选）近海坡度限制：只压低、不抬高靠海陆地顶点

地形码严格按引擎 header_terrain_types.py：
  rt_water=0  rt_bridge=7  rt_river=8  rt_deep_water=15
"""
from collections import defaultdict, Counter
from dataclasses import dataclass, field
import heapq
import statistics

RT_WATER = 0
RT_BRIDGE = 7
RT_RIVER = 8
RT_DEEP_WATER = 15

SEA_CODES = frozenset({RT_WATER, RT_DEEP_WATER})
RIVER_CODES = frozenset({RT_RIVER})
ALL_WATER = SEA_CODES | RIVER_CODES


@dataclass
class ShorelineParams:
    iterations: int = 6           # Taubin 迭代轮数（每轮 = 一次 λ 收缩 + 一次 μ 膨胀）
    lam: float = 0.5
    mu: float = -0.53             # |μ| 略大于 λ → 低通滤波，消阶梯但不缩水
    include_rivers: bool = True   # 河岸是否参与 XY 平滑（Z 永远不动河流）
    fix_bowties: bool = True
    max_shift_ratio: float = 0.45  # 单顶点累计位移上限 = 该点岸线边长均值 × ratio
    min_area_ratio: float = 0.2    # 面片面积跌破原面积该比例即拒绝该次移动
    coast_slope: float = 0.0       # 近海最大坡度 ΔZ/ΔL；0 = 关闭
    coast_rings: int = 3           # 坡度限制作用的拓扑圈数
    bowtie_max_passes: int = 6


@dataclass
class ShorelineResult:
    vertex_moves: dict = field(default_factory=dict)     # v -> (old_xyz, new_xyz)
    terrain_changes: list = field(default_factory=list)  # (face_idx, old_code, new_code)
    stats: dict = field(default_factory=dict)


def _signed_area(p0, p1, p2):
    return 0.5 * ((p1[0] - p0[0]) * (p2[1] - p0[1]) - (p2[0] - p0[0]) * (p1[1] - p0[1]))


class _Topology:
    def __init__(self, n_verts, faces):
        self.tri = [(f[1], f[2], f[3]) for f in faces]
        self.vert_faces = [[] for _ in range(n_verts)]
        self.edge_faces = defaultdict(list)
        self.vert_nbrs = [set() for _ in range(n_verts)]
        for fi, (_, a, b, c) in enumerate(faces):
            for v in (a, b, c):
                self.vert_faces[v].append(fi)
            for u, w in ((a, b), (b, c), (c, a)):
                self.edge_faces[(u, w) if u < w else (w, u)].append(fi)
                self.vert_nbrs[u].add(w)
                self.vert_nbrs[w].add(u)
        # 网格外边界 / 非流形边上的顶点一律锁死
        self.border_verts = set()
        for (u, w), fs in self.edge_faces.items():
            if len(fs) != 2:
                self.border_verts.add(u)
                self.border_verts.add(w)

    def boundary_edges_at(self, v, is_water):
        """返回 v 处所有水陆分界边的另一端点"""
        out = []
        for u in self.vert_nbrs[v]:
            fs = self.edge_faces[(u, v) if u < v else (v, u)]
            if len(fs) == 2 and is_water(fs[0]) != is_water(fs[1]):
                out.append(u)
        return out


def _fix_bowties(topo, terrain, water_codes, max_passes):
    """
    分界边度数 = 顶点扇区内水/陆切换次数。闭合扇区下度数恒为偶数：
      2 → 正常岸线；≥4 → 蝴蝶结（水-陆-水-陆）。
    修复：扇区内多数派吞并少数派。含桥梁面的扇区跳过（桥本身就是跨河结构）。
    """
    is_water = lambda fi: terrain[fi] in water_codes
    changes = {}
    work = [v for v in range(len(topo.vert_faces)) if v not in topo.border_verts]
    for _ in range(max_passes):
        next_work = set()
        for v in work:
            fan = topo.vert_faces[v]
            if not fan or any(terrain[fi] == RT_BRIDGE for fi in fan):
                continue
            if len(topo.boundary_edges_at(v, is_water)) < 4:
                continue
            wet = [fi for fi in fan if is_water(fi)]
            dry = [fi for fi in fan if not is_water(fi)]
            if len(wet) >= len(dry):
                fill = Counter(terrain[fi] for fi in wet).most_common(1)[0][0]
                losers = dry
            else:
                fill = Counter(terrain[fi] for fi in dry).most_common(1)[0][0]
                losers = wet
            for fi in losers:
                if fi not in changes:
                    changes[fi] = terrain[fi]
                terrain[fi] = fill
                next_work.update(topo.tri[fi])
        work = [v for v in next_work if v not in topo.border_verts]
        if not work:
            break
    return [(fi, old, terrain[fi]) for fi, old in changes.items() if old != terrain[fi]]


def relax_shoreline(vertices, faces, params=None):
    """
    vertices: [(x, y, z), ...]
    faces:    [(terrain_code, v0, v1, v2), ...]
    不修改入参；返回 ShorelineResult，由调用方决定是否落盘 / 入撤销栈。
    """
    p = params or ShorelineParams()
    n = len(vertices)
    terrain = [f[0] for f in faces]
    water_codes = SEA_CODES | (RIVER_CODES if p.include_rivers else frozenset())
    topo = _Topology(n, faces)
    tri = topo.tri
    result = ShorelineResult()

    # ---------- 1. 蝴蝶结修复 ----------
    if p.fix_bowties:
        result.terrain_changes = _fix_bowties(topo, terrain, water_codes, p.bowtie_max_passes)

    is_water = lambda fi: terrain[fi] in water_codes

    # ---------- 2. 岸线链提取 ----------
    shore_adj = {}
    for v in range(n):
        if topo.vert_faces[v]:
            nb = topo.boundary_edges_at(v, is_water)
            if nb:
                shore_adj[v] = nb

    pinned = set(topo.border_verts)
    for v, nb in shore_adj.items():
        if len(nb) != 2:                     # 三岔口 / 残余奇点 / 链端点
            pinned.add(v)
        elif any(terrain[fi] == RT_BRIDGE for fi in topo.vert_faces[v]):
            pinned.add(v)                    # 桥头不动，避免桥 party 落水
    movable = [v for v in shore_adj if v not in pinned]

    pos = [[vx[0], vx[1]] for vx in vertices]
    orig = [(vx[0], vx[1]) for vx in vertices]
    orig_area = [_signed_area(orig[a], orig[b], orig[c]) for a, b, c in tri]

    max_shift = {}
    for v in movable:
        ls = [((orig[v][0] - orig[u][0]) ** 2 + (orig[v][1] - orig[u][1]) ** 2) ** 0.5 for u in shore_adj[v]]
        max_shift[v] = p.max_shift_ratio * (sum(ls) / len(ls))

    def face_ok(fi, v, cand):
        a, b, c = tri[fi]
        pa = cand if a == v else pos[a]
        pb = cand if b == v else pos[b]
        pc = cand if c == v else pos[c]
        ar = _signed_area(pa, pb, pc)
        oa = orig_area[fi]
        if oa == 0:
            return True
        return (ar > 0) == (oa > 0) and abs(ar) >= p.min_area_ratio * abs(oa)

    rejected = 0

    def try_move(v, cand):
        nonlocal rejected
        ox, oy = orig[v]
        dx, dy = cand[0] - ox, cand[1] - oy
        d = (dx * dx + dy * dy) ** 0.5
        lim = max_shift[v]
        if d > lim:
            cand = (ox + dx * lim / d, oy + dy * lim / d)
        cur = pos[v]
        for _ in range(4):
            if all(face_ok(fi, v, cand) for fi in topo.vert_faces[v]):
                pos[v][0], pos[v][1] = cand
                return
            cand = ((cur[0] + cand[0]) * 0.5, (cur[1] + cand[1]) * 0.5)
        rejected += 1

    # ---------- 3. Taubin λ|μ 平滑 ----------
    for _ in range(p.iterations):
        for factor in (p.lam, p.mu):
            targets = []
            for v in movable:
                u1, u2 = shore_adj[v]
                mx = (pos[u1][0] + pos[u2][0]) * 0.5
                my = (pos[u1][1] + pos[u2][1]) * 0.5
                targets.append((v, (pos[v][0] + factor * (mx - pos[v][0]),
                                    pos[v][1] + factor * (my - pos[v][1]))))
            for v, cand in targets:
                try_move(v, cand)

    # ---------- 4. 近海坡度限制（只压低，不抬高；河流不参与） ----------
    new_z = {}
    baseline = None
    if p.coast_slope > 0:
        is_sea = lambda fi: terrain[fi] in SEA_CODES
        sea_only = [vertices[v][2] for v in range(n)
                    if topo.vert_faces[v] and all(is_sea(fi) for fi in topo.vert_faces[v])]
        sea_shore = [v for v in range(n) if topo.vert_faces[v]
                     and any(is_sea(fi) for fi in topo.vert_faces[v])
                     and any(terrain[fi] not in ALL_WATER for fi in topo.vert_faces[v])]
        if sea_only:
            baseline = statistics.median(sea_only)
        elif sea_shore:
            baseline = statistics.median(vertices[v][2] for v in sea_shore)
        if baseline is not None and sea_shore:
            dist = {v: 0.0 for v in sea_shore}
            ring = {v: 0 for v in sea_shore}
            heap = [(0.0, v) for v in sea_shore]
            heapq.heapify(heap)
            while heap:
                d, v = heapq.heappop(heap)
                if d > dist.get(v, float('inf')) or ring[v] >= p.coast_rings:
                    continue
                for u in topo.vert_nbrs[v]:
                    if any(terrain[fi] in ALL_WATER for fi in topo.vert_faces[u]):
                        continue  # 只向纯陆地顶点扩散（河岸 Z 永远不动）
                    nd = d + ((pos[u][0] - pos[v][0]) ** 2 + (pos[u][1] - pos[v][1]) ** 2) ** 0.5
                    if nd < dist.get(u, float('inf')):
                        dist[u] = nd
                        ring[u] = ring[v] + 1
                        heapq.heappush(heap, (nd, u))
            for v, d in dist.items():
                if v in topo.border_verts:
                    continue
                cap = baseline + p.coast_slope * d
                if vertices[v][2] > cap:
                    new_z[v] = cap

    # ---------- 5. 汇总 ----------
    max_d = 0.0
    moved_xy = 0
    for v in range(n):
        nx, ny = pos[v]
        z0 = vertices[v][2]
        nz = new_z.get(v, z0)
        d = ((nx - orig[v][0]) ** 2 + (ny - orig[v][1]) ** 2) ** 0.5
        if d > 1e-9 or nz != z0:
            result.vertex_moves[v] = (tuple(vertices[v][:3]), (nx, ny, nz))
            if d > 1e-9:
                moved_xy += 1
                max_d = max(max_d, d)

    def water_area(xy):
        return sum(abs(_signed_area(xy[a], xy[b], xy[c])) for fi, (a, b, c) in enumerate(tri) if is_water(fi))

    wa0 = water_area(orig)
    wa1 = water_area(pos)
    result.stats = {
        'shore_vertices': len(shore_adj),
        'movable': len(movable),
        'pinned': len(shore_adj) - len(movable),
        'moved': moved_xy,
        'z_lowered': len(new_z),
        'bowtie_faces_flipped': len(result.terrain_changes),
        'rejected_moves': rejected,
        'max_shift': max_d,
        'water_area_delta_pct': (wa1 - wa0) / wa0 * 100 if wa0 else 0.0,
        'sea_baseline_z': baseline,
    }
    return result
