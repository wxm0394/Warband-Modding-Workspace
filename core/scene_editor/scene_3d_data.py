import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from core.scene_editor.sco_parser import ScoFile, ScoGroundElevation, ScoMissionObject
from core.scene_editor.brf_indexer import ScenePropRecord, SceneRecord
from core.scene_editor.brf_geometry import BrfGeometry, make_unit_box_geometry
from core.scene_editor.terrain_code import (
    compose_terrain_elevation,
    generate_base_terrain,
    parse_terrain_code,
)


def transform_point(obj: ScoMissionObject, pt: Tuple[float, float, float]) -> Tuple[float, float, float]:
    """按 Warband .sco 4x3 正交基底 + 缩放 + 平移矩阵将局部顶点变换到世界坐标。"""
    lx = pt[0] * obj.scale[0]
    ly = pt[1] * obj.scale[1]
    lz = pt[2] * obj.scale[2]
    wx = obj.rot_s[0] * lx + obj.rot_f[0] * ly + obj.rot_u[0] * lz + obj.origin[0]
    wy = obj.rot_s[1] * lx + obj.rot_f[1] * ly + obj.rot_u[1] * lz + obj.origin[1]
    wz = obj.rot_s[2] * lx + obj.rot_f[2] * ly + obj.rot_u[2] * lz + obj.origin[2]
    return (wx, wy, wz)


def compute_face_normal(
    v0: Tuple[float, float, float],
    v1: Tuple[float, float, float],
    v2: Tuple[float, float, float],
) -> Tuple[float, float, float]:
    ax, ay, az = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
    bx, by, bz = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
    nx = ay * bz - az * by
    ny = az * bx - ax * bz
    nz = ax * by - ay * bx
    length = math.sqrt(nx * nx + ny * ny + nz * nz)
    if length < 1e-8:
        return (0.0, 0.0, 1.0)
    return (nx / length, ny / length, nz / length)


@dataclass
class OrbitFlyCamera:
    """支持 WASD 飞行漫游、右键视角旋转与一键聚焦选中物件的 3D 相机（Z-Up 战团坐标系）"""
    x: float = 0.0
    y: float = -40.0
    z: float = 25.0
    yaw_deg: float = 90.0   # +Y 为正前方
    pitch_deg: float = -25.0

    def forward_vec(self) -> Tuple[float, float, float]:
        yr = math.radians(self.yaw_deg)
        pr = math.radians(self.pitch_deg)
        cp = math.cos(pr)
        return (cp * math.cos(yr), cp * math.sin(yr), math.sin(pr))

    def right_vec(self) -> Tuple[float, float, float]:
        fx, fy, _ = self.forward_vec()
        length = math.hypot(fx, fy)
        if length < 1e-6:
            return (1.0, 0.0, 0.0)
        return (fy / length, -fx / length, 0.0)

    def view_target(self, dist: float = 10.0) -> Tuple[float, float, float]:
        fx, fy, fz = self.forward_vec()
        return (self.x + fx * dist, self.y + fy * dist, self.z + fz * dist)

    def move(self, forward: float = 0.0, right: float = 0.0, up: float = 0.0):
        fx, fy, fz = self.forward_vec()
        rx, ry, _ = self.right_vec()
        self.x += fx * forward + rx * right
        self.y += fy * forward + ry * right
        self.z += fz * forward + up

    def rotate(self, delta_yaw: float, delta_pitch: float):
        self.yaw_deg = (self.yaw_deg + delta_yaw) % 360.0
        self.pitch_deg = max(-89.0, min(89.0, self.pitch_deg + delta_pitch))

    def focus_on(self, tx: float, ty: float, tz: float, distance: float = 18.0):
        """将相机平滑定位到目标点斜上方并朝向目标。"""
        self.yaw_deg = 90.0
        self.pitch_deg = -30.0
        fx, fy, fz = self.forward_vec()
        self.x = tx - fx * distance
        self.y = ty - fy * distance
        self.z = tz - fz * distance


@dataclass
class TerrainMesh3D:
    vertices: List[Tuple[float, float, float]] = field(default_factory=list)
    triangles: List[Tuple[int, int, int]] = field(default_factory=list)
    normals: List[Tuple[float, float, float]] = field(default_factory=list)


@dataclass
class PropInstance3D:
    obj_index: int
    obj: ScoMissionObject
    mesh_geom: BrfGeometry
    is_real_brf_mesh: bool = False
    collision_geom: Optional[BrfGeometry] = None
    severity: Optional[str] = None


