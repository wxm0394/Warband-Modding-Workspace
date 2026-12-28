import math
import os
import shutil
import struct
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple
from core.backup_diff.transaction import ConcurrencyConflictError

SCO_MAGIC = -1234567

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
    """安全解析标准 Warband AI-Mesh 顶点与面数据；格式不符时仍完整保留 raw_bytes。"""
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

        # 跳过 edges 段（若存在标准结构: num_edges + 每条边 4*int32 + 4*int32/flags 视版本而定）
        # 优先尝试解析紧邻的 faces（简洁测试格式或标准格式）
        if off + 4 <= len(payload):
            (num_edges,) = struct.unpack_from("<i", payload, off)
            off += 4
            # 战团标准 AI-Mesh edge: 4 ints (start_v, end_v, left_f, right_f) + 1 int unused = 20 bytes
            edge_bytes = num_edges * 20
            if 0 <= num_edges <= 400_000 and off + edge_bytes + 4 <= len(payload):
                off += edge_bytes
                (num_faces,) = struct.unpack_from("<i", payload, off)
                off += 4
                if 0 <= num_faces <= 200_000:
                    faces: List[List[int]] = []
                    for _ in range(num_faces):
                        if off + 4 > len(payload):
                            break
                        (vcount,) = struct.unpack_from("<i", payload, off)
                        off += 4
                        if vcount < 3 or vcount > 4 or off + vcount * 4 > len(payload):
                            break
                        f_verts = list(struct.unpack_from(f"<{vcount}i", payload, off))
                        off += vcount * 4
                        # 标准战团面后附带邻接面(vcount*4) + flags(4) + 16 字节保留（若空间够则跳过）
                        faces.append(f_verts)
                        # 检查下一条是否还带有邻接面（简易判断：若剩余足够且下一 int 不是 3/4）
                        if off + vcount * 4 <= len(payload):
                            peek_next = struct.unpack_from("<i", payload, off)[0]
                            if peek_next not in (3, 4):
                                off += vcount * 4
                    mesh.faces = faces
    except struct.error:
        pass
    return mesh


def _parse_ground_elevation_payload(payload: bytes) -> ScoGroundElevation:
    """从 Ground Paint 二进制块中提取 ground_elevation 浮点高度图（若存在）。"""
    elev = ScoGroundElevation()
    if len(payload) < 16:
        return elev

    try:
        off = 0
        magic, size_x, size_y, num_layers = struct.unpack_from("<4i", payload, off)
        off += 16
        if size_x < 2 or size_y < 2 or size_x > 1024 or size_y > 1024 or num_layers < 0 or num_layers > 64:
            return elev

        cell_count = size_x * size_y
        for _ in range(num_layers):
            if off + 8 > len(payload):
                break
            (layer_no,) = struct.unpack_from("<i", payload, off)
            off += 4
            (name_len,) = struct.unpack_from("<i", payload, off)
            off += 4
            if name_len < 0 or name_len > 256 or off + name_len > len(payload):
                break
            layer_name = payload[off : off + name_len].decode("ascii", errors="ignore")
            off += name_len

            if layer_no == -1 or layer_name == "ground_elevation":
                if off + cell_count * 4 <= len(payload):
                    elev.size_x = size_x
                    elev.size_y = size_y
                    elev.heights = list(struct.unpack_from(f"<{cell_count}f", payload, off))
                break
            else:
                # 其他普通图层为 cell_count 个 float32 权重
                if off + cell_count * 4 > len(payload):
                    break
                off += cell_count * 4
    except struct.error:
        pass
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

    # 读取 AI-Mesh 块（带 4 字节长度前缀）
    if off + 4 <= len(data):
        (ai_size,) = struct.unpack_from("<i", data, off)
        off += 4
        if 0 <= ai_size <= len(data) - off:
            ai_payload = data[off : off + ai_size]
            off += ai_size
            sco.ai_mesh = _parse_ai_mesh_payload(ai_payload)
        else:
            # 异常偏移时作为尾部保留，不强行破坏
            sco.trailing_bytes = data[off - 4 :]
            return sco

    # 读取 Ground Paint 块（带 4 字节长度前缀）
    if off + 4 <= len(data):
        (gp_size,) = struct.unpack_from("<i", data, off)
        off += 4
        if 0 <= gp_size <= len(data) - off:
            gp_payload = data[off : off + gp_size]
            off += gp_size
            sco.raw_ground_paint_bytes = gp_payload
            sco.elevation = _parse_ground_elevation_payload(gp_payload)
        else:
            sco.trailing_bytes = data[off - 4 :]
            return sco

    if off < len(data):
        sco.trailing_bytes = data[off:]

    return sco


def serialize_sco_bytes(sco: ScoFile) -> bytes:
    """将 ScoFile 序列化为标准 Warband .sco 二进制字节流，完整保留 AI-Mesh 与 Ground Paint。"""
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

    # 仅当原始流存在 AI-Mesh / Ground Paint 或非空时写出长度头
    ai_raw = sco.ai_mesh.raw_bytes
    gp_raw = sco.raw_ground_paint_bytes
    if ai_raw or gp_raw or sco.has_magic:
        chunks.append(struct.pack("<i", len(ai_raw)))
        chunks.append(ai_raw)
        chunks.append(struct.pack("<i", len(gp_raw)))
        chunks.append(gp_raw)

    if sco.trailing_bytes:
        chunks.append(sco.trailing_bytes)

    return b"".join(chunks)


def load_sco_file(file_path: Path) -> ScoFile:
    return parse_sco_bytes(file_path.read_bytes())


def save_sco_file(
    file_path: Path,
    sco: ScoFile,
    backup_dir: Path,
    original_mtime: Optional[float] = None,
) -> Optional[Path]:
    """带并发冲突保护、微秒级原始字节备份与原子替换的 .sco 写入函数。"""
    if original_mtime is not None and file_path.exists():
        current_mtime = file_path.stat().st_mtime
        if abs(current_mtime - original_mtime) > 1e-4:
            raise ConcurrencyConflictError(
                f"文件 {file_path.name} 已被外部修改，为防止覆盖冲突已中止保存，请重新载入场景。"
            )

    backup_created: Optional[Path] = None
    if file_path.exists():
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_created = backup_dir / f"{file_path.name}.{ts}.bak"
        shutil.copy2(file_path, backup_created)

    payload = serialize_sco_bytes(sco)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = file_path.with_suffix(file_path.suffix + ".tmp")
    tmp_path.write_bytes(payload)
    os.replace(tmp_path, file_path)
    return backup_created
