import copy
import json
import math
import os
import shutil
import struct
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from core.backup_diff.transaction import ConcurrencyConflictError

# 真实 Mount & Blade: Warband .sco 二进制魔数
SCO_MAGIC = -717                         # 0xFFFFFD33 (LE: 33 FD FF FF)
GROUND_PAINT_MAGIC = -11873882           # 0xFF4AD1A6 (LE: A6 D1 4A FF)
GROUND_PAINT_ELEVATION_MAGIC = -7793     # 0xFFFFE18F (ground_elevation float32 高度图)
GROUND_PAINT_LEVELING_MAGIC = -12565     # 0xFFFFCEEB (ground_leveling / 顶点色染色层)
AI_MESH_NO_FACE = -10000                 # 边界边缺失邻接面的战团哨兵值
SCO_MAX_VERSION = 10

META_TYPE_NAMES = {
    0: "scene_prop",
    1: "entry_point",
    2: "item",
    3: "scene_prop_legacy",
    4: "plant",
    5: "passage",
}


@dataclass
class ScoMissionObject:
    """Warband .sco 单个场景物件 / Entry Point / 植物 / 传送门"""
    meta_type: int = 0
    sub_kind_no: int = 0
    unused_flags: int = 0
    rot_s: Tuple[float, float, float] = (1.0, 0.0, 0.0)
    rot_f: Tuple[float, float, float] = (0.0, 1.0, 0.0)
    rot_u: Tuple[float, float, float] = (0.0, 0.0, 1.0)
    origin: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    id_str: str = ""
    variation_id: int = 0
    variation_id_2: int = 0
    scale: Tuple[float, float, float] = (1.0, 1.0, 1.0)

    @property
    def type_name(self) -> str:
        return META_TYPE_NAMES.get(self.meta_type, f"type_{self.meta_type}")

    @property
    def meta_id(self) -> str:
        return self.id_str

    @meta_id.setter
    def meta_id(self, value: str):
        self.id_str = value

    @property
    def x(self) -> float:
        return self.origin[0]

    @property
    def y(self) -> float:
        return self.origin[1]

    @property
    def z(self) -> float:
        return self.origin[2]

    @property
    def yaw_deg(self) -> float:
        return yaw_from_basis(self.rot_s, self.rot_f)

    def set_position(self, x: float, y: float, z: Optional[float] = None):
        self.origin = (float(x), float(y), self.origin[2] if z is None else float(z))

    def set_yaw_deg(self, yaw_deg: float):
        self.rot_s, self.rot_f, self.rot_u = basis_from_yaw(yaw_deg)


@dataclass
class ScoAiMesh:
    """解析自 .sco 的 AI-Mesh 顶点与面数据（同时保留原始字节实现 100% 无损写回）"""
    vertices: List[Tuple[float, float, float]] = field(default_factory=list)
    faces: List[List[int]] = field(default_factory=list)
    raw_bytes: bytes = b""

    def nearest_point_2d(self, x: float, y: float) -> Optional[Tuple[float, float, float, float]]:
        """返回距离 (x, y) 最近的 AI-Mesh 顶点或面中心: (nx, ny, nz, dist_2d)。"""
        best: Optional[Tuple[float, float, float, float]] = None
        candidates: List[Tuple[float, float, float]] = list(self.vertices)
        for face in self.faces:
            valid = [self.vertices[i] for i in face if 0 <= i < len(self.vertices)]
            if valid:
                cx = sum(v[0] for v in valid) / len(valid)
                cy = sum(v[1] for v in valid) / len(valid)
                cz = sum(v[2] for v in valid) / len(valid)
                candidates.append((cx, cy, cz))

        for vx, vy, vz in candidates:
            d = math.hypot(vx - x, vy - y)
            if best is None or d < best[3]:
                best = (vx, vy, vz, d)
        return best


