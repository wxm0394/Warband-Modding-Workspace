import pytest
from core.map_geometry.subdivide import subdivide_mesh


def make_grid(n, step=2.0):
    verts = [(float(i * step), float(j * step), 1.0) for j in range(n + 1) for i in range(n + 1)]
    idx = lambda i, j: j * (n + 1) + i
    faces = []
    for j in range(n):
        for i in range(n):
            a, b, c, d = idx(i, j), idx(i + 1, j), idx(i + 1, j + 1), idx(i, j + 1)
            # Two triangles with counter-clockwise winding
            faces.append({'terrain': 3, 'v1': a, 'v2': b, 'v3': c})
            faces.append({'terrain': 0, 'v1': a, 'v2': c, 'v3': d})
    return verts, faces


def _find_t_junctions(verts, faces):
    all_edges = set()
    for f in faces:
        v1, v2, v3 = f['v1'], f['v2'], f['v3']
        all_edges.add((min(v1, v2), max(v1, v2)))
        all_edges.add((min(v2, v3), max(v2, v3)))
        all_edges.add((min(v3, v1), max(v3, v1)))

    t_junctions = []
    for u, v in all_edges:
        pu, pv = verts[u], verts[v]
        dx, dy = pv[0] - pu[0], pv[1] - pu[1]
        len_sq = dx * dx + dy * dy
        if len_sq < 1e-10:
            continue
        for w, pw in enumerate(verts):
            if w == u or w == v:
                continue
            dwx, dwy = pw[0] - pu[0], pw[1] - pu[1]
            cross = abs(dx * dwy - dy * dwx)
            if cross < 1e-5:  # collinear
                dot = dwx * dx + dwy * dy
                if 1e-5 < dot < len_sq - 1e-5:
                    t_junctions.append((w, (u, v)))
    return t_junctions


def _signed_area(p1, p2, p3):
    return 0.5 * ((p2[0] - p1[0]) * (p3[1] - p1[1]) - (p3[0] - p1[0]) * (p2[1] - p1[1]))


def test_global_subdivide():
    verts, faces = make_grid(4, step=2.0)
    old_f_len = len(faces)
    new_v, new_f, stats = subdivide_mesh(verts, faces, target_faces=None)
    assert len(new_f) == old_f_len * 4
    assert stats['red_splits'] == old_f_len
    assert stats['green_splits'] == 0
    assert len(_find_t_junctions(new_v, new_f)) == 0
    # All face areas positive and equal to 1/4 of original
    for f in new_f:
        sa = _signed_area(new_v[f['v1']], new_v[f['v2']], new_v[f['v3']])
        assert sa > 0.45


def test_local_subdivide_single_face_zero_t_junctions():
    verts, faces = make_grid(6, step=2.0)
    # Target face in the middle
    target = {len(faces) // 2}
    new_v, new_f, stats = subdivide_mesh(verts, faces, target_faces=target)
    assert stats['red_splits'] >= 1
    assert len(_find_t_junctions(new_v, new_f)) == 0
    for f in new_f:
        sa = _signed_area(new_v[f['v1']], new_v[f['v2']], new_v[f['v3']])
        assert sa > 0


def test_local_subdivide_cluster_conforming():
    verts, faces = make_grid(8, step=2.0)
    # Target a cluster of 4 adjacent faces
    target = {20, 21, 28, 29}
    new_v, new_f, stats = subdivide_mesh(verts, faces, target_faces=target)
    assert stats['red_splits'] >= 4
    assert len(_find_t_junctions(new_v, new_f)) == 0
    for f in new_f:
        sa = _signed_area(new_v[f['v1']], new_v[f['v2']], new_v[f['v3']])
        assert sa > 0


def test_min_edge_len_protection():
    verts, faces = make_grid(2, step=0.4)  # Edge lengths ~0.4 and ~0.56
    # With min_edge_len = 1.0, should skip subdivision
    new_v, new_f, stats = subdivide_mesh(verts, faces, target_faces={0}, min_edge_len=1.0)
    assert stats['split_faces'] == 0
    assert len(new_f) == len(faces)


def test_multi_pass_subdivision_stability():
    curr_v, curr_f = make_grid(6, step=4.0)
    for _ in range(3):
        targets = {len(curr_f) // 2}
        curr_v, curr_f, stats = subdivide_mesh(curr_v, curr_f, target_faces=targets, min_edge_len=0.2)
        assert len(_find_t_junctions(curr_v, curr_f)) == 0
        for f in curr_f:
            sa = _signed_area(curr_v[f['v1']], curr_v[f['v2']], curr_v[f['v3']])
            assert sa > 0


def test_map_editor_subdivide_and_undo_redo():
    from PyQt5.QtWidgets import QApplication
    from PyQt5.QtCore import QPointF
    import sys
    from apps.map_editor.map_editor import MapEditor

    app = QApplication.instance() or QApplication(sys.argv)
    editor = MapEditor()
    verts, faces = make_grid(4, step=4.0)
    editor.vertices = verts
    editor.faces = faces
    editor._rebuild_mesh_structures()
    editor.build_map_images()

    initial_face_count = len(faces)
    initial_vert_count = len(verts)

    # 1. Test local subdivide brush
    editor.active_tool = "subdivide_brush"
    editor.spin_brush.setValue(2)
    # Center pos
    center_pt = editor.game_to_pixel_pt(8.0, 8.0)
    editor.apply_subdivide_brush(center_pt)

    assert len(editor.faces) > initial_face_count
    assert len(editor.vertices) > initial_vert_count
    assert len(editor.undo_stack) == 1

    # 2. Test Undo
    editor.undo()
    assert len(editor.faces) == initial_face_count
    assert len(editor.vertices) == initial_vert_count
    assert len(editor.redo_stack) == 1

    # 3. Test Redo
    editor.redo()
    assert len(editor.faces) > initial_face_count
    assert len(editor.vertices) > initial_vert_count

    # 4. Test Global Subdivide
    ok = editor.apply_mesh_subdivision(target_faces=None, desc="全局细分", min_edge_len=0.0)
    assert ok is True
    assert len(editor.undo_stack) == 2

    # Undo global
    editor.undo()
    # Undo local
    editor.undo()
    assert len(editor.faces) == initial_face_count

    # 5. Redo both and test save_all roundtrip
    editor.redo() # redo local
    editor.redo() # redo global
    import tempfile, os
    from PyQt5.QtWidgets import QMessageBox
    monkey_info = QMessageBox.information
    QMessageBox.information = lambda *a, **kw: None
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False) as tf:
        tmp_path = tf.name
        # write dummy original map
        tf.write(f"1\n0.0 0.0 0.0\n1\n0 0 3 0 0 0\n")
        
    try:
        editor.map_filepath = tmp_path
        editor.save_all()
        # Reload to verify parser compatibility
        editor2 = MapEditor()
        editor2.load_maptxt(tmp_path)
        assert len(editor2.vertices) == len(editor.vertices)
        assert len(editor2.faces) == len(editor.faces)
    finally:
        QMessageBox.information = monkey_info
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
