import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from core.scene_editor.sco_parser import ScoFile, ScoGroundElevation, ScoMissionObject
from core.scene_editor.brf_indexer import ScenePropRecord, SceneRecord
from core.scene_editor.brf_geometry import BrfGeometry, make_unit_box_geometry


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
) -> Scene3DSnapshot:
    """将 .sco、scenes.txt、scene_props.txt 与 BRF 几何汇总为可直接渲染的 3D 快照。"""
    snap = Scene3DSnapshot()
    bounds = scene_record.bounds if scene_record else None
    snap.terrain = build_terrain_triangles(sco.elevation, bounds=bounds)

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