@dataclass
class ScoGroundElevation:
    """解析自 .sco Ground Paint 段的地形高度网格（用于双线性插值求 ground_z）"""
    size_x: int = 0
    size_y: int = 0
    heights: List[float] = field(default_factory=list)
    min_x: float = 0.0
    min_y: float = 0.0
    max_x: float = 0.0
    max_y: float = 0.0

    def is_valid(self) -> bool:
        return self.size_x >= 2 and self.size_y >= 2 and len(self.heights) == self.size_x * self.size_y

    def get_ground_z(
        self,
        x: float,
        y: float,
        bounds: Optional[Tuple[float, float, float, float]] = None,
    ) -> Optional[float]:
        """双线性插值查询世界坐标 (x, y) 处的地形高度。"""
        if not self.is_valid():
            return None
        if bounds is not None:
            min_x, min_y, max_x, max_y = bounds
        elif self.max_x > self.min_x and self.max_y > self.min_y:
            min_x, min_y, max_x, max_y = self.min_x, self.min_y, self.max_x, self.max_y
        else:
            # 默认按每格 2 米（战团常见 terrain mesh 步长）映射
            min_x, min_y = 0.0, 0.0
            max_x = float(self.size_x - 1) * 2.0
            max_y = float(self.size_y - 1) * 2.0

        span_x = max_x - min_x
        span_y = max_y - min_y
        if span_x <= 0 or span_y <= 0:
            return None

        u = max(0.0, min(1.0, (x - min_x) / span_x)) * (self.size_x - 1)
        v = max(0.0, min(1.0, (y - min_y) / span_y)) * (self.size_y - 1)

        x0 = min(int(math.floor(u)), self.size_x - 2)
        y0 = min(int(math.floor(v)), self.size_y - 2)
        tx = u - x0
        ty = v - y0

        h00 = self.heights[y0 * self.size_x + x0]
        h10 = self.heights[y0 * self.size_x + (x0 + 1)]
        h01 = self.heights[(y0 + 1) * self.size_x + x0]
        h11 = self.heights[(y0 + 1) * self.size_x + (x0 + 1)]

        h0 = h00 * (1.0 - tx) + h10 * tx
        h1 = h01 * (1.0 - tx) + h11 * tx
        return h0 * (1.0 - ty) + h1 * ty


@dataclass
class ScoFile:
    """完整的 Warband .sco 二进制场景文件模型"""
    version: int = 4
    has_magic: bool = True
    objects: List[ScoMissionObject] = field(default_factory=list)
    ai_mesh: ScoAiMesh = field(default_factory=ScoAiMesh)
    elevation: ScoGroundElevation = field(default_factory=ScoGroundElevation)
    raw_ground_paint_bytes: bytes = b""
    trailing_bytes: bytes = b""
    has_ai_mesh_section: bool = False

    def get_ground_z(
        self,
        x: float,
        y: float,
        bounds: Optional[Tuple[float, float, float, float]] = None,
    ) -> Optional[float]:
        return self.elevation.get_ground_z(x, y, bounds=bounds)

    def snap_object_to_ground(
        self,
        obj: ScoMissionObject,
        z_offset: float = 0.0,
        bounds: Optional[Tuple[float, float, float, float]] = None,
    ) -> bool:
        gz = self.get_ground_z(obj.x, obj.y, bounds=bounds)
        if gz is None:
            return False
        obj.set_position(obj.x, obj.y, gz + z_offset)
        return True

    def snap_object_to_ai_mesh(self, obj: ScoMissionObject) -> bool:
        nearest = self.ai_mesh.nearest_point_2d(obj.x, obj.y)
        if nearest is None:
            return False
        nx, ny, nz, _ = nearest
        obj.set_position(nx, ny, nz)
        return True


def basis_from_yaw(yaw_deg: float) -> Tuple[Tuple[float, float, float], Tuple[float, float, float], Tuple[float, float, float]]:
    """根据 Z 轴偏航角（度）生成标准右手正交基 (rot_s, rot_f, rot_u)。"""
    rad = math.radians(yaw_deg)
    c = math.cos(rad)
    s = math.sin(rad)
    rot_s = (c, s, 0.0)
    rot_f = (-s, c, 0.0)
    rot_u = (0.0, 0.0, 1.0)
    return rot_s, rot_f, rot_u


def yaw_from_basis(rot_s: Tuple[float, float, float], rot_f: Tuple[float, float, float]) -> float:
    """从局部基底提取 Z 轴偏航角（度）。"""
    return math.degrees(math.atan2(rot_s[1], rot_s[0]))


