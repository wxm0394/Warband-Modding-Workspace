"""Warband 192-bit 地形码解析/编码与 A+B 分层地形高程合成（基于 ModTerrainCodeParse / ScoTerrainBaseGen）。"""
import math
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from core.scene_editor.sco_parser import ScoGroundElevation

REGION_TYPE_NAMES = {
    0: "海洋",
    1: "山地",
    2: "草原",
    3: "平原",
    4: "雪地",
    5: "沙漠",
    6: "未定义(6)",
    7: "桥",
    8: "河流",
    9: "山地森林",
    10: "草原森林",
    11: "森林",
    12: "雪地森林",
    13: "沙漠森林",
    14: "未定义(14)",
    15: "深海",
}


@dataclass
class TerrainCodeInfo:
    """Warband scenes.txt 中 6×32-bit (192-bit / 48 hex) terrain_code 的结构化位域。"""
    raw_hex: str = ""
    is_empty: bool = False
    polygon_size: int = 2          # 2..5 m, k5[0..1] + 2
    disable_grass: int = 0         # 0..3, k5[2..3]
    region_type: int = 0           # 0..15, k4[28..31]
    vegetation: int = 0            # 0..127, k4[21..27]
    ruggedness: int = 0            # 0..127, k4[14..20]
    hill_height: int = 0           # 0..127, k4[7..13]
    valley: int = 0                # 0..127, k4[0..6]
    size_x: int = 0                # 0..1023, k3[0..9]
    size_y: int = 0                # 0..1023, k3[10..19]
    shade_occlude: bool = False    # k3[30]
    has_river: bool = False        # k3[31]
    terrain_seed: int = 0          # 31-bit, k2[0..30]
    river_seed: int = 0            # 31-bit, k1[0..30]
    deep_water: bool = False       # k1[31]
    flora_seed: int = 0            # 31-bit, k0[0..30]

    @property
    def region_detail(self) -> int:
        return max(0, min(3, self.polygon_size - 2))

    @property
    def region_name(self) -> str:
        return REGION_TYPE_NAMES.get(self.region_type, f"未知({self.region_type})")

    @property
    def grid_cols(self) -> int:
        if self.is_empty or self.size_x <= 0:
            return 0
        ps = max(2, min(5, self.polygon_size))
        return max(2, self.size_x // ps) + 1

    @property
    def grid_rows(self) -> int:
        if self.is_empty or self.size_y <= 0:
            return 0
        ps = max(2, min(5, self.polygon_size))
        return max(2, self.size_y // ps) + 1


@dataclass
class BaseTerrainGrid:
    """从 terrain_code 确定性生成的 A 基础高程层（毛坯地形）。"""
    cols: int = 0
    rows: int = 0
    polygon_size: int = 2
    heights: List[float] = field(default_factory=list)
    world_width: float = 0.0
    world_height: float = 0.0

    @property
    def size_x(self) -> int:
        return self.cols

    @property
    def size_y(self) -> int:
        return self.rows

    def is_valid(self) -> bool:
        return self.cols >= 2 and self.rows >= 2 and len(self.heights) == self.cols * self.rows

    def to_ground_elevation(self) -> ScoGroundElevation:
        return ScoGroundElevation(
            size_x=self.cols,
            size_y=self.rows,
            heights=list(self.heights),
            min_x=0.0,
            min_y=0.0,
            max_x=self.world_width,
            max_y=self.world_height,
        )


@dataclass
class ComposedTerrainElevation:
    """A（地形码毛坯）+ B（.sco 精装修增量）叠加结果与诊断。"""
    cols: int
    rows: int
    heights: List[float]
    aligned_exact: bool
    clamped_cells: int = 0
    note: str = ""

    def to_ground_elevation(
        self,
        bounds: Optional[Tuple[float, float, float, float]] = None,
        polygon_size: int = 2,
    ) -> ScoGroundElevation:
        if bounds is not None and bounds[2] > bounds[0] and bounds[3] > bounds[1]:
            min_x, min_y, max_x, max_y = bounds
        else:
            min_x, min_y = 0.0, 0.0
            max_x = float(max(1, self.cols - 1) * polygon_size)
            max_y = float(max(1, self.rows - 1) * polygon_size)
        return ScoGroundElevation(
            size_x=self.cols,
            size_y=self.rows,
            heights=list(self.heights),
            min_x=min_x,
            min_y=min_y,
            max_x=max_x,
            max_y=max_y,
        )


def parse_terrain_code(code_str: str) -> TerrainCodeInfo:
    """解析 Warband 48 位十六进制 terrain_code（左→右 = keys[5]..keys[0]）。"""
    s = (code_str or "").strip()
    if not s:
        return TerrainCodeInfo(raw_hex="", is_empty=True)
    if s.lower().startswith("0x"):
        s = s[2:]
    s = s.strip()
    if not s:
        return TerrainCodeInfo(raw_hex="", is_empty=True)
    if any(ch not in "0123456789abcdefABCDEF" for ch in s):
        raise ValueError(f"地形码含非法十六进制字符: {code_str!r}")
    if len(s) > 48:
        raise ValueError(f"地形码超出 48 位十六进制长度 ({len(s)}): {code_str!r}")

    padded = s.lower().zfill(48)
    keys = [int(padded[i * 8 : (i + 1) * 8], 16) for i in range(6)]
    k5, k4, k3, k2, k1, k0 = keys

    if all(k == 0 for k in keys):
        return TerrainCodeInfo(raw_hex="0x" + padded, is_empty=True, polygon_size=2)

    poly_idx = k5 & 0x3
    disable_grass = (k5 >> 2) & 0x3

    valley = k4 & 0x7F
    hill_height = (k4 >> 7) & 0x7F
    ruggedness = (k4 >> 14) & 0x7F
    vegetation = (k4 >> 21) & 0x7F
    region_type = (k4 >> 28) & 0xF

    size_x = k3 & 0x3FF
    size_y = (k3 >> 10) & 0x3FF
    shade_occlude = bool(k3 & 0x40000000)
    has_river = bool(k3 & 0x80000000)

    terrain_seed = k2 & 0x7FFFFFFF
    river_seed = k1 & 0x7FFFFFFF
    deep_water = bool(k1 & 0x80000000)
    flora_seed = k0 & 0x7FFFFFFF

    return TerrainCodeInfo(
        raw_hex="0x" + padded,
        is_empty=False,
        polygon_size=poly_idx + 2,
        disable_grass=disable_grass,
        region_type=region_type,
        vegetation=vegetation,
        ruggedness=ruggedness,
        hill_height=hill_height,
        valley=valley,
        size_x=size_x,
        size_y=size_y,
        shade_occlude=shade_occlude,
        has_river=has_river,
        terrain_seed=terrain_seed,
        river_seed=river_seed,
        deep_water=deep_water,
        flora_seed=flora_seed,
    )


def encode_terrain_code(info: TerrainCodeInfo) -> str:
    """将 TerrainCodeInfo 编码回标准 48 位十六进制 `0x<k5><k4><k3><k2><k1><k0>`。"""
    if info.is_empty:
        return "0x" + ("0" * 48)

    poly_idx = max(0, min(3, info.polygon_size - 2))
    disable_grass = max(0, min(3, info.disable_grass))
    k5 = ((disable_grass & 0x3) << 2) | (poly_idx & 0x3)

    valley = max(0, min(0x7F, info.valley))
    hill = max(0, min(0x7F, info.hill_height))
    rugged = max(0, min(0x7F, info.ruggedness))
    veg = max(0, min(0x7F, info.vegetation))
    region = max(0, min(0xF, info.region_type))
    k4 = (region << 28) | (veg << 21) | (rugged << 14) | (hill << 7) | valley

    sx = max(0, min(0x3FF, info.size_x))
    sy = max(0, min(0x3FF, info.size_y))
    k3 = sx | (sy << 10)
    if info.shade_occlude:
        k3 |= 0x40000000
    if info.has_river:
        k3 |= 0x80000000

    k2 = info.terrain_seed & 0x7FFFFFFF
    k1 = info.river_seed & 0x7FFFFFFF
    if info.deep_water:
        k1 |= 0x80000000
    k0 = info.flora_seed & 0x7FFFFFFF

    return f"0x{k5:08x}{k4:08x}{k3:08x}{k2:08x}{k1:08x}{k0:08x}"


def describe_terrain_code(info: TerrainCodeInfo) -> str:
    """生成人类可读的中文地形码解析摘要。"""
    if info.is_empty:
        return "空地形码（室内/无地形场景，不生成基础地形 A 层）"

    flags: List[str] = []
    if info.has_river:
        flags.append("河流")
    if info.shade_occlude:
        flags.append("遮挡阴影")
    if info.deep_water:
        flags.append("深水")
    if info.disable_grass:
        flags.append(f"禁用草地({info.disable_grass})")
    flag_text = "、".join(flags) if flags else "无"

    return (
        f"区域: {info.region_name} | 尺寸: {info.size_x}x{info.size_y} | 格距: {info.polygon_size}m\n"
        f"山谷: {info.valley}  山高: {info.hill_height}  崎岖: {info.ruggedness}  植被: {info.vegetation}%\n"
        f"种子: 地形={info.terrain_seed}  河流={info.river_seed}  植被={info.flora_seed} | 开关: {flag_text}"
    )


def _hash2d(ix: int, iy: int, seed: int) -> float:
    n = (ix * 374761393 + iy * 668265263 + seed * 1442695041) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    n = (n ^ (n >> 16)) & 0xFFFFFFFF
    return (n / 2147483647.5) - 1.0


def _fade(t: float) -> float:
    return t * t * t * (t * (t * 6.0 - 15.0) + 10.0)


def _value_noise2d(x: float, y: float, seed: int) -> float:
    ix = math.floor(x)
    iy = math.floor(y)
    fx = _fade(x - ix)
    fy = _fade(y - iy)
    v00 = _hash2d(ix, iy, seed)
    v10 = _hash2d(ix + 1, iy, seed)
    v01 = _hash2d(ix, iy + 1, seed)
    v11 = _hash2d(ix + 1, iy + 1, seed)
    nx0 = v00 + (v10 - v00) * fx
    nx1 = v01 + (v11 - v01) * fx
    return nx0 + (nx1 - nx0) * fy


def _fbm2d(x: float, y: float, seed: int, octaves: int, persistence: float) -> float:
    total = 0.0
    amp = 1.0
    freq = 1.0
    norm = 0.0
    for i in range(octaves):
        total += _value_noise2d(x * freq, y * freq, seed + i * 1013) * amp
        norm += amp
        amp *= persistence
        freq *= 2.0
    return total / norm if norm > 0 else 0.0


def generate_base_terrain(
    info: TerrainCodeInfo,
    max_grid: int = 64,
) -> BaseTerrainGrid:
    """
    基于 terrain_code 参数离线生成确定性 A 基础高程层（零外部依赖）。
    空码或尺寸为 0 时返回无效空 BaseTerrainGrid（is_valid() == False）。
    """
    if info.is_empty or info.size_x <= 0 or info.size_y <= 0:
        return BaseTerrainGrid()

    ps = max(2, min(5, info.polygon_size))
    cols = info.grid_cols
    rows = info.grid_rows
    if max_grid >= 2:
        cols = min(cols, max_grid)
        rows = min(rows, max_grid)

    world_w = float((info.grid_cols - 1) * ps)
    world_h = float((info.grid_rows - 1) * ps)

    hill_amp = (info.hill_height / 100.0) * 18.0
    rugged_ratio = 0.25 + 0.55 * (info.ruggedness / 100.0)
    valley_depth = (info.valley / 100.0) * 10.0

    base_offset = 0.0
    if info.region_type in (1, 9):
        hill_amp *= 1.35
        base_offset = 2.0
    elif info.region_type in (0, 15):
        base_offset = -3.0

    river_phase = ((info.river_seed % 3600) / 3600.0) * math.tau
    river_center_y = 0.35 + 0.30 * ((info.river_seed % 997) / 997.0)
    river_depth = 5.5 if info.deep_water else 3.2
    river_half_w = 0.075 if info.deep_water else 0.055

    heights: List[float] = []
    for iy in range(rows):
        ny = iy / max(1, rows - 1)
        for ix in range(cols):
            nx = ix / max(1, cols - 1)
            coarse = _fbm2d(nx * 3.2, ny * 3.2, info.terrain_seed, octaves=3, persistence=0.5)
            detail = _fbm2d(nx * 10.0, ny * 10.0, info.terrain_seed ^ 0x5A5A5A, octaves=3, persistence=rugged_ratio)
            h = base_offset + hill_amp * (0.7 * coarse + 0.3 * detail * rugged_ratio)

            if valley_depth > 0.0:
                dx = (nx - 0.5) * 2.0
                dy = (ny - 0.5) * 2.0
                radial = max(0.0, 1.0 - (dx * dx + dy * dy))
                h -= valley_depth * (radial * radial) * 0.65

            if info.has_river:
                curve_y = river_center_y + 0.16 * math.sin(nx * math.tau * 0.85 + river_phase)
                dist = abs(ny - curve_y)
                if dist < river_half_w * 2.2:
                    t = max(0.0, 1.0 - dist / (river_half_w * 2.2))
                    smooth = t * t * (3.0 - 2.0 * t)
                    h -= river_depth * smooth

            heights.append(float(h))

    return BaseTerrainGrid(
        cols=cols,
        rows=rows,
        polygon_size=ps,
        heights=heights,
        world_width=world_w,
        world_height=world_h,
    )


def compose_terrain_elevation(
    base_grid: BaseTerrainGrid,
    sco_elev_grid: List[float],
    sco_cols: int,
    sco_rows: int,
) -> ComposedTerrainElevation:
    """
    合成 Warband 最终高程 = A（terrain_code 毛坯层）+ B（.sco ground_elevation 精装修增量）。
    - SCO 格 == 码格：逐格相加（aligned_exact=True, clamped_cells=0）；
    - SCO 格 != 码格：按同格距逐格对齐并越界钳制至码格边界。
    """
    if not base_grid.is_valid():
        return ComposedTerrainElevation(
            cols=sco_cols,
            rows=sco_rows,
            heights=list(sco_elev_grid),
            aligned_exact=False,
            clamped_cells=0,
            note="无有效基础层 A，直接返回 .sco B 层",
        )

    if sco_cols < 2 or sco_rows < 2 or len(sco_elev_grid) != sco_cols * sco_rows:
        return ComposedTerrainElevation(
            cols=base_grid.cols,
            rows=base_grid.rows,
            heights=list(base_grid.heights),
            aligned_exact=False,
            clamped_cells=0,
            note="无有效 .sco B 层，直接使用基础层 A",
        )

    bw, bh = base_grid.cols, base_grid.rows
    exact = (sco_cols == bw and sco_rows == bh)

    out: List[float] = []
    clamped = 0
    if exact:
        for b_val, s_val in zip(base_grid.heights, sco_elev_grid):
            out.append(float(b_val) + float(s_val))
        note = f"A+B 精确对齐 ({bw}x{bh}，格距 {base_grid.polygon_size}m)"
    else:
        for iy in range(sco_rows):
            by = iy if iy < bh else bh - 1
            y_clamped = iy >= bh
            row_b = by * bw
            row_s = iy * sco_cols
            for ix in range(sco_cols):
                bx = ix if ix < bw else bw - 1
                if y_clamped or ix >= bw:
                    clamped += 1
                out.append(float(base_grid.heights[row_b + bx]) + float(sco_elev_grid[row_s + ix]))
        note = f"SCO 格 {sco_cols}x{sco_rows} != 码格 {bw}x{bh}，已同格距对齐并钳制 {clamped} 格"

    return ComposedTerrainElevation(
        cols=sco_cols,
        rows=sco_rows,
        heights=out,
        aligned_exact=exact,
        clamped_cells=clamped,
        note=note,
    )
