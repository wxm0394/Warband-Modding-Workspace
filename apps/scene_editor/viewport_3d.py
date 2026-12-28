from typing import Optional
from PyQt5.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from PyQt5.QtCore import Qt, QPointF
from PyQt5.QtGui import QBrush, QColor, QPainter, QPen, QPolygonF

from core.scene_editor.sco_parser import ScoMissionObject
from core.scene_editor.scene_3d_data import (
    OrbitFlyCamera,
    Scene3DSnapshot,
    build_software_render_list,
    compute_face_normal,
    transform_point,
)

try:
    from PyQt5.QtWidgets import QOpenGLWidget
    from OpenGL import GL, GLU
    HAS_OPENGL = True
    _OPENGL_IMPORT_ERROR = ""
except Exception as _exc:
    QOpenGLWidget = None  # type: ignore
    GL = None  # type: ignore
    GLU = None  # type: ignore
    HAS_OPENGL = False
    _OPENGL_IMPORT_ERROR = str(_exc)


class _SceneSoftwareCanvas(QWidget):
    """
    零外部依赖纯 PyQt5 QPainter 3D 软光栅视口。
    免装 PyOpenGL 也能直接渲染交互式 3D 地形、BRF 灰模、碰撞体线框、AI-Mesh 与 EP，
    支持 WASD/QE 漫游、右键拖拽旋转与滚轮推进。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(320, 240)
        self.camera = OrbitFlyCamera()
        self.snapshot: Optional[Scene3DSnapshot] = None
        self.selected_index: Optional[int] = None

        self.show_terrain = True
        self.show_gray_models = True
        self.show_collision = True
        self.show_aimesh = True
        self.show_eps = True

        self._last_mouse_pos = None

    def set_snapshot(self, snapshot: Optional[Scene3DSnapshot], reset_cam: bool = False):
        self.snapshot = snapshot
        if snapshot is not None and reset_cam:
            cx, cy, cz = snapshot.scene_center
            self.camera.focus_on(cx, cy, cz, distance=max(25.0, snapshot.scene_radius * 0.9))
        self.update()

    def focus_on_object(self, obj: ScoMissionObject):
        self.camera.focus_on(obj.x, obj.y, obj.z, distance=14.0)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()
        painter.fillRect(0, 0, w, h, QColor(20, 28, 41))

        if self.snapshot is None:
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(self.rect(), Qt.AlignCenter, "未载入场景 (.sco)")
            return

        tris, segs = build_software_render_list(
            self.snapshot,
            self.camera,
            w,
            h,
            selected_index=self.selected_index,
            show_terrain=self.show_terrain,
            show_gray_models=self.show_gray_models,
            show_collision=self.show_collision,
            show_aimesh=self.show_aimesh,
            show_eps=self.show_eps,
        )

        for tri in tris:
            r, g, b, a = tri.rgba
            painter.setBrush(QBrush(QColor(r, g, b, a)))
            if tri.wire_rgba is not None:
                wr, wg, wb, wa = tri.wire_rgba
                painter.setPen(QPen(QColor(wr, wg, wb, wa), 0.9))
            else:
                painter.setPen(Qt.NoPen)
            poly = QPolygonF([QPointF(*tri.p0), QPointF(*tri.p1), QPointF(*tri.p2)])
            painter.drawPolygon(poly)

        for seg in segs:
            r, g, b, a = seg.rgba
            painter.setPen(QPen(QColor(r, g, b, a), seg.width))
            painter.drawLine(QPointF(*seg.p0), QPointF(*seg.p1))

        # 左上角实时统计水印
        real_meshes = sum(1 for p in self.snapshot.props if p.is_real_brf_mesh)
        with_coll = sum(1 for p in self.snapshot.props if p.collision_geom is not None)
        painter.setPen(QColor("#cbd5e1"))
        painter.drawText(
            12,
            20,
            f"纯 PyQt5 3D 软渲染 | 面数: {len(tris)} | 灰模命中: {real_meshes}/{len(self.snapshot.props)} | 碰撞体: {with_coll} | 相机: ({self.camera.x:.1f}, {self.camera.y:.1f}, {self.camera.z:.1f})",
        )

    def mousePressEvent(self, event):
        self.setFocus()
        if event.button() in (Qt.RightButton, Qt.MiddleButton, Qt.LeftButton):
            self._last_mouse_pos = event.pos()

    def mouseMoveEvent(self, event):
        if self._last_mouse_pos is None:
            return
        dx = event.x() - self._last_mouse_pos.x()
        dy = event.y() - self._last_mouse_pos.y()
        self._last_mouse_pos = event.pos()
        if event.buttons() & (Qt.RightButton | Qt.LeftButton):
            self.camera.rotate(-dx * 0.35, -dy * 0.35)
            self.update()

    def wheelEvent(self, event):
        step = 3.0 if event.angleDelta().y() > 0 else -3.0
        self.camera.move(forward=step)
        self.update()

    def keyPressEvent(self, event):
        speed = 4.0 if (event.modifiers() & Qt.ShiftModifier) else 1.5
        key = event.key()
        if key == Qt.Key_W:
            self.camera.move(forward=speed)
        elif key == Qt.Key_S:
            self.camera.move(forward=-speed)
        elif key == Qt.Key_A:
            self.camera.move(right=-speed)
        elif key == Qt.Key_D:
            self.camera.move(right=speed)
        elif key == Qt.Key_E:
            self.camera.move(up=speed)
        elif key == Qt.Key_Q:
            self.camera.move(up=-speed)
        else:
            super().keyPressEvent(event)
            return
        self.update()


if HAS_OPENGL and QOpenGLWidget is not None:

    class _SceneGLCanvas(QOpenGLWidget):
        """基于 OpenGL 2.1 兼容模式的硬件加速 3D 视口"""

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setFocusPolicy(Qt.StrongFocus)
            self.camera = OrbitFlyCamera()
            self.snapshot: Optional[Scene3DSnapshot] = None
            self.selected_index: Optional[int] = None

            self.show_terrain = True
            self.show_gray_models = True
            self.show_collision = True
            self.show_aimesh = True
            self.show_eps = True

            self._last_mouse_pos = None

        def set_snapshot(self, snapshot: Optional[Scene3DSnapshot], reset_cam: bool = False):
            self.snapshot = snapshot
            if snapshot is not None and reset_cam:
                cx, cy, cz = snapshot.scene_center
                self.camera.focus_on(cx, cy, cz, distance=max(25.0, snapshot.scene_radius * 0.9))
            self.update()

        def focus_on_object(self, obj: ScoMissionObject):
            self.camera.focus_on(obj.x, obj.y, obj.z, distance=14.0)
            self.update()

        def initializeGL(self):
            GL.glClearColor(0.08, 0.11, 0.16, 1.0)
            GL.glEnable(GL.GL_DEPTH_TEST)
            GL.glEnable(GL.GL_BLEND)
            GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)

        def resizeGL(self, w: int, h: int):
            h = max(1, h)
            GL.glViewport(0, 0, w, h)
            GL.glMatrixMode(GL.GL_PROJECTION)
            GL.glLoadIdentity()
            GLU.gluPerspective(55.0, float(w) / float(h), 0.3, 2500.0)
            GL.glMatrixMode(GL.GL_MODELVIEW)

        def paintGL(self):
            GL.glClear(GL.GL_COLOR_BUFFER_BIT | GL.GL_DEPTH_BUFFER_BIT)
            GL.glLoadIdentity()

            tx, ty, tz = self.camera.view_target(10.0)
            GLU.gluLookAt(
                self.camera.x, self.camera.y, self.camera.z,
                tx, ty, tz,
                0.0, 0.0, 1.0,
            )

            self._draw_world_axes()
            if not self.snapshot:
                return

            if self.show_terrain:
                self._draw_terrain()
            if self.show_gray_models:
                self._draw_props_gray()
            if self.show_collision:
                self._draw_props_collision()
            if self.show_aimesh:
                self._draw_aimesh()
            if self.show_eps:
                self._draw_entry_points()

        def _shade(self, normal, base_rgb):
            lx, ly, lz = 0.45, 0.35, 0.82
            dot = max(0.0, normal[0] * lx + normal[1] * ly + normal[2] * lz)
            factor = 0.38 + 0.62 * dot
            return (base_rgb[0] * factor, base_rgb[1] * factor, base_rgb[2] * factor)

        def _draw_world_axes(self):
            GL.glLineWidth(2.0)
            GL.glBegin(GL.GL_LINES)
            GL.glColor3f(0.95, 0.25, 0.25)
            GL.glVertex3f(0, 0, 0)
            GL.glVertex3f(10, 0, 0)
            GL.glColor3f(0.25, 0.95, 0.35)
            GL.glVertex3f(0, 0, 0)
            GL.glVertex3f(0, 10, 0)
            GL.glColor3f(0.30, 0.55, 1.0)
            GL.glVertex3f(0, 0, 0)
            GL.glVertex3f(0, 0, 10)
            GL.glEnd()

        def _draw_terrain(self):
            terr = self.snapshot.terrain
            if not terr.triangles:
                return
            GL.glBegin(GL.GL_TRIANGLES)
            for (i0, i1, i2), norm in zip(terr.triangles, terr.normals):
                r, g, b = self._shade(norm, (0.34, 0.46, 0.32))
                GL.glColor3f(r, g, b)
                GL.glVertex3f(*terr.vertices[i0])
                GL.glVertex3f(*terr.vertices[i1])
                GL.glVertex3f(*terr.vertices[i2])
            GL.glEnd()

        def _draw_props_gray(self):
            for inst in self.snapshot.props:
                is_sel = inst.obj_index == self.selected_index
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
                GL.glBegin(GL.GL_TRIANGLES)
                for i0, i1, i2 in inst.mesh_geom.triangles:
                    v0, v1, v2 = world_v[i0], world_v[i1], world_v[i2]
                    norm = compute_face_normal(v0, v1, v2)
                    r, g, b = self._shade(norm, base)
                    GL.glColor3f(r, g, b)
                    GL.glVertex3f(*v0)
                    GL.glVertex3f(*v1)
                    GL.glVertex3f(*v2)
                GL.glEnd()

                if is_sel:
                    ox, oy, oz = inst.obj.origin
                    GL.glLineWidth(2.5)
                    GL.glBegin(GL.GL_LINES)
                    GL.glColor3f(1.0, 0.2, 0.2)
                    GL.glVertex3f(ox, oy, oz)
                    GL.glVertex3f(ox + 3.0, oy, oz)
                    GL.glColor3f(0.2, 1.0, 0.2)
                    GL.glVertex3f(ox, oy, oz)
                    GL.glVertex3f(ox, oy + 3.0, oz)
                    GL.glColor3f(0.2, 0.6, 1.0)
                    GL.glVertex3f(ox, oy, oz)
                    GL.glVertex3f(ox, oy, oz + 3.0)
                    GL.glEnd()

        def _draw_props_collision(self):
            GL.glPolygonMode(GL.GL_FRONT_AND_BACK, GL.GL_LINE)
            GL.glLineWidth(1.2)
            GL.glColor4f(0.15, 0.95, 0.55, 0.85)
            for inst in self.snapshot.props:
                if inst.collision_geom is None:
                    continue
                world_v = [transform_point(inst.obj, v) for v in inst.collision_geom.vertices]
                GL.glBegin(GL.GL_TRIANGLES)
                for i0, i1, i2 in inst.collision_geom.triangles:
                    GL.glVertex3f(*world_v[i0])
                    GL.glVertex3f(*world_v[i1])
                    GL.glVertex3f(*world_v[i2])
                GL.glEnd()
            GL.glPolygonMode(GL.GL_FRONT_AND_BACK, GL.GL_FILL)

        def _draw_aimesh(self):
            verts = self.snapshot.aimesh_vertices
            tris = self.snapshot.aimesh_triangles
            if not verts or not tris:
                return
            GL.glColor4f(0.22, 0.74, 0.97, 0.32)
            GL.glBegin(GL.GL_TRIANGLES)
            for i0, i1, i2 in tris:
                if 0 <= i0 < len(verts) and 0 <= i1 < len(verts) and 0 <= i2 < len(verts):
                    v0, v1, v2 = verts[i0], verts[i1], verts[i2]
                    GL.glVertex3f(v0[0], v0[1], v0[2] + 0.08)
                    GL.glVertex3f(v1[0], v1[1], v1[2] + 0.08)
                    GL.glVertex3f(v2[0], v2[1], v2[2] + 0.08)
            GL.glEnd()

            GL.glPolygonMode(GL.GL_FRONT_AND_BACK, GL.GL_LINE)
            GL.glLineWidth(1.0)
            GL.glColor4f(0.35, 0.85, 1.0, 0.85)
            GL.glBegin(GL.GL_TRIANGLES)
            for i0, i1, i2 in tris:
                if 0 <= i0 < len(verts) and 0 <= i1 < len(verts) and 0 <= i2 < len(verts):
                    v0, v1, v2 = verts[i0], verts[i1], verts[i2]
                    GL.glVertex3f(v0[0], v0[1], v0[2] + 0.10)
                    GL.glVertex3f(v1[0], v1[1], v1[2] + 0.10)
                    GL.glVertex3f(v2[0], v2[1], v2[2] + 0.10)
            GL.glEnd()
            GL.glPolygonMode(GL.GL_FRONT_AND_BACK, GL.GL_FILL)

        def _draw_entry_points(self):
            GL.glLineWidth(3.0)
            GL.glBegin(GL.GL_LINES)
            for idx, obj, sev in self.snapshot.entry_points:
                if idx == self.selected_index:
                    GL.glColor3f(1.0, 0.85, 0.15)
                elif sev == "ERROR":
                    GL.glColor3f(0.95, 0.25, 0.25)
                elif sev == "WARNING":
                    GL.glColor3f(0.98, 0.65, 0.15)
                else:
                    GL.glColor3f(0.18, 0.90, 0.40)
                ox, oy, oz = obj.origin
                GL.glVertex3f(ox, oy, oz)
                GL.glVertex3f(ox, oy, oz + 2.4)
            GL.glEnd()

        def mousePressEvent(self, event):
            self.setFocus()
            if event.button() in (Qt.RightButton, Qt.MiddleButton, Qt.LeftButton):
                self._last_mouse_pos = event.pos()

        def mouseMoveEvent(self, event):
            if self._last_mouse_pos is None:
                return
            dx = event.x() - self._last_mouse_pos.x()
            dy = event.y() - self._last_mouse_pos.y()
            self._last_mouse_pos = event.pos()
            if event.buttons() & (Qt.RightButton | Qt.LeftButton):
                self.camera.rotate(-dx * 0.35, -dy * 0.35)
                self.update()

        def wheelEvent(self, event):
            step = 3.0 if event.angleDelta().y() > 0 else -3.0
            self.camera.move(forward=step)
            self.update()

        def keyPressEvent(self, event):
            speed = 4.0 if (event.modifiers() & Qt.ShiftModifier) else 1.5
            key = event.key()
            if key == Qt.Key_W:
                self.camera.move(forward=speed)
            elif key == Qt.Key_S:
                self.camera.move(forward=-speed)
            elif key == Qt.Key_A:
                self.camera.move(right=-speed)
            elif key == Qt.Key_D:
                self.camera.move(right=speed)
            elif key == Qt.Key_E:
                self.camera.move(up=speed)
            elif key == Qt.Key_Q:
                self.camera.move(up=-speed)
            else:
                super().keyPressEvent(event)
                return
            self.update()


class Scene3DViewport(QWidget):
    """统一 3D 视口容器：有 PyOpenGL 时走 GPU 硬件加速，无 PyOpenGL 时无缝使用纯 PyQt5 零依赖 3D 软渲染。"""

    def __init__(self, use_opengl: bool = True, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)

        bar = QHBoxLayout()
        self.cb_terrain = QCheckBox("地形")
        self.cb_terrain.setChecked(True)
        self.cb_gray = QCheckBox("BRF 灰模")
        self.cb_gray.setChecked(True)
        self.cb_coll = QCheckBox("碰撞体 bo_*")
        self.cb_coll.setChecked(True)
        self.cb_ai = QCheckBox("AI-Mesh")
        self.cb_ai.setChecked(True)
        self.cb_ep = QCheckBox("出生点 EP")
        self.cb_ep.setChecked(True)

        for cb in (self.cb_terrain, self.cb_gray, self.cb_coll, self.cb_ai, self.cb_ep):
            cb.stateChanged.connect(self._sync_layer_toggles)
            bar.addWidget(cb)

        bar.addStretch()

        self.backend_name = "GPU OpenGL"
        if use_opengl and HAS_OPENGL and QOpenGLWidget is not None:
            try:
                self.gl_canvas = _SceneGLCanvas(self)
            except Exception:
                self.gl_canvas = _SceneSoftwareCanvas(self)
                self.backend_name = "纯 PyQt5 零依赖 3D 软渲染"
        else:
            self.gl_canvas = _SceneSoftwareCanvas(self)
            self.backend_name = "纯 PyQt5 零依赖 3D 软渲染"

        self.lbl_hint = QLabel(f"[{self.backend_name}] WASD/QE 漫游 | 拖拽旋转 | 滚轮推进")
        self.lbl_hint.setStyleSheet("color: #64748b; font-size: 11px;")
        bar.addWidget(self.lbl_hint)

        btn_reset = QPushButton("🎯 重置视角")
        btn_reset.clicked.connect(self._reset_camera)
        bar.addWidget(btn_reset)
        lay.addLayout(bar)

        lay.addWidget(self.gl_canvas, 1)

    def _sync_layer_toggles(self):
        self.gl_canvas.show_terrain = self.cb_terrain.isChecked()
        self.gl_canvas.show_gray_models = self.cb_gray.isChecked()
        self.gl_canvas.show_collision = self.cb_coll.isChecked()
        self.gl_canvas.show_aimesh = self.cb_ai.isChecked()
        self.gl_canvas.show_eps = self.cb_ep.isChecked()
        self.gl_canvas.update()

    def _reset_camera(self):
        if self.gl_canvas.snapshot is not None:
            self.gl_canvas.set_snapshot(self.gl_canvas.snapshot, reset_cam=True)

    def set_snapshot(self, snapshot: Optional[Scene3DSnapshot]):
        first_load = self.gl_canvas.snapshot is None
        self.gl_canvas.set_snapshot(snapshot, reset_cam=first_load)

    def set_selected_index(self, obj_index: Optional[int]):
        self.gl_canvas.selected_index = obj_index
        self.gl_canvas.update()

    def focus_on_object(self, obj: ScoMissionObject):
        self.gl_canvas.focus_on_object(obj)


def create_scene_3d_viewport(parent=None) -> Scene3DViewport:
    """工厂函数：始终返回可交互 3D 视口（有 PyOpenGL 用 GPU，无 PyOpenGL 用纯 PyQt5 软光栅）。"""
    return Scene3DViewport(use_opengl=HAS_OPENGL, parent=parent)