def _parse_ai_mesh_payload(payload: bytes) -> ScoAiMesh:
    """
    安全解析真实 Warband AI-Mesh 顶点与面数据；格式不符时仍完整保留 raw_bytes。

    标准 Warband AI-Mesh 布局：
      uint32 vertex_count
      float32[3] * vertex_count
      uint32 edge_count
      int32[5] * edge_count   (face_count, vtx_a, vtx_b, face_idx_r, face_idx_l)
      uint32 face_count
      for each face:
        uint32 vtx_and_edge_count
        uint32 vertices[vtx_and_edge_count]
        uint32 edges[vtx_and_edge_count]
        uint32 has_more
        if has_more != 0:
          uint32 ai_mesh_id
    """
    mesh = ScoAiMesh(raw_bytes=payload)
    if len(payload) < 4:
        return mesh

    off = 0
    try:
        (num_verts,) = struct.unpack_from("<i", payload, off)
        off += 4
        if num_verts < 0 or num_verts > 200_000 or off + num_verts * 12 > len(payload):
            return mesh
        verts: List[Tuple[float, float, float]] = []
        for _ in range(num_verts):
            vx, vy, vz = struct.unpack_from("<3f", payload, off)
            off += 12
            verts.append((vx, vy, vz))
        mesh.vertices = verts

        if off + 4 > len(payload):
            return mesh
        (num_edges,) = struct.unpack_from("<i", payload, off)
        off += 4
        edge_bytes = num_edges * 20
        if num_edges < 0 or num_edges > 400_000 or off + edge_bytes + 4 > len(payload):
            return mesh
        off += edge_bytes

        (num_faces,) = struct.unpack_from("<i", payload, off)
        off += 4
        if num_faces < 0 or num_faces > 200_000:
            return mesh

        faces_start = off

        # 优先按真实战团格式严格解析（含 edges[] 与 has_more / ai_mesh_id）
        faces_wb: List[List[int]] = []
        cur = faces_start
        wb_ok = True
        for _ in range(num_faces):
            if cur + 4 > len(payload):
                wb_ok = False
                break
            (vcount,) = struct.unpack_from("<I", payload, cur)
            cur += 4
            if vcount < 3 or vcount > 16 or cur + vcount * 8 + 4 > len(payload):
                wb_ok = False
                break
            f_verts = list(struct.unpack_from(f"<{vcount}I", payload, cur))
            cur += vcount * 4
            # 跳过 edges[vcount]
            cur += vcount * 4
            (has_more,) = struct.unpack_from("<I", payload, cur)
            cur += 4
            if has_more != 0:
                if cur + 4 > len(payload):
                    wb_ok = False
                    break
                cur += 4  # ai_mesh_id
            faces_wb.append(f_verts)

        if wb_ok and cur == len(payload):
            mesh.faces = faces_wb
            return mesh

        # 兼容回退：无 edges/has_more 的极简合成载荷（仅含 vcount + vertices）
        faces_simple: List[List[int]] = []
        cur = faces_start
        simple_ok = True
        for _ in range(num_faces):
            if cur + 4 > len(payload):
                simple_ok = False
                break
            (vcount,) = struct.unpack_from("<i", payload, cur)
            cur += 4
            if vcount < 3 or vcount > 16 or cur + vcount * 4 > len(payload):
                simple_ok = False
                break
            f_verts = list(struct.unpack_from(f"<{vcount}i", payload, cur))
            cur += vcount * 4
            faces_simple.append(f_verts)

        if simple_ok and cur == len(payload):
            mesh.faces = faces_simple
    except struct.error:
        pass
    return mesh


def _is_elevation_layer(layer_no: int, layer_name: str) -> bool:
    return layer_no == GROUND_PAINT_ELEVATION_MAGIC or layer_name == "ground_elevation"


def _is_leveling_layer(layer_no: int, layer_name: str) -> bool:
    return layer_no == GROUND_PAINT_LEVELING_MAGIC or layer_name == "ground_leveling"


@dataclass
class _GroundPaintLayer:
    layer_no: int
    name: str
    enabled: int = 1
    raw_rle_bytes: bytes = b""
    elevation_values: Optional[List[float]] = None


def _encode_elevation_rle(values: List[float]) -> bytes:
    """将 ground_elevation 浮点高度数组编码为真实 Warband Ground Paint RLE 块。"""
    n = len(values)
    if n == 0:
        return b""
    if all(v == 0.0 for v in values):
        return struct.pack("<I", n)
    # 与战团引擎及 Scotoleon 一致：rle=0, elem_count=n, 后接 n 个 float32
    return struct.pack("<2I", 0, n) + struct.pack(f"<{n}f", *[float(v) for v in values])


