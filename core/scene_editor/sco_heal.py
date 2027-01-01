"""Warband .sco 健康体检与安全修复（基于 ScoHeal / ScoAiIssue 逆向设计）。"""
import copy
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from core.scene_editor.sco_parser import (
    ScoAiMesh,
    ScoFile,
    load_sco_file,
    save_sco_keep_rest,
    serialize_ai_mesh_bytes,
)


@dataclass
class ScoObjectIssue:
    obj_index: int
    kind: str        # "nan_inf" | "zero_scale" | "bad_rotation"
    message: str


@dataclass
class ScoAiIssue:
    index: int
    kind: str        # "oob_vertex" | "degenerate_face" | "self_loop_edge" | "non_manifold_edge" | "orphan_vertex"
    message: str


@dataclass
class ScoHealthReport:
    object_issues: List[ScoObjectIssue] = field(default_factory=list)
    ai_issues: List[ScoAiIssue] = field(default_factory=list)
    total_objects: int = 0
    ai_vertex_count: int = 0
    ai_face_count: int = 0

    @property
    def total_issues(self) -> int:
        return len(self.object_issues) + len(self.ai_issues)

    @property
    def is_healthy(self) -> bool:
        return self.total_issues == 0

    def summary(self) -> str:
        if self.is_healthy:
            return (
                f"SCO 体检健康：物件 {self.total_objects} 个，"
                f"AI-Mesh {self.ai_vertex_count} 顶点 / {self.ai_face_count} 面，无异常。"
            )
        return (
            f"SCO 体检发现 {self.total_issues} 项异常："
            f"物件异常 {len(self.object_issues)} 项 / AI-Mesh 拓扑异常 {len(self.ai_issues)} 项。"
        )


@dataclass
class ScoHealReport:
    fixed_nan_objects: int = 0
    fixed_scale_objects: int = 0
    fixed_rotation_objects: int = 0
    removed_oob_faces: int = 0
    removed_degenerate_faces: int = 0
    removed_non_manifold_faces: int = 0
    removed_orphan_vertices: int = 0
    remaining_issues: int = 0

    @property
    def any_fixed(self) -> bool:
        return (
            self.fixed_nan_objects > 0
            or self.fixed_scale_objects > 0
            or self.fixed_rotation_objects > 0
            or self.removed_oob_faces > 0
            or self.removed_degenerate_faces > 0
            or self.removed_non_manifold_faces > 0
            or self.removed_orphan_vertices > 0
        )

    def summary(self) -> str:
        return (
            f"修复完成：NaN/Inf 物件={self.fixed_nan_objects}，零缩放={self.fixed_scale_objects}，"
            f"旋转正交化={self.fixed_rotation_objects}；AI-Mesh 清理越界面={self.removed_oob_faces}，"
            f"退化面={self.removed_degenerate_faces}，非流形多余面={self.removed_non_manifold_faces}，"
            f"孤立顶点={self.removed_orphan_vertices}；剩余异常={self.remaining_issues}。"
        )


def _is_finite_vec3(v: Tuple[float, float, float]) -> bool:
    return all(math.isfinite(c) for c in v)


