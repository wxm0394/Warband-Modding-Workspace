import math
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from core.scene_editor.brf_indexer import _find_section_offsets, _read_len_str


@dataclass
class BrfGeometry:
    """轻量级 BRF 静态网格 / 碰撞体几何数据（用于 3D 灰模与碰撞体预览）"""
    name: str
    kind: str = "mesh"  # "mesh" or "body"
    vertices: List[Tuple[float, float, float]] = field(default_factory=list)
    triangles: List[Tuple[int, int, int]] = field(default_factory=list)
    bbox_min: Tuple[float, float, float] = (-0.5, -0.5, 0.0)
    bbox_max: Tuple[float, float, float] = (0.5, 0.5, 1.0)

    def compute_bbox(self):
        if not self.vertices:
            return
        xs = [v[0] for v in self.vertices]
        ys = [v[1] for v in self.vertices]
        zs = [v[2] for v in self.vertices]
        self.bbox_min = (min(xs), min(ys), min(zs))
        self.bbox_max = (max(xs), max(ys), max(zs))


def make_unit_box_geometry(
    name: str = "box_proxy",
    half_extents: Tuple[float, float, float] = (0.6, 0.6, 1.0),
    z_base: float = 0.0,
    kind: str = "mesh",
) -> BrfGeometry:
    """生成回退占位立方体（当 BRF 中未找到具体几何或来自 CommonRes 时使用）。"""
    hx, hy, hz = half_extents
    z0 = z_base
    z1 = z_base + hz * 2.0
    verts = [
        (-hx, -hy, z0), (hx, -hy, z0), (hx, hy, z0), (-hx, hy, z0),
        (-hx, -hy, z1), (hx, -hy, z1), (hx, hy, z1), (-hx, hy, z1),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2),  # bottom
        (4, 5, 6), (4, 6, 7),  # top
        (0, 1, 5), (0, 5, 4),  # front
        (2, 3, 7), (2, 7, 6),  # back
        (1, 2, 6), (1, 6, 5),  # right
        (3, 0, 4), (3, 4, 7),  # left
    ]
    g = BrfGeometry(name=name, kind=kind, vertices=verts, triangles=tris)
    g.compute_bbox()
    return g


def _make_octahedron(cx: float, cy: float, cz: float, radius: float, offset_idx: int) -> Tuple[List[Tuple[float, float, float]], List[Tuple[int, int, int]]]:
    r = max(0.05, abs(radius))
    verts = [
        (cx + r, cy, cz),
        (cx - r, cy, cz),
        (cx, cy + r, cz),
        (cx, cy - r, cz),
        (cx, cy, cz + r),
        (cx, cy, cz - r),
    ]
    o = offset_idx
    tris = [
        (o + 0, o + 2, o + 4), (o + 2, o + 1, o + 4),
        (o + 1, o + 3, o + 4), (o + 3, o + 0, o + 4),
        (o + 2, o + 0, o + 5), (o + 1, o + 2, o + 5),
        (o + 3, o + 1, o + 5), (o + 0, o + 3, o + 5),
    ]
    return verts, tris