def _parse_ground_paint_block(
    payload: bytes,
) -> Optional[Tuple[int, int, int, List[_GroundPaintLayer], bytes]]:
    """
    解析真实 Warband Ground Paint 二进制块（保留 magic、尺寸、全部图层原始 RLE 字节与尾字节）。

    标准 Warband Ground Paint 布局：
      int32  magic        = GROUND_PAINT_MAGIC (-11873882 / 0xFF4AD1A6)
      uint32 section_size = 后续字节长度
      uint32 num_layers
      uint32 size_x       (scene_width)
      uint32 size_y       (scene_height)
      for each layer:
        int32  layer_no   (0..10 材质权重 uint8, -7793 高程 float32, -12565 顶点色 uint32)
        uint32 name_len
        bytes  name[name_len]
        uint32 enabled    (0=空层无后续数据, 非0=后接稀疏 RLE 块直到凑满 size_x*size_y)
    """
    if len(payload) < 20:
        return None
    try:
        off = 0
        magic, section_size, num_layers, size_x, size_y = struct.unpack_from("<i4I", payload, off)
        off += 20
        if magic != GROUND_PAINT_MAGIC:
            return None
        if (
            size_x < 2
            or size_y < 2
            or size_x > 2048
            or size_y > 2048
            or num_layers > 128
        ):
            return None
        block_end = 8 + section_size
        if block_end > len(payload) or block_end < 20:
            return None

        cell_count = size_x * size_y
        layers: List[_GroundPaintLayer] = []
        for _ in range(num_layers):
            if off + 8 > block_end:
                return None
            layer_no, name_len = struct.unpack_from("<iI", payload, off)
            off += 8
            if name_len > 256 or off + name_len + 4 > block_end:
                return None
            name = payload[off : off + name_len].decode("ascii", errors="ignore")
            off += name_len
            (enabled,) = struct.unpack_from("<I", payload, off)
            off += 4

            if enabled == 0:
                layers.append(_GroundPaintLayer(layer_no=layer_no, name=name, enabled=0))
                continue

            is_elev = _is_elevation_layer(layer_no, name)
            is_color = _is_leveling_layer(layer_no, name)
            elem_size = 4 if (is_elev or is_color) else 1

            rle_start = off
            remaining = cell_count
            elev_vals: Optional[List[float]] = [] if is_elev else None

            while remaining > 0:
                if off + 4 > block_end:
                    return None
                (rle_skip,) = struct.unpack_from("<I", payload, off)
                off += 4
                if rle_skip > remaining:
                    return None
                if elev_vals is not None and rle_skip > 0:
                    elev_vals.extend([0.0] * rle_skip)
                remaining -= rle_skip
                if remaining <= 0:
                    break

                if off + 4 > block_end:
                    return None
                (elem_count,) = struct.unpack_from("<I", payload, off)
                off += 4
                if elem_count == 0 or elem_count > remaining:
                    return None
                byte_len = elem_count * elem_size
                if off + byte_len > block_end:
                    return None
                if elev_vals is not None:
                    elev_vals.extend(struct.unpack_from(f"<{elem_count}f", payload, off))
                off += byte_len
                remaining -= elem_count

            raw_rle = payload[rle_start:off]
            layers.append(
                _GroundPaintLayer(
                    layer_no=layer_no,
                    name=name,
                    enabled=enabled,
                    raw_rle_bytes=raw_rle,
                    elevation_values=elev_vals,
                )
            )

        tail = payload[off:]
        return magic, size_x, size_y, layers, tail
    except struct.error:
        return None


def _serialize_ground_paint_block(
    magic: int,
    size_x: int,
    size_y: int,
    layers: List[_GroundPaintLayer],
    tail: bytes = b"",
) -> bytes:
    """将 Ground Paint 图层列表序列化为真实 Warband 二进制块（自动计算 section_size）。"""
    body_chunks: List[bytes] = [struct.pack("<3I", len(layers), size_x, size_y)]
    for layer in layers:
        name_bytes = layer.name.encode("ascii", errors="ignore")
        body_chunks.append(struct.pack("<iI", layer.layer_no, len(name_bytes)))
        body_chunks.append(name_bytes)
        body_chunks.append(struct.pack("<I", layer.enabled))
        if layer.enabled != 0:
            if layer.raw_rle_bytes:
                body_chunks.append(layer.raw_rle_bytes)
            elif layer.elevation_values is not None:
                body_chunks.append(_encode_elevation_rle(layer.elevation_values))
    if tail:
        body_chunks.append(tail)
    body = b"".join(body_chunks)
    return struct.pack("<iI", magic, len(body)) + body


def _parse_ground_elevation_payload(payload: bytes) -> ScoGroundElevation:
    """从真实 Warband Ground Paint 二进制块中提取 ground_elevation 浮点高度图（若存在）。"""
    elev = ScoGroundElevation()
    parsed = _parse_ground_paint_block(payload)
    if parsed is None:
        return elev
    _magic, size_x, size_y, layers, _tail = parsed
    for lyr in layers:
        if _is_elevation_layer(lyr.layer_no, lyr.name) and lyr.elevation_values is not None:
            if len(lyr.elevation_values) == size_x * size_y:
                elev.size_x = size_x
                elev.size_y = size_y
                elev.heights = list(lyr.elevation_values)
            break
    return elev