@dataclass
class Scene3DSnapshot:
    """与 OpenGL 解耦的 3D 渲染快照，供 QOpenGLWidget 与无头单元测试共用"""
    terrain: TerrainMesh3D = field(default_factory=TerrainMesh3D)
    aimesh_vertices: List[Tuple[float, float, float]] = field(default_factory=list)
    aimesh_triangles: List[Tuple[int, int, int]] = field(default_factory=list)
    props: List[PropInstance3D] = field(default_factory=list)
    entry_points: List[Tuple[int, ScoMissionObject, Optional[str]]] = field(default_factory=list)
    scene_center: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    scene_radius: float = 50.0


def build_terrain_triangles(
    elevation: ScoGroundElevation,
    bounds: Optional[Tuple[float, float, float, float]] = None,
    max_grid: int = 48,
) -> TerrainMesh3D:
    """将 .sco 地形高度图编译为三角网格（超密网格自动降采样至 <= max_grid 保证实时帧率）。"""
    mesh = TerrainMesh3D()
    if not elevation.is_valid():
        return mesh

    if bounds is not None and bounds[2] > bounds[0] and bounds[3] > bounds[1]:
        min_x, min_y, max_x, max_y = bounds
    elif elevation.max_x > elevation.min_x and elevation.max_y > elevation.min_y:
        min_x, min_y, max_x, max_y = elevation.min_x, elevation.min_y, elevation.max_x, elevation.max_y
    else:
        min_x, min_y = 0.0, 0.0
        max_x = float(elevation.size_x - 1) * 2.0
        max_y = float(elevation.size_y - 1) * 2.0

    nx = min(elevation.size_x, max(2, max_grid))
    ny = min(elevation.size_y, max(2, max_grid))

    verts: List[Tuple[float, float, float]] = []
    for iy in range(ny):
        fy = iy / (ny - 1)
        wy = min_y + fy * (max_y - min_y)
        for ix in range(nx):
            fx = ix / (nx - 1)
            wx = min_x + fx * (max_x - min_x)
            wz = elevation.get_ground_z(wx, wy, bounds=(min_x, min_y, max_x, max_y))
            verts.append((wx, wy, wz if wz is not None else 0.0))

    tris: List[Tuple[int, int, int]] = []
    norms: List[Tuple[float, float, float]] = []
    for iy in range(ny - 1):
        for ix in range(nx - 1):
            i00 = iy * nx + ix
            i10 = i00 + 1
            i01 = (iy + 1) * nx + ix
            i11 = i01 + 1
            tris.append((i00, i10, i11))
            norms.append(compute_face_normal(verts[i00], verts[i10], verts[i11]))
            tris.append((i00, i11, i01))
            norms.append(compute_face_normal(verts[i00], verts[i11], verts[i01]))

    mesh.vertices = verts
    mesh.triangles = tris
    mesh.normals = norms
    return mesh


