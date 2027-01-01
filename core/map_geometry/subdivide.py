"""
core/map_geometry/subdivide.py
--------------------------------
战团地图网格细分算法 (Mesh Subdivision Engine)

支持：
1. 全局 1-拆-4 细分 (Global 1-to-4 Red Refinement)
2. 局部自适应细分笔刷 (Local Adaptive Red-Green Refinement)
   - 彻底杜绝悬挂顶点 (T-junctions / Hanging Nodes)
   - 保证几何严格共形 (Conforming Delaunay/Triangle Mesh)
   - 保证全部子三角形绕序一致 (Preserve Winding & Normal Direction)
   - 包含最小边长保护 (防止过度细分导致几何退化或卡死)
"""

from typing import List, Tuple, Dict, Any, Set, Optional, Union
import math


def _norm_edge(u: int, v: int) -> Tuple[int, int]:
    return (u, v) if u < v else (v, u)


def _edge_length_sq(p1: Tuple[float, float, float], p2: Tuple[float, float, float]) -> float:
    dx = p1[0] - p2[0]
    dy = p1[1] - p2[1]
    dz = p1[2] - p2[2]
    return dx * dx + dy * dy + dz * dz


def subdivide_mesh(
    vertices: List[Tuple[float, float, float]],
    faces: List[Union[Dict[str, Any], Tuple[int, int, int, int]]],
    target_faces: Optional[Union[Set[int], List[int]]] = None,
    min_edge_len: float = 0.5,
) -> Tuple[List[Tuple[float, float, float]], List[Any], Dict[str, Any]]:
    """
    对给定的三角网格执行细分。

    :param vertices: 顶点坐标列表 [(x, y, z), ...]
    :param faces: 面片列表，支持 dict 格式 {'terrain': t, 'v1': a, 'v2': b, 'v3': c, ...} 或 tuple (t, a, b, c)
    :param target_faces: 待细分的目标面索引集合。若为 None 则执行全局 1-拆-4 细分。
    :param min_edge_len: 最小边长限制。若三角形的最长边小于该阈值，则跳过细分，防止笔刷连续涂抹时爆炸。
    :return: (new_vertices, new_faces, stats)
    """
    if not vertices or not faces:
        return list(vertices), list(faces), {"split_faces": 0, "new_verts": 0, "new_faces": 0}

    is_dict = isinstance(faces[0], dict)
    num_faces = len(faces)
    min_len_sq = min_edge_len * min_edge_len

    # 1. 提取所有面片的顶点索引及边的映射
    face_v = []
    face_edges = []
    edge_to_faces: Dict[Tuple[int, int], List[int]] = {}

    for i, f in enumerate(faces):
        if is_dict:
            v1, v2, v3 = f['v1'], f['v2'], f['v3']
            t = f.get('terrain', 0)
        else:
            t, v1, v2, v3 = f[0], f[1], f[2], f[3]
        face_v.append((t, v1, v2, v3))
        
        e12 = _norm_edge(v1, v2)
        e23 = _norm_edge(v2, v3)
        e31 = _norm_edge(v3, v1)
        es = (e12, e23, e31)
        face_edges.append(es)
        for e in es:
            edge_to_faces.setdefault(e, []).append(i)

    # 2. 确定初始标记边 (Marked Edges)
    marked_edges: Set[Tuple[int, int]] = set()
    active_faces: Set[int] = set()

    def mark_edge(e: Tuple[int, int]):
        if e not in marked_edges:
            marked_edges.add(e)
            for fi in edge_to_faces.get(e, ()):
                active_faces.add(fi)

    if target_faces is None:
        # 全局细分：标记所有边
        for es in face_edges:
            for e in es:
                marked_edges.add(e)
    else:
        target_set = set(target_faces)
        for fi in target_set:
            if 0 <= fi < num_faces:
                t, v1, v2, v3 = face_v[fi]
                p1, p2, p3 = vertices[v1], vertices[v2], vertices[v3]
                # 检查最大边长是否满足阈值
                max_d_sq = max(_edge_length_sq(p1, p2), _edge_length_sq(p2, p3), _edge_length_sq(p3, p1))
                if max_d_sq >= min_len_sq:
                    for e in face_edges[fi]:
                        mark_edge(e)

        # 3. 红绿自适应传递 (Red-Green Refinement Propagation)
        # 只要任意面片有 2 条边被标记，必须将第 3 条边也标记（升级为红细分），以消除悬挂 T-Junction 点
        while active_faces:
            fi = active_faces.pop()
            es = face_edges[fi]
            cnt = (1 if es[0] in marked_edges else 0) + (1 if es[1] in marked_edges else 0) + (1 if es[2] in marked_edges else 0)
            if cnt == 2:
                for e in es:
                    if e not in marked_edges:
                        mark_edge(e)

    if not marked_edges:
        return list(vertices), list(faces), {"split_faces": 0, "new_verts": 0, "new_faces": 0}

    # 4. 计算所有被标记边的中点坐标
    new_vertices = list(vertices)
    edge_midpoints: Dict[Tuple[int, int], int] = {}

    for u, v in marked_edges:
        pu = vertices[u]
        pv = vertices[v]
        pmid = (
            (pu[0] + pv[0]) * 0.5,
            (pu[1] + pv[1]) * 0.5,
            (pu[2] + pv[2]) * 0.5,
        )
        mid_idx = len(new_vertices)
        new_vertices.append(pmid)
        edge_midpoints[(u, v)] = mid_idx

    # 5. 构建新面片列表
    new_faces = []
    red_count = 0
    green_count = 0

    def make_face(t: int, va: int, vb: int, vc: int):
        if is_dict:
            p1, p2, p3 = new_vertices[va], new_vertices[vb], new_vertices[vc]
            cx = (p1[0] + p2[0] + p3[0]) / 3.0
            cy = (p1[1] + p2[1] + p3[1]) / 3.0
            return {
                'terrain': t,
                'v1': va,
                'v2': vb,
                'v3': vc,
                'orig_parts': [str(t), '0', '3', str(va), str(vb), str(vc)],
                'cx': cx,
                'cy': cy,
            }
        else:
            return (t, va, vb, vc)

    for fi in range(num_faces):
        t, v1, v2, v3 = face_v[fi]
        e12 = _norm_edge(v1, v2)
        e23 = _norm_edge(v2, v3)
        e31 = _norm_edge(v3, v1)
        m12 = edge_midpoints.get(e12)
        m23 = edge_midpoints.get(e23)
        m31 = edge_midpoints.get(e31)
        cnt = (1 if m12 is not None else 0) + (1 if m23 is not None else 0) + (1 if m31 is not None else 0)

        if cnt == 3:
            # 红细分：1 拆 4
            red_count += 1
            new_faces.append(make_face(t, v1, m12, m31))
            new_faces.append(make_face(t, v2, m23, m12))
            new_faces.append(make_face(t, v3, m31, m23))
            new_faces.append(make_face(t, m12, m23, m31))
        elif cnt == 1:
            # 绿细分：对角对分 (1 拆 2)
            green_count += 1
            if m12 is not None:
                new_faces.append(make_face(t, v1, m12, v3))
                new_faces.append(make_face(t, m12, v2, v3))
            elif m23 is not None:
                new_faces.append(make_face(t, v2, m23, v1))
                new_faces.append(make_face(t, m23, v3, v1))
            elif m31 is not None:
                new_faces.append(make_face(t, v3, m31, v2))
                new_faces.append(make_face(t, m31, v1, v2))
        else:
            # 未标记：保持原面
            new_faces.append(faces[fi])

    stats = {
        "split_faces": red_count + green_count,
        "red_splits": red_count,
        "green_splits": green_count,
        "new_verts": len(new_vertices) - len(vertices),
        "total_verts": len(new_vertices),
        "total_faces": len(new_faces),
    }

    return new_vertices, new_faces, stats