def parse_sco_bytes(data: bytes) -> ScoFile:
    """解析 Warband .sco 二进制字节流，支持 v0~v4 并无损保留 AI-Mesh 与 Ground Paint 原始块。"""
    if len(data) < 4:
        raise ValueError("无效的 .sco 文件：长度不足 4 字节")

    off = 0
    (first_int,) = struct.unpack_from("<i", data, off)
    off += 4

    sco = ScoFile()
    if first_int == SCO_MAGIC:
        sco.has_magic = True
        if off + 8 > len(data):
            raise ValueError("无效的 .sco 文件：头部截断")
        sco.version, num_objects = struct.unpack_from("<2i", data, off)
        off += 8
        if sco.version < 0 or sco.version > SCO_MAX_VERSION:
            raise ValueError(f"无效的 .sco 版本号: {sco.version}（支持范围 0..{SCO_MAX_VERSION}）")
    else:
        sco.has_magic = False
        sco.version = 0
        num_objects = first_int

    if num_objects < 0 or num_objects > 500_000:
        raise ValueError(f"无效的 .sco 物件数量: {num_objects}")

    for _ in range(num_objects):
        if off + 64 > len(data):
            raise ValueError("无效的 .sco 文件：物件记录截断")
        meta_type, sub_kind_no, unused_flags = struct.unpack_from("<3i", data, off)
        off += 12
        sx, sy, sz, fx, fy, fz, ux, uy, uz, ox, oy, oz = struct.unpack_from("<12f", data, off)
        off += 48
        (str_len,) = struct.unpack_from("<I", data, off)
        off += 4
        if str_len > 1024 or off + str_len > len(data):
            raise ValueError(f"无效的 .sco 物件字符串长度: {str_len}")
        id_str = data[off : off + str_len].decode("utf-8", errors="replace")
        off += str_len

        if off + 4 > len(data):
            raise ValueError("无效的 .sco 文件：缺少 variation_id")
        (var1,) = struct.unpack_from("<i", data, off)
        off += 4

        var2 = 0
        if sco.version >= 2:
            if off + 4 > len(data):
                raise ValueError("无效的 .sco 文件：缺少 variation_id_2")
            (var2,) = struct.unpack_from("<i", data, off)
            off += 4

        scale = (1.0, 1.0, 1.0)
        if sco.version >= 3:
            if off + 12 > len(data):
                raise ValueError("无效的 .sco 文件：缺少 scale")
            scale = struct.unpack_from("<3f", data, off)
            off += 12

        sco.objects.append(
            ScoMissionObject(
                meta_type=meta_type,
                sub_kind_no=sub_kind_no,
                unused_flags=unused_flags,
                rot_s=(sx, sy, sz),
                rot_f=(fx, fy, fz),
                rot_u=(ux, uy, uz),
                origin=(ox, oy, oz),
                id_str=id_str,
                variation_id=var1,
                variation_id_2=var2,
                scale=scale,
            )
        )

    # 读取 AI-Mesh 块（v4+ 带 4 字节 section_size 前缀；若此处直接是 GROUND_PAINT_MAGIC 则跳过 AI-Mesh）
    if off + 4 <= len(data):
        (next_int,) = struct.unpack_from("<i", data, off)
        if next_int != GROUND_PAINT_MAGIC:
            ai_size = next_int
            if 0 <= ai_size <= len(data) - (off + 4):
                off += 4
                ai_payload = data[off : off + ai_size]
                off += ai_size
                sco.has_ai_mesh_section = True
                sco.ai_mesh = _parse_ai_mesh_payload(ai_payload)
            else:
                sco.trailing_bytes = data[off:]
                return sco

    # 读取 Ground Paint 块（真实战团格式：直接以 GROUND_PAINT_MAGIC + section_size 开头，无外层长度前缀）
    if off + 8 <= len(data):
        gp_magic, gp_section_size = struct.unpack_from("<iI", data, off)
        if gp_magic == GROUND_PAINT_MAGIC and gp_section_size <= len(data) - (off + 8):
            gp_block = data[off : off + 8 + gp_section_size]
            off += 8 + gp_section_size
            sco.raw_ground_paint_bytes = gp_block
            sco.elevation = _parse_ground_elevation_payload(gp_block)
        else:
            sco.trailing_bytes = data[off:]
            return sco

    if off < len(data):
        sco.trailing_bytes = data[off:]

    return sco