def build_scene_3d_snapshot(
    sco: ScoFile,
    scene_record: Optional[SceneRecord] = None,
    scene_props: Optional[Dict[str, ScenePropRecord]] = None,
    brf_meshes: Optional[Dict[str, BrfGeometry]] = None,
    brf_bodies: Optional[Dict[str, BrfGeometry]] = None,
    flagged_indices: Optional[Dict[int, str]] = None,
    terrain_code: Optional[str] = None,
    apply_base_terrain: bool = True,
) -> Scene3DSnapshot:
    """将 .sco、scenes.txt、scene_props.txt 与 BRF 几何汇总为可直接渲染的 3D 快照。"""
    snap = Scene3DSnapshot()
    bounds = scene_record.bounds if scene_record else None

    effective_elevation = sco.elevation
    if apply_base_terrain and terrain_code:
        try:
            tc_info = parse_terrain_code(terrain_code)
        except ValueError:
            tc_info = None
        if tc_info is not None and not tc_info.is_empty:
            base_grid = generate_base_terrain(tc_info)
            if base_grid.is_valid():
                if sco.elevation.is_valid():
                    composed = compose_terrain_elevation(
                        base_grid,
                        sco.elevation.heights,
                        sco.elevation.size_x,
                        sco.elevation.size_y,
                    )
                    effective_elevation = composed.to_ground_elevation(
                        bounds=bounds,
                        polygon_size=tc_info.polygon_size,
                    )
                else:
                    effective_elevation = base_grid.to_ground_elevation()

    snap.terrain = build_terrain_triangles(effective_elevation, bounds=bounds)

    # AI-Mesh 三角化
    snap.aimesh_vertices = list(sco.ai_mesh.vertices)
    for face in sco.ai_mesh.faces:
        if len(face) >= 3:
            for k in range(1, len(face) - 1):
                snap.aimesh_triangles.append((face[0], face[k], face[k + 1]))

    meshes_map = brf_meshes or {}
    bodies_map = brf_bodies or {}
    props_map = scene_props or {}
    flags_map = flagged_indices or {}
    fallback_box = make_unit_box_geometry()

    all_pts: List[Tuple[float, float, float]] = []

    for idx, obj in enumerate(sco.objects):
        all_pts.append(obj.origin)
        sev = flags_map.get(idx)
        if obj.meta_type == 1:
            snap.entry_points.append((idx, obj, sev))
            continue

        spr_key = obj.id_str if obj.id_str.startswith("spr_") else f"spr_{obj.id_str}"
        rec = props_map.get(spr_key) or props_map.get(obj.id_str)
        mesh_geom = fallback_box
        is_real = False
        coll_geom: Optional[BrfGeometry] = None

        if rec is not None:
            if rec.mesh_name in meshes_map:
                mesh_geom = meshes_map[rec.mesh_name]
                is_real = True
            if rec.collision_body in bodies_map:
                coll_geom = bodies_map[rec.collision_body]
        elif obj.id_str in meshes_map:
            mesh_geom = meshes_map[obj.id_str]
            is_real = True

        snap.props.append(
            PropInstance3D(
                obj_index=idx,
                obj=obj,
                mesh_geom=mesh_geom,
                is_real_brf_mesh=is_real,
                collision_geom=coll_geom,
                severity=sev,
            )
        )

    # 计算相机默认包围球
    if all_pts:
        cx = sum(p[0] for p in all_pts) / len(all_pts)
        cy = sum(p[1] for p in all_pts) / len(all_pts)
        cz = sum(p[2] for p in all_pts) / len(all_pts)
        snap.scene_center = (cx, cy, cz)
        max_r = max(math.dist((cx, cy, cz), p) for p in all_pts)
        snap.scene_radius = max(20.0, min(300.0, max_r))
    elif snap.terrain.vertices:
        vs = snap.terrain.vertices
        cx = sum(p[0] for p in vs) / len(vs)
        cy = sum(p[1] for p in vs) / len(vs)
        cz = sum(p[2] for p in vs) / len(vs)
        snap.scene_center = (cx, cy, cz)

    return snap


@dataclass
class ProjectedTriangle:
    """软件 3D 光栅器投影后的 2D 三角形（含深度与 RGBA 颜色，供画家算法排序绘制）"""
    p0: Tuple[float, float]
    p1: Tuple[float, float]
    p2: Tuple[float, float]
    depth: float
    rgba: Tuple[int, int, int, int]
    wire_rgba: Optional[Tuple[int, int, int, int]] = None


@dataclass
class ProjectedSegment:
    """软件 3D 光栅器投影后的 2D 线段（用于碰撞体线框、EP 竖标、XYZ 坐标轴）"""
    p0: Tuple[float, float]
    p1: Tuple[float, float]
    depth: float
    rgba: Tuple[int, int, int, int]
    width: float = 1.5


def _camera_axes(camera: OrbitFlyCamera) -> Tuple[Tuple[float, float, float], Tuple[float, float, float], Tuple[float, float, float]]:
    """返回相机标准正交基 (right, true_up, forward)。"""
    fx, fy, fz = camera.forward_vec()
    rx, ry, rz = camera.right_vec()
    # true_up = right x forward (确保 Z-Up 右手系下屏幕上方为 +up)
    ux = ry * fz - rz * fy
    uy = rz * fx - rx * fz
    uz = rx * fy - ry * fx
    ul = math.sqrt(ux * ux + uy * uy + uz * uz)
    if ul > 1e-8:
        ux, uy, uz = ux / ul, uy / ul, uz / ul
    else:
        ux, uy, uz = 0.0, 0.0, 1.0
    return (rx, ry, rz), (ux, uy, uz), (fx, fy, fz)