def _vec_len(v: Tuple[float, float, float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _cross(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> Tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _dot(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _normalize(v: Tuple[float, float, float]) -> Optional[Tuple[float, float, float]]:
    l = _vec_len(v)
    if not math.isfinite(l) or l < 1e-6:
        return None
    return (v[0] / l, v[1] / l, v[2] / l)


def _is_orthonormal_basis(
    s: Tuple[float, float, float],
    f: Tuple[float, float, float],
    u: Tuple[float, float, float],
) -> bool:
    if not (_is_finite_vec3(s) and _is_finite_vec3(f) and _is_finite_vec3(u)):
        return False
    for v in (s, f, u):
        if abs(_vec_len(v) - 1.0) > 1e-2:
            return False
    if abs(_dot(s, f)) > 1e-2 or abs(_dot(s, u)) > 1e-2 or abs(_dot(f, u)) > 1e-2:
        return False
    det = _dot(_cross(s, f), u)
    return math.isfinite(det) and det > 0.5


def _orthonormalize_basis(
    s: Tuple[float, float, float],
    f: Tuple[float, float, float],
    u: Tuple[float, float, float],
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float], Tuple[float, float, float]]:
    if _is_finite_vec3(s) and _is_finite_vec3(f):
        ns = _normalize(s)
        if ns is not None:
            proj = _dot(f, ns)
            f_orth = (f[0] - proj * ns[0], f[1] - proj * ns[1], f[2] - proj * ns[2])
            nf = _normalize(f_orth)
            if nf is not None:
                nu = _normalize(_cross(ns, nf))
                if nu is not None:
                    return ns, nf, nu
    return (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)


def inspect_sco_health(sco: ScoFile) -> ScoHealthReport:
    """扫描 .sco 物件数值异常与 AI-Mesh 拓扑异常（对应 ScoHeal / ScoAiIssue）。"""
    report = ScoHealthReport(
        total_objects=len(sco.objects),
        ai_vertex_count=len(sco.ai_mesh.vertices),
        ai_face_count=len(sco.ai_mesh.faces),
    )

    for idx, obj in enumerate(sco.objects):
        label = f"#{idx} ({obj.type_name}:{obj.id_str or obj.sub_kind_no})"
        has_nan = not (
            _is_finite_vec3(obj.origin)
            and _is_finite_vec3(obj.rot_s)
            and _is_finite_vec3(obj.rot_f)
            and _is_finite_vec3(obj.rot_u)
            and _is_finite_vec3(obj.scale)
        )
        if has_nan:
            report.object_issues.append(
                ScoObjectIssue(idx, "nan_inf", f"物件 {label} 存在 NaN/Inf 数值")
            )
        if _is_finite_vec3(obj.scale) and any(abs(c) < 1e-4 for c in obj.scale):
            report.object_issues.append(
                ScoObjectIssue(idx, "zero_scale", f"物件 {label} 存在近零缩放: {obj.scale}")
            )
        if (
            _is_finite_vec3(obj.rot_s)
            and _is_finite_vec3(obj.rot_f)
            and _is_finite_vec3(obj.rot_u)
            and not _is_orthonormal_basis(obj.rot_s, obj.rot_f, obj.rot_u)
        ):
            report.object_issues.append(
                ScoObjectIssue(idx, "bad_rotation", f"物件 {label} 旋转基底非正交或退化")
            )

    verts = sco.ai_mesh.vertices
    faces = sco.ai_mesh.faces
    n_verts = len(verts)

    for vi, v in enumerate(verts):
        if not _is_finite_vec3(v):
            report.ai_issues.append(ScoAiIssue(vi, "oob_vertex", f"AI-Mesh 顶点 #{vi} 含 NaN/Inf"))

    used_verts: Set[int] = set()
    edge_counts: Dict[Tuple[int, int], int] = {}

    for fi, face in enumerate(faces):
        if any(vi < 0 or vi >= n_verts for vi in face):
            report.ai_issues.append(
                ScoAiIssue(fi, "oob_vertex", f"AI-Mesh 面 #{fi} 顶点越界: {face} (顶点数={n_verts})")
            )
            continue

        if face and any(face[k] == face[(k + 1) % len(face)] for k in range(len(face))):
            report.ai_issues.append(
                ScoAiIssue(fi, "self_loop_edge", f"AI-Mesh 面 #{fi} 存在自环边: {face}")
            )

        if len(face) < 3 or len(set(face)) < 3:
            report.ai_issues.append(
                ScoAiIssue(fi, "degenerate_face", f"AI-Mesh 面 #{fi} 为退化面: {face}")
            )
            continue

        for vi in face:
            used_verts.add(vi)
        for k in range(len(face)):
            a, b = face[k], face[(k + 1) % len(face)]
            if a == b:
                continue
            ekey = (a, b) if a < b else (b, a)
            edge_counts[ekey] = edge_counts.get(ekey, 0) + 1

    for ekey, cnt in edge_counts.items():
        if cnt > 2:
            report.ai_issues.append(
                ScoAiIssue(
                    ekey[0],
                    "non_manifold_edge",
                    f"AI-Mesh 边 ({ekey[0]}, {ekey[1]}) 为非流形边（被 {cnt} 个面共享）",
                )
            )

    if n_verts > 0:
        for vi in range(n_verts):
            if vi not in used_verts:
                report.ai_issues.append(
                    ScoAiIssue(vi, "orphan_vertex", f"AI-Mesh 孤立顶点 #{vi} 未被任何面引用")
                )

    return report


def heal_sco_document(sco: ScoFile) -> Tuple[ScoFile, ScoHealReport]:
    """深拷贝并安全修复 .sco 物件异常与 AI-Mesh 拓扑异常，返回 (healed_sco, ScoHealReport)。"""
    healed = copy.deepcopy(sco)
    rep = ScoHealReport()

    for obj in healed.objects:
        had_nan = False
        if not _is_finite_vec3(obj.origin):
            obj.origin = tuple(c if math.isfinite(c) else 0.0 for c in obj.origin)  # type: ignore[assignment]
            had_nan = True
        if not _is_finite_vec3(obj.scale):
            obj.scale = tuple(c if math.isfinite(c) else 1.0 for c in obj.scale)  # type: ignore[assignment]
            had_nan = True
        if not (_is_finite_vec3(obj.rot_s) and _is_finite_vec3(obj.rot_f) and _is_finite_vec3(obj.rot_u)):
            obj.rot_s, obj.rot_f, obj.rot_u = (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)
            had_nan = True
        if had_nan:
            rep.fixed_nan_objects += 1

        if any(abs(c) < 1e-4 for c in obj.scale):
            obj.scale = tuple(c if abs(c) >= 1e-4 else 1.0 for c in obj.scale)  # type: ignore[assignment]
            rep.fixed_scale_objects += 1

        if not _is_orthonormal_basis(obj.rot_s, obj.rot_f, obj.rot_u):
            obj.rot_s, obj.rot_f, obj.rot_u = _orthonormalize_basis(obj.rot_s, obj.rot_f, obj.rot_u)
            rep.fixed_rotation_objects += 1

    # AI-Mesh 修复
    verts = list(healed.ai_mesh.vertices)
    faces = list(healed.ai_mesh.faces)
    ai_changed = False

    for vi, v in enumerate(verts):
        if not _is_finite_vec3(v):
            verts[vi] = tuple(c if math.isfinite(c) else 0.0 for c in v)  # type: ignore[assignment]
            ai_changed = True

    n_verts = len(verts)
    valid_faces: List[List[int]] = []
    for face in faces:
        if any(vi < 0 or vi >= n_verts for vi in face):
            rep.removed_oob_faces += 1
            ai_changed = True
            continue
        dedup: List[int] = []
        for vi in face:
            if not dedup or dedup[-1] != vi:
                dedup.append(vi)
        if len(dedup) >= 2 and dedup[0] == dedup[-1]:
            dedup.pop()
        if len(dedup) != len(face):
            ai_changed = True
        if len(dedup) < 3 or len(set(dedup)) < 3:
            rep.removed_degenerate_faces += 1
            ai_changed = True
            continue
        valid_faces.append(dedup)

    # 非流形边修复：每条无向边最多保留前 2 个共享面，移除第 3+ 个冲突面
    edge_use: Dict[Tuple[int, int], int] = {}
    manifold_faces: List[List[int]] = []
    for face in valid_faces:
        f_edges = []
        for k in range(len(face)):
            a, b = face[k], face[(k + 1) % len(face)]
            f_edges.append((a, b) if a < b else (b, a))
        if any(edge_use.get(e, 0) >= 2 for e in f_edges):
            rep.removed_non_manifold_faces += 1
            ai_changed = True
            continue
        for e in f_edges:
            edge_use[e] = edge_use.get(e, 0) + 1
        manifold_faces.append(face)

    # 清理孤立顶点并重排面索引
    if n_verts > 0:
        used = {vi for f in manifold_faces for vi in f}
        if len(used) < n_verts:
            remap: Dict[int, int] = {}
            new_verts: List[Tuple[float, float, float]] = []
            for old_idx, v in enumerate(verts):
                if old_idx in used:
                    remap[old_idx] = len(new_verts)
                    new_verts.append(v)
            rep.removed_orphan_vertices = n_verts - len(new_verts)
            verts = new_verts
            manifold_faces = [[remap[vi] for vi in f] for f in manifold_faces]
            ai_changed = True

    if ai_changed:
        new_mesh = ScoAiMesh(vertices=verts, faces=manifold_faces)
        new_mesh.raw_bytes = serialize_ai_mesh_bytes(new_mesh) if (verts or manifold_faces) else b""
        healed.ai_mesh = new_mesh

    after_health = inspect_sco_health(healed)
    rep.remaining_issues = after_health.total_issues
    return healed, rep


def heal_sco_file(
    path: Path,
    *,
    dry_run: bool = True,
    backup_dir: Optional[Path] = None,
    original_mtime: Optional[float] = None,
) -> Tuple[ScoHealthReport, Optional[ScoHealReport], Optional[Path]]:
    """
    文件级 .sco 体检/修复封装：
    - dry_run=True：仅体检，返回 (health_report, None, None)；
    - dry_run=False：执行修复并原子写回 + 备份，返回 (before_health, heal_report, backup_path)。
    """
    path = Path(path)
    sco = load_sco_file(path)
    health = inspect_sco_health(sco)
    if dry_run:
        return health, None, None

    healed, heal_report = heal_sco_document(sco)
    bdir = Path(backup_dir) if backup_dir is not None else (path.parent / "backup")
    bak = save_sco_keep_rest(healed, path, backup_dir=bdir, original_mtime=original_mtime)
    return health, heal_report, bak