def serialize_sco_bytes(sco: ScoFile) -> bytes:
    """将 ScoFile 序列化为真实 Warband .sco 二进制字节流，完整保留 AI-Mesh 与 Ground Paint。"""
    chunks: List[bytes] = []
    if sco.has_magic:
        chunks.append(struct.pack("<3i", SCO_MAGIC, sco.version, len(sco.objects)))
    else:
        chunks.append(struct.pack("<i", len(sco.objects)))

    for obj in sco.objects:
        chunks.append(struct.pack("<3i", obj.meta_type, obj.sub_kind_no, obj.unused_flags))
        chunks.append(
            struct.pack(
                "<12f",
                obj.rot_s[0], obj.rot_s[1], obj.rot_s[2],
                obj.rot_f[0], obj.rot_f[1], obj.rot_f[2],
                obj.rot_u[0], obj.rot_u[1], obj.rot_u[2],
                obj.origin[0], obj.origin[1], obj.origin[2],
            )
        )
        id_bytes = obj.id_str.encode("utf-8")
        chunks.append(struct.pack("<I", len(id_bytes)))
        chunks.append(id_bytes)
        chunks.append(struct.pack("<i", obj.variation_id))
        if sco.version >= 2:
            chunks.append(struct.pack("<i", obj.variation_id_2))
        if sco.version >= 3:
            chunks.append(struct.pack("<3f", obj.scale[0], obj.scale[1], obj.scale[2]))

    ai_raw = sco.ai_mesh.raw_bytes
    if not ai_raw and (sco.ai_mesh.vertices or sco.ai_mesh.faces):
        ai_raw = serialize_ai_mesh_bytes(sco.ai_mesh)
    gp_raw = sco.raw_ground_paint_bytes

    # 真实战团格式：v4 有 AI-Mesh 或存在 Ground Paint 时必须先写出 AI-Mesh 长度前缀与载荷
    write_ai_section = bool(ai_raw) or sco.has_ai_mesh_section or (sco.version >= 4 and bool(gp_raw))
    if write_ai_section:
        chunks.append(struct.pack("<i", len(ai_raw)))
        chunks.append(ai_raw)

    # 真实战团格式：Ground Paint 块自身以 [GROUND_PAINT_MAGIC, section_size] 开头，不额外加长度前缀；室内场景无 Ground Paint 时直接结束
    if gp_raw:
        chunks.append(gp_raw)

    if sco.trailing_bytes:
        chunks.append(sco.trailing_bytes)

    return b"".join(chunks)


def load_sco_file(file_path: Path) -> ScoFile:
    return parse_sco_bytes(file_path.read_bytes())


def _atomic_write_sco_bytes(
    file_path: Path,
    payload: bytes,
    backup_dir: Optional[Path],
    original_mtime: Optional[float] = None,
    description: str = "保存 .sco 场景文件",
) -> Optional[Path]:
    """统一二进制原子写入：并发 mtime 校验 + 微秒/nonce 备份 + flush/fsync + 异常清理 + changelog.jsonl。"""
    file_path = Path(file_path)
    if original_mtime is not None and file_path.exists():
        current_mtime = file_path.stat().st_mtime
        if abs(current_mtime - original_mtime) > 1e-4:
            raise ConcurrencyConflictError(
                f"文件 {file_path.name} 已被外部修改，为防止覆盖冲突已中止保存，请重新载入场景。"
            )

    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    nonce = uuid.uuid4().hex[:6]

    backup_created: Optional[Path] = None
    bdir_resolved: Optional[Path] = None
    if backup_dir is not None:
        bdir_resolved = Path(backup_dir).resolve()
        if file_path.exists():
            bdir_resolved.mkdir(parents=True, exist_ok=True)
            backup_created = bdir_resolved / f"{file_path.name}.{ts}_{nonce}.bak"
            shutil.copy2(file_path, backup_created)

    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = file_path.with_name(f".{file_path.name}.{ts}_{nonce}.tmp")
    try:
        with open(tmp_path, "wb") as tf:
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, file_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    if bdir_resolved is not None:
        bdir_resolved.mkdir(parents=True, exist_ok=True)
        log_file = bdir_resolved / "changelog.jsonl"
        entry = {
            "timestamp": datetime.now().isoformat(),
            "file": str(file_path.resolve()),
            "description": description,
            "backup": str(backup_created) if backup_created else None,
        }
        with open(log_file, "a", encoding="utf-8") as lf:
            lf.write(json.dumps(entry, ensure_ascii=False) + "\n")

    return backup_created


def save_sco_file(
    file_path: Path,
    sco: ScoFile,
    backup_dir: Path,
    original_mtime: Optional[float] = None,
) -> Optional[Path]:
    """带并发冲突保护、唯一临时文件、fsync、原始字节备份与 changelog 记录的原子 .sco 写入函数。"""
    payload = serialize_sco_bytes(sco)
    return _atomic_write_sco_bytes(
        file_path=file_path,
        payload=payload,
        backup_dir=backup_dir,
        original_mtime=original_mtime,
        description=f"保存场景 {Path(file_path).name}",
    )