def project_point_perspective(
    camera: OrbitFlyCamera,
    pt: Tuple[float, float, float],
    width: int,
    height: int,
    fov_deg: float = 55.0,
    near: float = 0.3,
) -> Optional[Tuple[float, float, float]]:
    """
    将 Z-Up 世界坐标投影到 2D 屏幕坐标 (sx, sy, depth)。
    若点位于相机近裁剪面后方，返回 None。
    """
    if width <= 0 or height <= 0:
        return None
    (rx, ry, rz), (ux, uy, uz), (fx, fy, fz) = _camera_axes(camera)
    dx = pt[0] - camera.x
    dy = pt[1] - camera.y
    dz = pt[2] - camera.z

    cam_z = dx * fx + dy * fy + dz * fz
    if cam_z <= near:
        return None
    cam_x = dx * rx + dy * ry + dz * rz
    cam_y = dx * ux + dy * uy + dz * uz

    focal = (height * 0.5) / math.tan(math.radians(fov_deg * 0.5))
    sx = width * 0.5 + (cam_x / cam_z) * focal
    sy = height * 0.5 - (cam_y / cam_z) * focal
    return (sx, sy, cam_z)


def _lambert_rgba(
    normal: Tuple[float, float, float],
    base_rgb: Tuple[float, float, float],
    alpha: int = 255,
) -> Tuple[int, int, int, int]:
    lx, ly, lz = 0.45, 0.35, 0.82
    dot = abs(normal[0] * lx + normal[1] * ly + normal[2] * lz)
    factor = 0.38 + 0.62 * dot
    return (
        max(0, min(255, int(base_rgb[0] * factor * 255))),
        max(0, min(255, int(base_rgb[1] * factor * 255))),
        max(0, min(255, int(base_rgb[2] * factor * 255))),
        alpha,
    )