def _parse_mesh_section_geometries(chunk: bytes, max_tris_per_mesh: int = 8000) -> Dict[str, BrfGeometry]:
    """
    从 BRF `mesh` 节解析静态灰模几何（兼容标准 Warband Mesh 二进制布局：
    name, flags, material, num_pos, pos[3f], num_skin, ..., num_frames, frames, num_verts, verts, num_faces, faces）。
    遇到非常规变体时安全跳过，不抛出异常。
    """
    geoms: Dict[str, BrfGeometry] = {}
    if len(chunk) < 4:
        return geoms

    (count,) = struct.unpack_from("<i", chunk, 0)
    if count <= 0 or count > 20_000:
        return geoms

    off = 4
    for _ in range(count):
        res_name = _read_len_str(chunk, off)
        if res_name is None:
            break
        mesh_name, off = res_name
        if off + 4 > len(chunk):
            break
        (_flags,) = struct.unpack_from("<I", chunk, off)
        off += 4

        res_mat = _read_len_str(chunk, off)
        if res_mat is None:
            break
        _mat_name, off = res_mat

        if off + 4 > len(chunk):
            break
        (num_pos,) = struct.unpack_from("<i", chunk, off)
        off += 4
        if num_pos < 0 or num_pos > 200_000 or off + num_pos * 12 > len(chunk):
            break

        positions: List[Tuple[float, float, float]] = []
        for _p in range(num_pos):
            px, py, pz = struct.unpack_from("<3f", chunk, off)
            off += 12
            positions.append((px, py, pz))

        # 跳过可选 skinning 权重表 (num_skin)
        if off + 4 > len(chunk):
            break
        (num_skin,) = struct.unpack_from("<i", chunk, off)
        off += 4
        if num_skin < 0 or num_skin > 200_000:
            break
        if num_skin > 0:
            # 跳过 rigging: 每个条目通常含 (pos_idx, bone_idx, weight) 或嵌套表；保守中止后续流但保留已解析位置
            break

        # 跳过额外 morph frames (num_frames)
        if off + 4 > len(chunk):
            break
        (num_frames,) = struct.unpack_from("<i", chunk, off)
        off += 4
        if num_frames < 0 or num_frames > 1024:
            break
        skip_ok = True
        for _f in range(num_frames):
            # frame: time(4) + num_pos_f(4) + pos(12*N) + num_norm(4) + norm(12*M)
            if off + 8 > len(chunk):
                skip_ok = False
                break
            _ftime, f_npos = struct.unpack_from("<2i", chunk, off)
            off += 8
            if f_npos < 0 or off + f_npos * 12 + 4 > len(chunk):
                skip_ok = False
                break
            off += f_npos * 12
            (f_nnorm,) = struct.unpack_from("<i", chunk, off)
            off += 4
            if f_nnorm < 0 or off + f_nnorm * 12 > len(chunk):
                skip_ok = False
                break
            off += f_nnorm * 12
        if not skip_ok:
            break

        # 读取顶点索引映射表 (num_verts): 每个顶点 36 bytes (pos_idx:i, color:I, norm:3f, tangent:3f, uv:2f -> 40 or 36 bytes)
        # 兼容紧凑格式 (pos_idx:i, color:I, norm:3f, uv:2f = 28 bytes) 与标准 Warband 格式
        if off + 4 > len(chunk):
            break
        (num_verts,) = struct.unpack_from("<i", chunk, off)
        off += 4
        if num_verts < 0 or num_verts > 400_000:
            break

        # 探测顶点步长：尝试 28 bytes (简洁/经典) 或 40 bytes (带切线)，看后续 num_faces 是否合法
        vert_to_pos: List[int] = []
        matched_stride: Optional[int] = None
        for stride in (28, 40, 36, 4):
            cand_end = off + num_verts * stride
            if cand_end + 4 <= len(chunk):
                (cand_faces,) = struct.unpack_from("<i", chunk, cand_end)
                if 0 <= cand_faces <= 400_000 and cand_end + 4 + cand_faces * 12 <= len(chunk):
                    matched_stride = stride
                    break
        if matched_stride is None:
            break

        for vi in range(num_verts):
            (p_idx,) = struct.unpack_from("<i", chunk, off + vi * matched_stride)
            vert_to_pos.append(p_idx)
        off += num_verts * matched_stride

        (num_faces,) = struct.unpack_from("<i", chunk, off)
        off += 4
        tris: List[Tuple[int, int, int]] = []
        step = max(1, num_faces // max_tris_per_mesh) if num_faces > max_tris_per_mesh else 1
        for fi in range(num_faces):
            i0, i1, i2 = struct.unpack_from("<3i", chunk, off)
            off += 12
            if fi % step != 0:
                continue
            if 0 <= i0 < len(vert_to_pos) and 0 <= i1 < len(vert_to_pos) and 0 <= i2 < len(vert_to_pos):
                p0, p1, p2 = vert_to_pos[i0], vert_to_pos[i1], vert_to_pos[i2]
                if 0 <= p0 < len(positions) and 0 <= p1 < len(positions) and 0 <= p2 < len(positions):
                    tris.append((p0, p1, p2))

        if positions and tris:
            g = BrfGeometry(name=mesh_name, kind="mesh", vertices=positions, triangles=tris)
            g.compute_bbox()
            geoms[mesh_name] = g

    return geoms


def _parse_body_section_geometries(chunk: bytes) -> Dict[str, BrfGeometry]:
    """
    从 BRF `body` 节解析碰撞体几何（支持 Warband `manifold`、`face`、`sphere`、`capsule`）。
    """
    geoms: Dict[str, BrfGeometry] = {}
    if len(chunk) < 4:
        return geoms

    (count,) = struct.unpack_from("<i", chunk, 0)
    if count <= 0 or count > 20_000:
        return geoms

    off = 4
    for _ in range(count):
        res_name = _read_len_str(chunk, off)
        if res_name is None:
            break
        body_name, off = res_name

        # 每个 body 可以是 "composite"（含多个子体）或单个原语 ("manifold" / "sphere" / "capsule" / "face")
        res_type = _read_len_str(chunk, off)
        if res_type is None:
            break
        btype, off = res_type

        sub_count = 1
        if btype == "composite":
            if off + 4 > len(chunk):
                break
            (sub_count,) = struct.unpack_from("<i", chunk, off)
            off += 4
            if sub_count < 0 or sub_count > 1024:
                break

        verts: List[Tuple[float, float, float]] = []
        tris: List[Tuple[int, int, int]] = []
        ok = True

        for sub_idx in range(sub_count):
            if btype == "composite":
                rsub = _read_len_str(chunk, off)
                if rsub is None:
                    ok = False
                    break
                cur_type, off = rsub
            else:
                cur_type = btype

            if cur_type == "manifold":
                if off + 4 > len(chunk):
                    ok = False
                    break
                (n_pos,) = struct.unpack_from("<i", chunk, off)
                off += 4
                if n_pos < 0 or n_pos > 200_000 or off + n_pos * 12 > len(chunk):
                    ok = False
                    break
                base_v = len(verts)
                for _p in range(n_pos):
                    px, py, pz = struct.unpack_from("<3f", chunk, off)
                    off += 12
                    verts.append((px, py, pz))

                if off + 4 > len(chunk):
                    ok = False
                    break
                (n_faces,) = struct.unpack_from("<i", chunk, off)
                off += 4
                if n_faces < 0 or n_faces > 200_000:
                    ok = False
                    break
                for _f in range(n_faces):
                    if off + 12 > len(chunk):
                        ok = False
                        break
                    # Warband manifold face: orientation(4), flags(4), num_verts(4), indices(4*k)
                    _orient, _fflags, f_nv = struct.unpack_from("<3i", chunk, off)
                    off += 12
                    if f_nv < 3 or f_nv > 16 or off + f_nv * 4 > len(chunk):
                        ok = False
                        break
                    f_idx = list(struct.unpack_from(f"<{f_nv}i", chunk, off))
                    off += f_nv * 4
                    # 扇形三角化
                    for k in range(1, f_nv - 1):
                        tris.append((base_v + f_idx[0], base_v + f_idx[k], base_v + f_idx[k + 1]))

            elif cur_type == "sphere":
                if off + 20 > len(chunk):
                    ok = False
                    break
                rad, cx, cy, cz, _flags = struct.unpack_from("<4fi", chunk, off)
                off += 20
                sv, st = _make_octahedron(cx, cy, cz, rad, len(verts))
                verts.extend(sv)
                tris.extend(st)

            elif cur_type == "capsule":
                if off + 32 > len(chunk):
                    ok = False
                    break
                rad, x1, y1, z1, x2, y2, z2, _flags = struct.unpack_from("<7fi", chunk, off)
                off += 32
                mx, my, mz = (x1 + x2) * 0.5, (y1 + y2) * 0.5, (z1 + z2) * 0.5
                half_len = max(rad, math.dist((x1, y1, z1), (x2, y2, z2)) * 0.5)
                sv, st = _make_octahedron(mx, my, mz, max(rad, half_len * 0.5), len(verts))
                verts.extend(sv)
                tris.extend(st)

            elif cur_type == "face":
                if off + 4 > len(chunk):
                    ok = False
                    break
                (n_pos,) = struct.unpack_from("<i", chunk, off)
                off += 4
                if n_pos < 3 or n_pos > 32 or off + n_pos * 12 + 4 > len(chunk):
                    ok = False
                    break
                base_v = len(verts)
                for _p in range(n_pos):
                    px, py, pz = struct.unpack_from("<3f", chunk, off)
                    off += 12
                    verts.append((px, py, pz))
                off += 4  # flags
                for k in range(1, n_pos - 1):
                    tris.append((base_v, base_v + k, base_v + k + 1))
            else:
                ok = False
                break

        if not ok:
            break
        if verts and tris:
            g = BrfGeometry(name=body_name, kind="body", vertices=verts, triangles=tris)
            g.compute_bbox()
            geoms[body_name] = g

    return geoms


def load_brf_geometries(brf_path: Path) -> Tuple[Dict[str, BrfGeometry], Dict[str, BrfGeometry]]:
    """
    从单个 Warband .brf 文件中提取静态灰模 (meshes) 与碰撞体 (bodies) 几何。
    返回 (meshes_dict, bodies_dict)。
    """
    meshes: Dict[str, BrfGeometry] = {}
    bodies: Dict[str, BrfGeometry] = {}
    if not brf_path.exists():
        return meshes, bodies

    data = brf_path.read_bytes()
    hdr = _read_len_str(data, 0)
    if hdr is None or hdr[0] != "rfver ":
        return meshes, bodies

    sections = _find_section_offsets(data)
    for idx, (sec_name, _hdr_off, payload_off) in enumerate(sections):
        next_hdr = sections[idx + 1][1] if idx + 1 < len(sections) else len(data)
        chunk = data[payload_off:next_hdr]
        if sec_name == "mesh":
            meshes.update(_parse_mesh_section_geometries(chunk))
        elif sec_name == "body":
            bodies.update(_parse_body_section_geometries(chunk))

    return meshes, bodies