# 兼容别名
ScoDocument = ScoFile


def serialize_ai_mesh_bytes(ai_mesh: ScoAiMesh) -> bytes:
    """
    将 ScoAiMesh 顶点与面重建边表并序列化为真实 Warband AI-Mesh 二进制载荷：
    包含 vertices、重算后的半边邻接表 edges（边界边补 -10000），以及每面的 vertices + edges + has_more(=0)。
    """
    valid_faces = [[int(vi) for vi in face] for face in ai_mesh.faces if 3 <= len(face) <= 16]

    edges_list: List[Tuple[int, int, List[int]]] = []
    directed_lookup: Dict[Tuple[int, int], int] = {}
    undirected_lookup: Dict[Tuple[int, int], int] = {}
    edges_in_face: List[List[int]] = []

    for fi, face in enumerate(valid_faces):
        f_edge_indices: List[int] = []
        n = len(face)
        for j in range(n):
            a = face[j]
            b = face[(j + 1) % n]
            rev_key = (b, a)
            undir_key = (a, b) if a <= b else (b, a)
            if rev_key in directed_lookup and len(edges_list[directed_lookup[rev_key]][2]) < 2:
                eidx = directed_lookup[rev_key]
                edges_list[eidx][2].append(fi)
                f_edge_indices.append(eidx)
            elif undir_key in undirected_lookup and len(edges_list[undirected_lookup[undir_key]][2]) < 2:
                eidx = undirected_lookup[undir_key]
                edges_list[eidx][2].append(fi)
                f_edge_indices.append(eidx)
            else:
                eidx = len(edges_list)
                edges_list.append((a, b, [fi]))
                directed_lookup[(a, b)] = eidx
                undirected_lookup.setdefault(undir_key, eidx)
                f_edge_indices.append(eidx)
        edges_in_face.append(f_edge_indices)

    chunks: List[bytes] = [struct.pack("<I", len(ai_mesh.vertices))]
    for vx, vy, vz in ai_mesh.vertices:
        chunks.append(struct.pack("<3f", float(vx), float(vy), float(vz)))

    chunks.append(struct.pack("<I", len(edges_list)))
    for vtx_a, vtx_b, face_refs in edges_list:
        face_cnt = len(face_refs)
        f0 = face_refs[0]
        f1 = face_refs[1] if face_cnt >= 2 else AI_MESH_NO_FACE
        chunks.append(struct.pack("<5i", face_cnt, vtx_a, vtx_b, f0, f1))

    chunks.append(struct.pack("<I", len(valid_faces)))
    for fi, face in enumerate(valid_faces):
        vcount = len(face)
        chunks.append(struct.pack("<I", vcount))
        chunks.append(struct.pack(f"<{vcount}I", *face))
        chunks.append(struct.pack(f"<{vcount}I", *edges_in_face[fi]))
        chunks.append(struct.pack("<I", 0))  # has_more = 0

    return b"".join(chunks)


def save_sco_keep_rest(
    sco_doc: ScoFile,
    target_path: Path,
    *,
    override_ai_blob: Optional[bytes] = None,
    override_terrain_blob: Optional[bytes] = None,
    backup_dir: Optional[Path] = None,
    original_mtime: Optional[float] = None,
) -> Optional[Path]:
    """
    无损局部写回 .sco：支持单独替换 AI-Mesh 或 Ground Paint 二进制块，
    其余原始字节块与 trailing_bytes 原样透传。
    采用带时间戳与随机 nonce 的 fsync 原子写回 + mtime 并发冲突检测 + changelog 记录。
    """
    work_doc = copy.copy(sco_doc)
    if override_ai_blob is not None:
        work_doc.ai_mesh = _parse_ai_mesh_payload(override_ai_blob)
        work_doc.has_ai_mesh_section = True
    if override_terrain_blob is not None:
        work_doc.raw_ground_paint_bytes = override_terrain_blob
        work_doc.elevation = _parse_ground_elevation_payload(override_terrain_blob)

    payload = serialize_sco_bytes(work_doc)
    return _atomic_write_sco_bytes(
        file_path=target_path,
        payload=payload,
        backup_dir=backup_dir,
        original_mtime=original_mtime,
        description=f"局部保留写回场景 {Path(target_path).name}",
    )