def build_software_render_list(
    snapshot: Scene3DSnapshot,
    camera: OrbitFlyCamera,
    width: int,
    height: int,
    selected_index: Optional[int] = None,
    show_terrain: bool = True,
    show_gray_models: bool = True,
    show_collision: bool = True,
    show_aimesh: bool = True,
    show_eps: bool = True,
    max_triangles: int = 2500,
) -> Tuple[List[ProjectedTriangle], List[ProjectedSegment]]:
    """
    零依赖纯 Python 3D 透视投影与画家算法渲染列表生成器。
    返回 (按 depth 降序排好序的 ProjectedTriangle 列表, ProjectedSegment 列表)。
    """
    tris_out: List[ProjectedTriangle] = []
    segs_out: List[ProjectedSegment] = []

    if width <= 0 or height <= 0:
        return tris_out, segs_out

    def _proj(pt: Tuple[float, float, float]) -> Optional[Tuple[float, float, float]]:
        return project_point_perspective(camera, pt, width, height)

    def _add_seg(a: Tuple[float, float, float], b: Tuple[float, float, float], rgba: Tuple[int, int, int, int], w: float = 1.5):
        pa, pb = _proj(a), _proj(b)
        if pa is not None and pb is not None:
            segs_out.append(ProjectedSegment((pa[0], pa[1]), (pb[0], pb[1]), (pa[2] + pb[2]) * 0.5, rgba, w))

    # 1. 世界原点 XYZ 坐标轴
    _add_seg((0.0, 0.0, 0.0), (10.0, 0.0, 0.0), (240, 70, 70, 220), 2.0)
    _add_seg((0.0, 0.0, 0.0), (0.0, 10.0, 0.0), (70, 235, 95, 220), 2.0)
    _add_seg((0.0, 0.0, 0.0), (0.0, 0.0, 10.0), (80, 145, 255, 220), 2.0)

    # 2. 地形三角面
    if show_terrain and snapshot.terrain.triangles:
        t_verts = snapshot.terrain.vertices
        t_tris = snapshot.terrain.triangles
        t_norms = snapshot.terrain.normals
        proj_t = [_proj(v) for v in t_verts]
        step = max(1, len(t_tris) // max(1, max_triangles // 2))
        for idx in range(0, len(t_tris), step):
            i0, i1, i2 = t_tris[idx]
            p0, p1, p2 = proj_t[i0], proj_t[i1], proj_t[i2]
            if p0 is None or p1 is None or p2 is None:
                continue
            depth = (p0[2] + p1[2] + p2[2]) / 3.0
            rgba = _lambert_rgba(t_norms[idx], (0.34, 0.46, 0.32), 255)
            tris_out.append(ProjectedTriangle((p0[0], p0[1]), (p1[0], p1[1]), (p2[0], p2[1]), depth, rgba))

    # 3. AI-Mesh 半透明青色网格
    if show_aimesh and snapshot.aimesh_vertices and snapshot.aimesh_triangles:
        proj_ai = [_proj((v[0], v[1], v[2] + 0.08)) for v in snapshot.aimesh_vertices]
        for i0, i1, i2 in snapshot.aimesh_triangles:
            if 0 <= i0 < len(proj_ai) and 0 <= i1 < len(proj_ai) and 0 <= i2 < len(proj_ai):
                p0, p1, p2 = proj_ai[i0], proj_ai[i1], proj_ai[i2]
                if p0 is None or p1 is None or p2 is None:
                    continue
                depth = (p0[2] + p1[2] + p2[2]) / 3.0
                tris_out.append(
                    ProjectedTriangle(
                        (p0[0], p0[1]),
                        (p1[0], p1[1]),
                        (p2[0], p2[1]),
                        depth,
                        (56, 189, 248, 75),
                        wire_rgba=(90, 215, 255, 190),
                    )
                )

    # 4. 场景物件 BRF 灰模 & 碰撞体线框
    remaining_budget = max(200, max_triangles - len(tris_out))
    for inst in snapshot.props:
        is_sel = inst.obj_index == selected_index
        if show_gray_models and remaining_budget > 0:
            if is_sel:
                base = (0.98, 0.80, 0.15)
            elif inst.severity == "ERROR":
                base = (0.92, 0.26, 0.26)
            elif inst.severity == "WARNING":
                base = (0.95, 0.62, 0.12)
            elif inst.is_real_brf_mesh:
                base = (0.76, 0.78, 0.82)
            else:
                base = (0.45, 0.55, 0.72)

            world_v = [transform_point(inst.obj, v) for v in inst.mesh_geom.vertices]
            proj_v = [_proj(v) for v in world_v]
            for i0, i1, i2 in inst.mesh_geom.triangles:
                if remaining_budget <= 0:
                    break
                p0, p1, p2 = proj_v[i0], proj_v[i1], proj_v[i2]
                if p0 is None or p1 is None or p2 is None:
                    continue
                norm = compute_face_normal(world_v[i0], world_v[i1], world_v[i2])
                rgba = _lambert_rgba(norm, base, 245)
                depth = (p0[2] + p1[2] + p2[2]) / 3.0
                wire = (255, 245, 150, 220) if is_sel else (20, 28, 40, 90)
                tris_out.append(ProjectedTriangle((p0[0], p0[1]), (p1[0], p1[1]), (p2[0], p2[1]), depth, rgba, wire_rgba=wire))
                remaining_budget -= 1

        if show_collision and inst.collision_geom is not None:
            world_c = [transform_point(inst.obj, v) for v in inst.collision_geom.vertices]
            for i0, i1, i2 in inst.collision_geom.triangles[:120]:
                _add_seg(world_c[i0], world_c[i1], (38, 240, 140, 210), 1.2)
                _add_seg(world_c[i1], world_c[i2], (38, 240, 140, 210), 1.2)
                _add_seg(world_c[i2], world_c[i0], (38, 240, 140, 210), 1.2)

        if is_sel:
            ox, oy, oz = inst.obj.origin
            _add_seg((ox, oy, oz), (ox + 3.0, oy, oz), (255, 60, 60, 255), 2.5)
            _add_seg((ox, oy, oz), (ox, oy + 3.0, oz), (60, 255, 80, 255), 2.5)
            _add_seg((ox, oy, oz), (ox, oy, oz + 3.0), (70, 160, 255, 255), 2.5)

    # 5. Entry Point 竖标
    if show_eps:
        for idx, obj, sev in snapshot.entry_points:
            if idx == selected_index:
                col = (255, 220, 40, 255)
            elif sev == "ERROR":
                col = (245, 65, 65, 255)
            elif sev == "WARNING":
                col = (250, 165, 38, 255)
            else:
                col = (46, 230, 102, 255)
            ox, oy, oz = obj.origin
            _add_seg((ox, oy, oz), (ox, oy, oz + 2.4), col, 3.0)

    # 画家算法：远到近排序
    tris_out.sort(key=lambda t: t.depth, reverse=True)
    segs_out.sort(key=lambda s: s.depth, reverse=True)
    return tris_out, segs_out