def merge_terrain_keep_material(
    dst_doc: ScoFile,
    src_doc: ScoFile,
    *,
    allow_resample: bool = False,
) -> Tuple[ScoFile, str]:
    """
    将 src_doc 的高程层（ground_elevation）覆盖到 dst_doc 上，
    同时完整保留 dst_doc 的全部地面材质涂抹层（ground_paint layers 原始 RLE 字节无损透传）。
    返回 (新 ScoFile 副本, 诊断说明)。
    """
    src_parsed = _parse_ground_paint_block(src_doc.raw_ground_paint_bytes)
    src_elev_values: Optional[List[float]] = None
    src_sx = 0
    src_sy = 0

    if src_parsed is not None:
        _smagic, src_sx, src_sy, src_layers, _stail = src_parsed
        for lyr in src_layers:
            if _is_elevation_layer(lyr.layer_no, lyr.name) and lyr.elevation_values is not None:
                src_elev_values = list(lyr.elevation_values)
                break

    if src_elev_values is None:
        if src_doc.elevation.is_valid():
            src_sx = src_doc.elevation.size_x
            src_sy = src_doc.elevation.size_y
            src_elev_values = list(src_doc.elevation.heights)
        else:
            raise ValueError("源 .sco 不包含有效的地形高程层 (ground_elevation)，无法合并。")

    out_doc = copy.deepcopy(dst_doc)
    dst_parsed = _parse_ground_paint_block(dst_doc.raw_ground_paint_bytes)

    if dst_parsed is None:
        # 目标没有地面材质块，直接用源高程新建真实战团格式单层 ground_paint
        new_layer = _GroundPaintLayer(
            layer_no=GROUND_PAINT_ELEVATION_MAGIC,
            name="ground_elevation",
            enabled=1,
            elevation_values=list(src_elev_values),
        )
        new_gp = _serialize_ground_paint_block(GROUND_PAINT_MAGIC, src_sx, src_sy, [new_layer])
        out_doc.raw_ground_paint_bytes = new_gp
        out_doc.elevation = _parse_ground_elevation_payload(new_gp)
        return out_doc, f"目标无原有地面材质层，已直接写入源高程 ({src_sx}x{src_sy})"

    d_magic, dst_sx, dst_sy, dst_layers, d_tail = dst_parsed

    if (dst_sx, dst_sy) != (src_sx, src_sy):
        if not allow_resample:
            raise ValueError(
                f"地形高程网格尺寸不一致：目标 {dst_sx}x{dst_sy} != 源 {src_sx}x{src_sy}。"
                "请确保两场景网格尺寸一致，或显式开启 allow_resample=True 进行双线性重采样。"
            )
        src_grid = ScoGroundElevation(size_x=src_sx, size_y=src_sy, heights=src_elev_values)
        resampled: List[float] = []
        src_bounds = (0.0, 0.0, float(src_sx - 1), float(src_sy - 1))
        for iy in range(dst_sy):
            vy = (iy / float(dst_sy - 1)) * float(src_sy - 1)
            for ix in range(dst_sx):
                vx = (ix / float(dst_sx - 1)) * float(src_sx - 1)
                z = src_grid.get_ground_z(vx, vy, bounds=src_bounds)
                resampled.append(float(z if z is not None else 0.0))
        final_elev = resampled
        mat_count = sum(1 for l in dst_layers if not _is_elevation_layer(l.layer_no, l.name))
        note = (
            f"已将源高程由 {src_sx}x{src_sy} 双线性重采样至 {dst_sx}x{dst_sy} 并覆盖，"
            f"完整保留目标 {mat_count} 个材质层"
        )
    else:
        final_elev = list(src_elev_values)
        mat_count = sum(1 for l in dst_layers if not _is_elevation_layer(l.layer_no, l.name))
        note = (
            f"高程网格精确匹配 ({dst_sx}x{dst_sy})，已替换高程层并保留目标 "
            f"{mat_count} 个材质层"
        )

    replaced = False
    new_layers: List[_GroundPaintLayer] = []
    for lyr in dst_layers:
        if _is_elevation_layer(lyr.layer_no, lyr.name):
            new_layers.append(
                _GroundPaintLayer(
                    layer_no=lyr.layer_no,
                    name=lyr.name,
                    enabled=1,
                    elevation_values=final_elev,
                )
            )
            replaced = True
        else:
            new_layers.append(lyr)
    if not replaced:
        new_layers.append(
            _GroundPaintLayer(
                layer_no=GROUND_PAINT_ELEVATION_MAGIC,
                name="ground_elevation",
                enabled=1,
                elevation_values=final_elev,
            )
        )

    new_gp = _serialize_ground_paint_block(d_magic, dst_sx, dst_sy, new_layers, d_tail)
    out_doc.raw_ground_paint_bytes = new_gp
    out_doc.elevation = _parse_ground_elevation_payload(new_gp)
    return out_doc, note
